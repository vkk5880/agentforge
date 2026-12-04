"""Deterministic policy ceiling applied to every Permission Agent proposal."""

import json
from datetime import datetime
from uuid import uuid4

from sqlalchemy import Boolean, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.contracts.permissions import (
    AccessAction,
    CapabilityGrantCreate,
    HubZone,
    PermissionDecisionRecord,
    PermissionOutcome,
    PermissionRequest,
    normalize_branch_path,
    path_within,
    protected_path_reason,
)
from backend.db.models import Base, UTCDateTime, utcnow
from backend.knowledge_hub import (
    CapabilityACLEngine,
    HubArtifactWrite,
    KnowledgeHubRepository,
    SummaryNoteService,
)
from backend.knowledge_hub.access_control import BRANCH_ZONES

_FORBIDDEN_WRITE_ZONES = frozenset({HubZone.MISSION_CHARTER, HubZone.ACCESS_CONTROL_DECISIONS})
_ENFORCER_ID = "backend-policy-enforcer"


class SensitivePolicyViolationError(Exception):
    pass


class PermissionDecisionRow(Base):
    __tablename__ = "hub_permission_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    request_id: Mapped[str] = mapped_column(String(128))
    requesting_agent_id: Mapped[str] = mapped_column(String(128))
    requesting_run_id: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[str] = mapped_column(String(128))
    outcome: Mapped[str] = mapped_column(String(16))
    rationale: Mapped[str] = mapped_column(Text)
    alternative_summary_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    issued_grant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requires_human_approval: Mapped[bool] = mapped_column(Boolean)
    session_run_id: Mapped[str] = mapped_column(String(128))
    approved_read_prefixes_json: Mapped[str] = mapped_column(Text)
    approved_write_prefixes_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PermissionRequestLogRow(Base):
    """What was asked for, kept next to the decision so a human can review or override it."""

    __tablename__ = "hub_permission_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    request_id: Mapped[str] = mapped_column(String(128), index=True)
    requesting_agent_id: Mapped[str] = mapped_column(String(128))
    requesting_run_id: Mapped[str] = mapped_column(String(128))
    requesting_role: Mapped[str] = mapped_column(String(48))
    task_id: Mapped[str] = mapped_column(String(128))
    zone: Mapped[str] = mapped_column(String(48))
    requested_path: Mapped[str] = mapped_column(String(512))
    action: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


def record_from_row(row: PermissionDecisionRow) -> PermissionDecisionRecord:
    outcome = PermissionOutcome(row.outcome).value
    return PermissionDecisionRecord(
        decision_id=row.decision_id,
        request_id=row.request_id,
        outcome=outcome,
        rationale=row.rationale,
        alternative_summary_path=row.alternative_summary_path,
        issued_grant_id=row.issued_grant_id,
        requires_human_approval=row.requires_human_approval,
        session_run_id=row.session_run_id,
        approved_read_prefixes=json.loads(row.approved_read_prefixes_json),
        approved_write_prefixes=json.loads(row.approved_write_prefixes_json),
        created_at=row.created_at,
    )


def check_request_policy(mission_id: str, request: PermissionRequest) -> str:
    """Return the normalized requested path or raise SensitivePolicyViolationError."""
    if request.mission_id is not None and request.mission_id != mission_id:
        raise SensitivePolicyViolationError("cross-mission access is never granted")
    try:
        path = normalize_branch_path(request.requested_path)
    except ValueError as exc:
        raise SensitivePolicyViolationError(f"unusable requested path: {exc}") from exc
    if request.action is AccessAction.WRITE and request.zone in _FORBIDDEN_WRITE_ZONES:
        raise SensitivePolicyViolationError(
            f"autonomous WRITE to {request.zone.value} is forbidden"
        )
    protected = protected_path_reason(path)
    if protected is not None:
        raise SensitivePolicyViolationError(protected)
    if request.zone not in BRANCH_ZONES:
        raise SensitivePolicyViolationError(
            f"grants only cover branch zones, not {request.zone.value}"
        )
    return path


