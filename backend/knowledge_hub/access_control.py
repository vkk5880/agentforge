"""Default-deny, backend-enforced capability ACL for the seven hub zones."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

from sqlalchemy import Boolean, Integer, String, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.permissions import (
    AccessAction,
    AccessCheckDecision,
    AccessCheckRequest,
    AgentRole,
    CapabilityGrant,
    CapabilityGrantCreate,
    HubZone,
    normalize_branch_path,
    path_within,
    protected_path_reason,
)
from backend.db.models import Base, UTCDateTime, utcnow

Scope = Literal["any", "assigned", "reports"]
Rules = dict[AgentRole, dict[AccessAction, dict[HubZone, Scope]]]

Z = HubZone
R = AccessAction.READ
W = AccessAction.WRITE

# Zones addressed by branch path. Grants may extend access only inside these.
BRANCH_ZONES: frozenset[HubZone] = frozenset({Z.RESEARCH_LIBRARY, Z.SUMMARY_NOTES})

_APPEND_ZONES: dict[HubZone, Scope] = {
    Z.SHARED_WATCHLIST: "any",
    Z.CROSS_AGENT_REQUESTS: "any",
    Z.AGENT_LOGS: "any",
}
_SHARED_READ: dict[HubZone, Scope] = {
    Z.MISSION_CHARTER: "any",
    Z.SHARED_WATCHLIST: "any",
    Z.CROSS_AGENT_REQUESTS: "any",
}

ROLE_RULES: Rules = {
    AgentRole.MASTER: {
        R: dict.fromkeys(HubZone, "any"),
        W: {
            Z.MISSION_CHARTER: "any",
            Z.SUMMARY_NOTES: "any",
            Z.ACCESS_CONTROL_DECISIONS: "any",
            **_APPEND_ZONES,
        },
    },
    AgentRole.SUBMASTER: {
        R: {
            **_SHARED_READ,
            Z.RESEARCH_LIBRARY: "assigned",
            Z.SUMMARY_NOTES: "any",
        },
        W: {Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned", **_APPEND_ZONES},
    },
    AgentRole.RESEARCH_WORKER: {
        R: {**_SHARED_READ, Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned"},
        W: {Z.RESEARCH_LIBRARY: "assigned", **_APPEND_ZONES},
    },
    AgentRole.IMPLEMENTATION_WORKER: {
        R: {**_SHARED_READ, Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned"},
        W: {Z.RESEARCH_LIBRARY: "assigned", **_APPEND_ZONES},
    },
    AgentRole.VERIFIER: {
        R: {Z.MISSION_CHARTER: "any", Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned"},
        W: {Z.RESEARCH_LIBRARY: "reports", Z.AGENT_LOGS: "any"},
    },
    AgentRole.CHALLENGER: {
        R: {Z.MISSION_CHARTER: "any", Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned"},
        W: {Z.RESEARCH_LIBRARY: "reports", Z.AGENT_LOGS: "any"},
    },
    AgentRole.QA_SECURITY: {
        R: {Z.MISSION_CHARTER: "any", Z.RESEARCH_LIBRARY: "assigned", Z.SUMMARY_NOTES: "assigned"},
        W: {Z.RESEARCH_LIBRARY: "reports", Z.AGENT_LOGS: "any"},
    },
    AgentRole.MISSION_GUARDIAN: {
        R: {
            Z.MISSION_CHARTER: "any",
            Z.SUMMARY_NOTES: "any",
            Z.SHARED_WATCHLIST: "any",
            Z.CROSS_AGENT_REQUESTS: "any",
            Z.AGENT_LOGS: "any",
            Z.ACCESS_CONTROL_DECISIONS: "any",
        },
        W: {},
    },
}


class PermissionDeniedError(Exception):
    def __init__(self, decision: AccessCheckDecision) -> None:
        super().__init__(decision.denial_reason or "access denied")
        self.decision = decision


class CapabilityGrantRow(Base):
    __tablename__ = "hub_capability_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    grant_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(128))
    agent_run_id: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[str] = mapped_column(String(128))
    read_prefixes: Mapped[list[str]] = mapped_column(JSON)
    write_prefixes: Mapped[list[str]] = mapped_column(JSON)
    expires_after_task: Mapped[bool] = mapped_column(Boolean)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    issued_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class RoleZoneGrantRow(Base):
    """A durable, human-or-Master-issued extension of one role's access to a branch zone path."""

    __tablename__ = "hub_role_zone_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    role: Mapped[str] = mapped_column(String(32), index=True)
    zone: Mapped[str] = mapped_column(String(48))
    path: Mapped[str] = mapped_column(String(512))
    mode: Mapped[str] = mapped_column(String(8))
    reason: Mapped[str] = mapped_column(String(512))
    granted_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


def _grant(row: CapabilityGrantRow) -> CapabilityGrant:
    return CapabilityGrant(
        grant_id=row.grant_id,
        mission_id=row.mission_id,
        agent_id=row.agent_id,
        agent_run_id=row.agent_run_id,
        task_id=row.task_id,
        read_prefixes=list(row.read_prefixes),
        write_prefixes=list(row.write_prefixes),
        expires_after_task=row.expires_after_task,
        revoked=row.revoked,
        issued_by=row.issued_by,
        created_at=row.created_at,
    )


