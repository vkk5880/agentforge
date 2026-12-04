"""Durable role-level hub grants. Only the Master or the human owner may change them."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import AgentRole, protected_path_reason
from backend.contracts.settings import AclGrantCreate, AclGrantView
from backend.db.models import utcnow
from backend.knowledge_hub.access_control import BRANCH_ZONES, RoleZoneGrantRow
from backend.settings_engine.audit import write_audit


class AclGrantInvalidError(ValueError):
    pass


class GuardianReadOnlyError(Exception):
    pass


class GrantNotFoundError(LookupError):
    pass


class GrantConflictError(Exception):
    pass


def _view(row: RoleZoneGrantRow) -> AclGrantView:
    return AclGrantView(
        id=row.id,
        role=AgentRole(row.role),
        zone=row.zone,
        path=row.path,
        mode=row.mode,
        reason=row.reason,
        granted_by=row.granted_by,
        created_at=row.created_at,
        revoked=row.revoked,
        revoked_by=row.revoked_by,
        revoked_at=row.revoked_at,
    )


class AclGrantService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_grants(self, include_revoked: bool = False) -> list[AclGrantView]:
        stmt = select(RoleZoneGrantRow).order_by(RoleZoneGrantRow.id)
        if not include_revoked:
            stmt = stmt.where(RoleZoneGrantRow.revoked.is_(False))
        return [_view(r) for r in await self._session.scalars(stmt)]

    async def grant(self, body: AclGrantCreate, actor: str, actor_kind: str) -> AclGrantView:
        if body.role is AgentRole.MISSION_GUARDIAN and body.mode == "write":
            raise GuardianReadOnlyError("the Mission Guardian is read and report only")
        if body.zone not in BRANCH_ZONES:
            raise AclGrantInvalidError(f"grants only cover branch zones, not {body.zone.value}")
        protected = protected_path_reason(body.path)
        if protected is not None:
            raise AclGrantInvalidError(protected)
        duplicate = await self._session.scalar(
            select(RoleZoneGrantRow.id).where(
                RoleZoneGrantRow.role == body.role.value,
                RoleZoneGrantRow.zone == body.zone.value,
                RoleZoneGrantRow.path == body.path,
                RoleZoneGrantRow.mode == body.mode,
                RoleZoneGrantRow.revoked.is_(False),
            )
        )
        if duplicate is not None:
            raise GrantConflictError(f"grant {duplicate} already gives this access")
        row = RoleZoneGrantRow(
            role=body.role.value,
            zone=body.zone.value,
            path=body.path,
            mode=body.mode,
            reason=body.reason,
            granted_by=actor,
        )
        self._session.add(row)
        await self._session.flush()
        await write_audit(
            self._session,
            "acl.grant",
            actor,
            actor_kind,
            f"{body.role.value}:{body.zone.value}:{body.path}",
            {"grant_id": row.id, "mode": body.mode, "reason": body.reason},
        )
        return _view(row)

    async def revoke(self, grant_id: int, actor: str, actor_kind: str) -> AclGrantView:
        row = await self._session.get(RoleZoneGrantRow, grant_id)
        if row is None:
            raise GrantNotFoundError(f"grant {grant_id} not found")
        if row.revoked:
            raise GrantConflictError(f"grant {grant_id} is already revoked")
        row.revoked = True
        row.revoked_by = actor
        row.revoked_at = utcnow()
        await self._session.flush()
        await write_audit(
            self._session,
            "acl.revoke",
            actor,
            actor_kind,
            f"{row.role}:{row.zone}:{row.path}",
            {"grant_id": row.id, "mode": row.mode},
        )
        return _view(row)
