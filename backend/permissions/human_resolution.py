"""A human owner or the Master resolves a permission decision that did not approve access."""

from datetime import datetime
from typing import Literal

from sqlalchemy import Integer, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.contracts.permissions import (
    AccessAction,
    AgentRole,
    CapabilityGrantCreate,
    HubZone,
    PermissionRequest,
    normalize_branch_path,
)
from backend.db.models import Base, UTCDateTime, utcnow
from backend.knowledge_hub import CapabilityACLEngine, SummaryNoteService
from backend.permissions.policy_enforcer import (
    PermissionDecisionRow,
    PermissionRequestLogRow,
    check_request_policy,
)
from backend.settings_engine.audit import write_audit

Outcome = Literal["APPROVE", "DENY", "ALTERNATIVE"]


class DecisionNotFoundError(LookupError):
    pass


class DecisionAlreadyResolvedError(Exception):
    pass


class DecisionNotPendingError(Exception):
    pass


class ResolutionInvalidError(ValueError):
    pass


class PermissionResolutionRow(Base):
    """At most one human resolution per decision."""

    __tablename__ = "hub_permission_resolutions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    decision_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    request_id: Mapped[str] = mapped_column(String(128))
    outcome: Mapped[str] = mapped_column(String(16))
    rationale: Mapped[str] = mapped_column(Text)
    alternative_summary_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    issued_grant_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resolved_by: Mapped[str] = mapped_column(String(128))
    resolved_kind: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class PermissionResolutionService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def resolve(
        self,
        mission_id: str,
        decision_id: str,
        outcome: Outcome,
        rationale: str,
        alternative_summary_path: str | None,
        actor: str,
        actor_kind: str,
    ) -> PermissionResolutionRow:
        decision = await self._session.scalar(
            select(PermissionDecisionRow).where(
                PermissionDecisionRow.decision_id == decision_id,
                PermissionDecisionRow.mission_id == mission_id,
            )
        )
        if decision is None:
            raise DecisionNotFoundError(f"decision {decision_id} not found")
        existing = await self._session.scalar(
            select(PermissionResolutionRow.id).where(
                PermissionResolutionRow.decision_id == decision_id
            )
        )
        if existing is not None:
            raise DecisionAlreadyResolvedError(f"decision {decision_id} is already resolved")
        if decision.outcome == "APPROVE":
            raise DecisionNotPendingError("an approved decision needs no human resolution")
        grant_id: str | None = None
        alternative: str | None = None
        if outcome == "APPROVE":
            grant_id = await self._approve(mission_id, decision, actor)
        elif outcome == "ALTERNATIVE":
            alternative = await self._alternative(mission_id, alternative_summary_path)
        row = PermissionResolutionRow(
            decision_id=decision_id,
            mission_id=mission_id,
            request_id=decision.request_id,
            outcome=outcome,
            rationale=rationale,
            alternative_summary_path=alternative,
            issued_grant_id=grant_id,
            resolved_by=actor,
            resolved_kind=actor_kind,
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise DecisionAlreadyResolvedError(
                f"decision {decision_id} is already resolved"
            ) from exc
        await write_audit(
            self._session,
            "permission.resolve",
            actor,
            actor_kind,
            f"{mission_id}:{decision_id}",
            {
                "request_id": decision.request_id,
                "agent_outcome": decision.outcome,
                "outcome": outcome,
                "grant_id": grant_id,
                "rationale": rationale,
            },
        )
        return row

    async def _approve(self, mission_id: str, decision: PermissionDecisionRow, actor: str) -> str:
        logged = await self._session.scalar(
            select(PermissionRequestLogRow)
            .where(
                PermissionRequestLogRow.mission_id == mission_id,
                PermissionRequestLogRow.request_id == decision.request_id,
            )
            .order_by(PermissionRequestLogRow.id.desc())
            .limit(1)
        )
        if logged is None:
            raise ResolutionInvalidError("the original request was not recorded; cannot approve")
        request = PermissionRequest(
            request_id=logged.request_id,
            mission_id=mission_id,
            requesting_agent_id=logged.requesting_agent_id,
            requesting_run_id=logged.requesting_run_id,
            requesting_role=AgentRole(logged.requesting_role),
            task_id=logged.task_id,
            zone=HubZone(logged.zone),
            requested_path=logged.requested_path,
            action=AccessAction(logged.action),
            reason="human approval",
        )
        path = check_request_policy(mission_id, request)  # the policy ceiling still applies
        grant = await CapabilityACLEngine(self._session).issue_grant(
            CapabilityGrantCreate(
                mission_id=mission_id,
                agent_id=logged.requesting_agent_id,
                agent_run_id=logged.requesting_run_id,
                task_id=logged.task_id,
                read_prefixes=[path] if request.action is AccessAction.READ else [],
                write_prefixes=[path] if request.action is AccessAction.WRITE else [],
                expires_after_task=True,
            ),
            issued_by=actor,
        )
        return grant.grant_id

    async def _alternative(self, mission_id: str, path: str | None) -> str:
        if not path:
            raise ResolutionInvalidError("ALTERNATIVE needs alternative_summary_path")
        try:
            wanted = normalize_branch_path(path)
        except ValueError as exc:
            raise ResolutionInvalidError(f"unusable alternative path: {exc}") from exc
        notes = await SummaryNoteService(self._session).get_summaries(mission_id)
        if not any(n.branch_path == wanted for n in notes):
            raise ResolutionInvalidError("no existing summary note at that path")
        return wanted