def _deny(rule: str, reason: str) -> AccessCheckDecision:
    return AccessCheckDecision(allowed=False, matched_rule=rule, denial_reason=reason)


def _role_allows(req: AccessCheckRequest, path: str, assigned: str | None) -> str | None:
    scope = ROLE_RULES[req.role][req.action].get(req.zone)
    if scope is None:
        return None
    rule = f"role:{req.role.value}:{req.action.value}:{req.zone.value}:{scope}"
    if scope == "any":
        return rule
    if assigned is None:
        return None
    base = assigned if scope == "assigned" else f"{assigned}/reports"
    return rule if path_within(path, base) else None


class CapabilityACLEngine:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def check_access(self, req: AccessCheckRequest) -> AccessCheckDecision:
        try:
            path = normalize_branch_path(req.branch_path)
            assigned = (
                normalize_branch_path(req.assigned_branch)
                if req.assigned_branch is not None
                else None
            )
        except ValueError as exc:
            return _deny("invalid_path", f"malformed path rejected: {exc}")
        rule = _role_allows(req, path, assigned)
        if rule is not None:
            return AccessCheckDecision(allowed=True, matched_rule=rule)
        role_grant = await self._role_grant_match(req, path)
        if role_grant is not None:
            return AccessCheckDecision(allowed=True, matched_rule=f"role_grant:{role_grant}")
        grant_id = await self._grant_match(req, path)
        if grant_id is not None:
            return AccessCheckDecision(allowed=True, matched_rule="grant", grant_id=grant_id)
        return _deny(
            "default_deny",
            f"role {req.role.value} may not {req.action.value} {req.zone.value}:{path}",
        )

    async def enforce_access(self, req: AccessCheckRequest) -> AccessCheckDecision:
        decision = await self.check_access(req)
        if not decision.allowed:
            raise PermissionDeniedError(decision)
        return decision

    async def issue_grant(self, grant: CapabilityGrantCreate, issued_by: str) -> CapabilityGrant:
        if not grant.read_prefixes and not grant.write_prefixes:
            raise ValueError("a grant must name at least one prefix")
        row = CapabilityGrantRow(
            grant_id=uuid4().hex,
            mission_id=grant.mission_id,
            agent_id=grant.agent_id,
            agent_run_id=grant.agent_run_id,
            task_id=grant.task_id,
            read_prefixes=list(grant.read_prefixes),
            write_prefixes=list(grant.write_prefixes),
            expires_after_task=grant.expires_after_task,
            revoked=False,
            issued_by=issued_by,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return _grant(row)

    async def expire_task_grants(
        self, mission_id: str, task_id: str, agent_run_id: str | None = None
    ) -> int:
        stmt = (
            update(CapabilityGrantRow)
            .where(
                CapabilityGrantRow.mission_id == mission_id,
                CapabilityGrantRow.task_id == task_id,
                CapabilityGrantRow.expires_after_task.is_(True),
                CapabilityGrantRow.revoked.is_(False),
            )
            .values(revoked=True)
            .execution_options(synchronize_session=False)
        )
        if agent_run_id is not None:
            stmt = stmt.where(CapabilityGrantRow.agent_run_id == agent_run_id)
        result = await self._session.execute(stmt)
        return int(result.rowcount)  # type: ignore[attr-defined]

    async def _role_grant_match(self, req: AccessCheckRequest, path: str) -> int | None:
        if req.zone not in BRANCH_ZONES or protected_path_reason(path) is not None:
            return None
        if req.role is AgentRole.MISSION_GUARDIAN and req.action is AccessAction.WRITE:
            return None
        rows = await self._session.scalars(
            select(RoleZoneGrantRow).where(
                RoleZoneGrantRow.role == req.role.value,
                RoleZoneGrantRow.zone == req.zone.value,
                RoleZoneGrantRow.mode == req.action.value.lower(),
                RoleZoneGrantRow.revoked.is_(False),
            )
        )
        for row in rows:
            if path_within(path, row.path):
                return row.id
        return None

    async def _grant_match(self, req: AccessCheckRequest, path: str) -> str | None:
        if req.zone not in BRANCH_ZONES or req.task_id is None:
            return None
        if req.role is AgentRole.MISSION_GUARDIAN and req.action is AccessAction.WRITE:
            return None
        rows = await self._session.scalars(
            select(CapabilityGrantRow).where(
                CapabilityGrantRow.mission_id == req.mission_id,
                CapabilityGrantRow.agent_id == req.agent_id,
                CapabilityGrantRow.agent_run_id == req.agent_run_id,
                CapabilityGrantRow.task_id == req.task_id,
                CapabilityGrantRow.revoked.is_(False),
            )
        )
        for row in rows:
            prefixes = row.read_prefixes if req.action is AccessAction.READ else row.write_prefixes
            if any(path_within(path, p) for p in prefixes):
                return row.grant_id
        return None