class BackendPolicyEnforcer:
    """AI proposes, backend enforces: clamp, mint, and audit every decision."""

    def __init__(self, session: AsyncSession, acl: CapabilityACLEngine | None = None) -> None:
        self._session = session
        self._acl = acl or CapabilityACLEngine(session)
        self._hub = KnowledgeHubRepository(session)
        self._notes = SummaryNoteService(session)

    async def validate_and_apply(
        self, mission_id: str, request: PermissionRequest, agent_proposal: PermissionDecisionRecord
    ) -> PermissionDecisionRecord:
        outcome: str = agent_proposal.outcome
        rationale = agent_proposal.rationale.strip()
        alternative: str | None = None
        human = False
        read_prefixes: list[str] = []
        write_prefixes: list[str] = []
        grant_id: str | None = None
        try:
            path = check_request_policy(mission_id, request)
        except SensitivePolicyViolationError as exc:
            outcome, human = PermissionOutcome.DENY.value, True
            rationale = f"Blocked by backend policy: {exc}. Escalated for human review."
            return await self._persist(
                mission_id,
                request,
                agent_proposal,
                outcome,
                rationale,
                alternative,
                grant_id,
                human,
                read_prefixes,
                write_prefixes,
            )

        if outcome == PermissionOutcome.ALTERNATIVE.value:
            alternative = await self._existing_summary(mission_id, agent_proposal)
            if alternative is None:
                outcome = PermissionOutcome.DENY.value
                rationale = (
                    f"{rationale} No existing summary note was available as a safe alternative."
                ).strip()
        if outcome == PermissionOutcome.APPROVE.value:
            read_prefixes, write_prefixes = self._clamp(request, path, agent_proposal)
            grant = await self._acl.issue_grant(
                CapabilityGrantCreate(
                    mission_id=mission_id,
                    agent_id=request.requesting_agent_id,
                    agent_run_id=request.requesting_run_id,
                    task_id=request.task_id,
                    read_prefixes=read_prefixes,
                    write_prefixes=write_prefixes,
                    expires_after_task=True,
                ),
                issued_by=_ENFORCER_ID,
            )
            grant_id = grant.grant_id
        if not rationale:
            rationale = self._default_rationale(outcome, path)
        return await self._persist(
            mission_id,
            request,
            agent_proposal,
            outcome,
            rationale,
            alternative,
            grant_id,
            human,
            read_prefixes,
            write_prefixes,
        )

    @staticmethod
    def _clamp(
        request: PermissionRequest, path: str, proposal: PermissionDecisionRecord
    ) -> tuple[list[str], list[str]]:
        """Never wider than the requested path, and only for the requested action."""
        proposed = (
            proposal.approved_read_prefixes
            if request.action is AccessAction.READ
            else proposal.approved_write_prefixes
        )
        inside: list[str] = []
        for candidate in proposed:
            try:
                normalized = normalize_branch_path(candidate)
            except ValueError:
                continue
            if path_within(normalized, path):
                inside.append(normalized)
        chosen = sorted(set(inside)) or [path]
        return (chosen, []) if request.action is AccessAction.READ else ([], chosen)

    async def _existing_summary(
        self, mission_id: str, proposal: PermissionDecisionRecord
    ) -> str | None:
        if not proposal.alternative_summary_path:
            return None
        try:
            wanted = normalize_branch_path(proposal.alternative_summary_path)
        except ValueError:
            return None
        notes = await self._notes.get_summaries(mission_id)
        return wanted if any(n.branch_path == wanted for n in notes) else None

    @staticmethod
    def _default_rationale(outcome: str, path: str) -> str:
        if outcome == PermissionOutcome.APPROVE.value:
            return f"Read access to {path} is scoped to this task and expires with it."
        return (
            f"Raw access to {path} was withheld because it is not required for the stated task. "
            "Use the summary notes or ask the Master to widen the assignment."
        )

    async def _persist(
        self,
        mission_id: str,
        request: PermissionRequest,
        proposal: PermissionDecisionRecord,
        outcome: str,
        rationale: str,
        alternative: str | None,
        grant_id: str | None,
        human: bool,
        read_prefixes: list[str],
        write_prefixes: list[str],
    ) -> PermissionDecisionRecord:
        if outcome != PermissionOutcome.APPROVE.value:
            rationale = rationale or self._default_rationale(outcome, request.requested_path)
        row = PermissionDecisionRow(
            decision_id=uuid4().hex,
            mission_id=mission_id,
            request_id=request.request_id,
            requesting_agent_id=request.requesting_agent_id,
            requesting_run_id=request.requesting_run_id,
            task_id=request.task_id,
            outcome=outcome,
            rationale=rationale,
            alternative_summary_path=alternative,
            issued_grant_id=grant_id,
            requires_human_approval=human,
            session_run_id=proposal.session_run_id,
            approved_read_prefixes_json=json.dumps(read_prefixes),
            approved_write_prefixes_json=json.dumps(write_prefixes),
        )
        self._session.add(row)
        self._session.add(
            PermissionRequestLogRow(
                mission_id=mission_id,
                request_id=request.request_id,
                requesting_agent_id=request.requesting_agent_id,
                requesting_run_id=request.requesting_run_id,
                requesting_role=request.requesting_role.value,
                task_id=request.task_id,
                zone=request.zone.value,
                requested_path=request.requested_path[:512],
                action=request.action.value,
            )
        )
        await self._session.flush()
        await self._session.refresh(row)
        record = record_from_row(row)
        await self._hub.write_artifact(
            mission_id,
            HubZone.ACCESS_CONTROL_DECISIONS.value,
            f"permissions/{record.decision_id}",
            HubArtifactWrite(
                content=record.model_dump_json(),
                title=f"{record.outcome} {request.request_id}",
            ),
            _ENFORCER_ID,
            "MASTER",
        )
        return record

    async def list_decisions(self, mission_id: str) -> list[PermissionDecisionRecord]:
        rows = await self._session.scalars(
            select(PermissionDecisionRow)
            .where(PermissionDecisionRow.mission_id == mission_id)
            .order_by(PermissionDecisionRow.id)
        )
        return [record_from_row(r) for r in rows]
