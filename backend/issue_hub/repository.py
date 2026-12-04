"""Issue persistence, the 10-state lifecycle guard and the immutable transition history."""

from datetime import datetime
from uuid import uuid4

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.issues import (
    IssueCreate,
    IssueRecord,
    IssueSeverity,
    IssueStatus,
    IssueTransitionEntry,
    IssueTransitionRequest,
    IssueType,
)
from backend.db.models import Base, UTCDateTime, utcnow

S = IssueStatus

ALLOWED_TRANSITIONS: dict[IssueStatus, frozenset[IssueStatus]] = {
    S.OPEN: frozenset({S.TRIAGED, S.WAIVED}),
    S.TRIAGED: frozenset({S.ASSIGNED, S.BLOCKED, S.WAIVED}),
    S.ASSIGNED: frozenset({S.IN_PROGRESS, S.BLOCKED, S.WAIVED}),
    S.IN_PROGRESS: frozenset({S.FIXED, S.BLOCKED}),
    S.BLOCKED: frozenset({S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS, S.WAIVED}),
    S.FIXED: frozenset({S.VERIFYING}),
    S.VERIFYING: frozenset({S.RESOLVED, S.REOPENED}),
    S.REOPENED: frozenset({S.TRIAGED, S.ASSIGNED, S.IN_PROGRESS}),
    S.RESOLVED: frozenset(),
    S.WAIVED: frozenset(),
}
OVERSIGHT_ROLES: frozenset[str] = frozenset({"MISSION_GUARDIAN", "VERIFIER", "CHALLENGER"})
_FIXER_STATUSES = frozenset({S.ASSIGNED, S.IN_PROGRESS, S.FIXED})


class IllegalIssueTransitionError(Exception):
    pass


class WaiverRequirementError(IllegalIssueTransitionError):
    pass


class SelfResolutionForbiddenError(Exception):
    pass


class IssueNotFoundError(LookupError):
    pass


class IssueRow(Base):
    __tablename__ = "mission_issues"

    issue_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16))
    severity: Mapped[str] = mapped_column(String(16))
    issue_type: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text)
    evidence_refs: Mapped[list[str]] = mapped_column(JSON)
    affected_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recommended_action: Mapped[str] = mapped_column(Text, default="")
    stage_gate: Mapped[str | None] = mapped_column(String(64), nullable=True)
    opened_by_agent_id: Mapped[str] = mapped_column(String(128))
    opened_by_run_id: Mapped[str] = mapped_column(String(128))
    opened_by_role: Mapped[str] = mapped_column(String(48))
    assigned_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fixed_by_agent_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fixed_by_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fix_artifact_refs: Mapped[list[str]] = mapped_column(JSON, default=list)
    verified_by_agent_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified_by_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    waiver_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    deferred_to_stage: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class IssueTransitionRow(Base):
    """Append-only audit trail: rows are inserted, never updated."""

    __tablename__ = "mission_issue_transitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issue_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("mission_issues.issue_id", ondelete="CASCADE"), index=True
    )
    from_status: Mapped[str] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    actor_agent_id: Mapped[str] = mapped_column(String(128))
    actor_run_id: Mapped[str] = mapped_column(String(128))
    actor_role: Mapped[str] = mapped_column(String(48))
    note: Mapped[str] = mapped_column(Text, default="")
    user_approved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


def issue_record(row: IssueRow) -> IssueRecord:
    return IssueRecord(
        issue_id=row.issue_id,
        mission_id=row.mission_id,
        status=IssueStatus(row.status),
        severity=IssueSeverity(row.severity),
        issue_type=IssueType(row.issue_type),
        title=row.title,
        description=row.description,
        evidence_refs=list(row.evidence_refs),
        affected_task_id=row.affected_task_id,
        recommended_action=row.recommended_action,
        stage_gate=row.stage_gate,
        opened_by_agent_id=row.opened_by_agent_id,
        opened_by_run_id=row.opened_by_run_id,
        opened_by_role=row.opened_by_role,
        assigned_role=row.assigned_role,
        fixed_by_agent_id=row.fixed_by_agent_id,
        fixed_by_run_id=row.fixed_by_run_id,
        fix_artifact_refs=list(row.fix_artifact_refs or []),
        verified_by_agent_id=row.verified_by_agent_id,
        verified_by_run_id=row.verified_by_run_id,
        waiver_reason=row.waiver_reason,
        user_approved=row.user_approved,
        deferred_to_stage=row.deferred_to_stage,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class IssueHubRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def open_issue(
        self,
        mission_id: str,
        payload: IssueCreate,
        opened_by_agent_id: str,
        opened_by_run_id: str,
        opened_by_role: str,
    ) -> IssueRecord:
        row = IssueRow(
            issue_id=uuid4().hex,
            mission_id=mission_id,
            status=IssueStatus.OPEN.value,
            severity=payload.severity.value,
            issue_type=payload.issue_type.value,
            title=payload.title,
            description=payload.description,
            evidence_refs=list(payload.evidence_refs),
            affected_task_id=payload.affected_task_id,
            recommended_action=payload.recommended_action,
            stage_gate=payload.stage_gate,
            opened_by_agent_id=opened_by_agent_id,
            opened_by_run_id=opened_by_run_id,
            opened_by_role=opened_by_role,
            fix_artifact_refs=[],
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return issue_record(row)

    async def get_issue(self, mission_id: str, issue_id: str) -> IssueRecord:
        return issue_record(await self._row(mission_id, issue_id))

    async def list_history(self, mission_id: str, issue_id: str) -> list[IssueTransitionEntry]:
        await self._row(mission_id, issue_id)
        rows = await self._session.scalars(
            select(IssueTransitionRow)
            .where(IssueTransitionRow.issue_id == issue_id)
            .order_by(IssueTransitionRow.id)
        )
        return [
            IssueTransitionEntry(
                issue_id=r.issue_id,
                from_status=IssueStatus(r.from_status),
                to_status=IssueStatus(r.to_status),
                actor_agent_id=r.actor_agent_id,
                actor_run_id=r.actor_run_id,
                actor_role=r.actor_role,
                note=r.note,
                user_approved=r.user_approved,
                created_at=r.created_at,
            )
            for r in rows
        ]

    async def list_issues(
        self,
        mission_id: str,
        statuses: list[IssueStatus] | None = None,
        severity: IssueSeverity | None = None,
        stage_gate: str | None = None,
    ) -> list[IssueRecord]:
        stmt = select(IssueRow).where(IssueRow.mission_id == mission_id)
        if statuses:
            stmt = stmt.where(IssueRow.status.in_([s.value for s in statuses]))
        if severity is not None:
            stmt = stmt.where(IssueRow.severity == severity.value)
        if stage_gate is not None:
            stmt = stmt.where(IssueRow.stage_gate == stage_gate)
        rows = await self._session.scalars(stmt.order_by(IssueRow.created_at, IssueRow.issue_id))
        return [issue_record(r) for r in rows]

    async def transition_issue(
        self, mission_id: str, issue_id: str, req: IssueTransitionRequest
    ) -> IssueRecord:
        row = await self._row(mission_id, issue_id)
        current = IssueStatus(row.status)
        target = req.to_status
        if target in (S.VERIFYING, S.RESOLVED):
            self._reject_self_verification(row, req)
        if target not in ALLOWED_TRANSITIONS[current]:
            raise IllegalIssueTransitionError(f"{current.value} -> {target.value} is not allowed")
        if target in _FIXER_STATUSES and req.actor_role in OVERSIGHT_ROLES:
            raise IllegalIssueTransitionError(
                f"{req.actor_role} may open issues but never act as fixer"
            )
        if req.assigned_role is not None and req.assigned_role in {
            "mission-guardian",
            "verifier",
            "challenger",
        }:
            raise IllegalIssueTransitionError(f"{req.assigned_role} cannot be assigned as fixer")
        if target is S.WAIVED:
            self._check_waiver(row, req)
        self._apply(row, current, req)
        self._session.add(
            IssueTransitionRow(
                issue_id=row.issue_id,
                from_status=current.value,
                to_status=target.value,
                actor_agent_id=req.actor_agent_id,
                actor_run_id=req.actor_run_id,
                actor_role=req.actor_role,
                note=req.note,
                user_approved=req.user_approved,
            )
        )
        await self._session.flush()
        await self._session.refresh(row)
        return issue_record(row)

    @staticmethod
    def _reject_self_verification(row: IssueRow, req: IssueTransitionRequest) -> None:
        involved_agents = {row.opened_by_agent_id, row.fixed_by_agent_id} - {None}
        involved_runs = {row.opened_by_run_id, row.fixed_by_run_id} - {None}
        if req.actor_agent_id in involved_agents or req.actor_run_id in involved_runs:
            raise SelfResolutionForbiddenError(
                "the agent or run that opened or fixed an issue cannot verify or resolve it"
            )

    @staticmethod
    def _check_waiver(row: IssueRow, req: IssueTransitionRequest) -> None:
        if req.actor_role != "MASTER":
            raise WaiverRequirementError("only MASTER may waive an issue")
        if not (req.waiver_reason and req.waiver_reason.strip()):
            raise WaiverRequirementError("a waiver requires a non-empty waiver_reason")
        if row.severity == IssueSeverity.MANDATORY.value and not req.user_approved:
            raise WaiverRequirementError("waiving a MANDATORY issue requires user_approved=True")

    @staticmethod
    def _apply(row: IssueRow, current: IssueStatus, req: IssueTransitionRequest) -> None:
        target = req.to_status
        row.status = target.value
        if target is S.TRIAGED and req.severity is not None:
            row.severity = req.severity.value
        if req.assigned_role is not None and target in (S.ASSIGNED, S.IN_PROGRESS):
            row.assigned_role = req.assigned_role
        if target is S.FIXED:
            row.fixed_by_agent_id = req.actor_agent_id
            row.fixed_by_run_id = req.actor_run_id
            row.fix_artifact_refs = list(req.fix_artifact_refs)
        if target in (S.VERIFYING, S.RESOLVED, S.REOPENED):
            row.verified_by_agent_id = req.actor_agent_id
            row.verified_by_run_id = req.actor_run_id
        if target is S.WAIVED:
            row.waiver_reason = req.waiver_reason
            row.user_approved = req.user_approved
            row.deferred_to_stage = req.deferred_to_stage

    async def _row(self, mission_id: str, issue_id: str) -> IssueRow:
        row = await self._session.scalar(
            select(IssueRow).where(IssueRow.mission_id == mission_id, IssueRow.issue_id == issue_id)
        )
        if row is None:
            raise IssueNotFoundError(issue_id)
        return row
