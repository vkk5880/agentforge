"""Versioned, audited role settings with optimistic concurrency."""

from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime.role_policy import ROLES
from backend.contracts.settings import (
    GatewayModel,
    RoleSettingsUpdate,
    RoleSettingsVersion,
    RoleSettingsView,
)
from backend.db.models import utcnow
from backend.settings_engine.audit import write_audit
from backend.settings_engine.models import RoleSettingRow, RoleSettingVersionRow
from backend.settings_engine.provider import (
    CHALLENGE_ROUND_ROLES,
    RETRY_LIMIT_ROLES,
    RoleDefaults,
    effective_from_row,
)


class UnknownRoleError(LookupError):
    pass


class InvalidModelError(ValueError):
    pass


class SettingNotConsumedError(ValueError):
    """The limit is not read by any loop for this role, so changing it would change nothing."""


class SettingsVersionConflictError(Exception):
    def __init__(self, role: str, expected: int, current: int) -> None:
        super().__init__(f"role {role} is at version {current}, not the expected {expected}")
        self.role = role
        self.expected = expected
        self.current = current


class ModelCatalog(Protocol):
    async def list_models(self) -> list[GatewayModel]: ...


def require_known_role(role: str) -> str:
    if role not in ROLES:
        raise UnknownRoleError(f"unknown role {role!r}")
    return role


def _view(role: str, row: RoleSettingRow | None, defaults: RoleDefaults) -> RoleSettingsView:
    effective = effective_from_row(role, row, defaults)
    return RoleSettingsView(
        **effective.model_dump(),
        max_retries_editable=role in RETRY_LIMIT_ROLES,
        max_challenge_rounds_editable=role in CHALLENGE_ROUND_ROLES,
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
        reason=row.reason if row else None,
    )


def _snapshot(view: RoleSettingsView) -> dict[str, Any]:
    return {
        "budget_ceiling_usd": str(view.budget_ceiling_usd),
        "timeout_seconds": int(view.timeout_seconds),
        "max_retries": view.max_retries,
        "max_challenge_rounds": view.max_challenge_rounds,
        "model": view.model,
    }


class RoleSettingsService:
    def __init__(
        self, session: AsyncSession, defaults: RoleDefaults, catalog: ModelCatalog
    ) -> None:
        self._session = session
        self._defaults = defaults
        self._catalog = catalog

    async def list_roles(self) -> list[RoleSettingsView]:
        rows = {r.role: r for r in await self._session.scalars(select(RoleSettingRow))}
        return [_view(role, rows.get(role), self._defaults) for role in ROLES]

    async def get_role(self, role: str) -> RoleSettingsView:
        require_known_role(role)
        return _view(role, await self._session.get(RoleSettingRow, role), self._defaults)

    async def history(self, role: str) -> list[RoleSettingsVersion]:
        require_known_role(role)
        rows = await self._session.scalars(
            select(RoleSettingVersionRow)
            .where(RoleSettingVersionRow.role == role)
            .order_by(RoleSettingVersionRow.version.desc())
        )
        return [
            RoleSettingsVersion(
                role=r.role,
                version=r.version,
                budget_ceiling_usd=Decimal(r.budget_ceiling_usd),
                timeout_seconds=r.timeout_seconds,
                max_retries=r.max_retries,
                max_challenge_rounds=r.max_challenge_rounds,
                model=r.model,
                author=r.author,
                reason=r.reason,
                created_at=r.created_at,
            )
            for r in rows
        ]

    async def update_role(
        self, role: str, body: RoleSettingsUpdate, actor: str, actor_kind: str
    ) -> tuple[RoleSettingsView, dict[str, list[Any]]]:
        """Save one new version. Returns the new view and the changed fields as [old, new]."""
        require_known_role(role)
        row = await self._session.get(RoleSettingRow, role)
        current = _view(role, row, self._defaults)
        if body.expected_version != current.version:
            raise SettingsVersionConflictError(role, body.expected_version, current.version)
        if body.max_retries != current.max_retries and not current.max_retries_editable:
            raise SettingNotConsumedError(f"max_retries is not used by role {role}")
        if (
            body.max_challenge_rounds != current.max_challenge_rounds
            and not current.max_challenge_rounds_editable
        ):
            raise SettingNotConsumedError(f"max_challenge_rounds is not used by role {role}")
        if body.model is not None and body.model != current.model:
            names = {m.name for m in await self._catalog.list_models()}
            if body.model not in names:
                raise InvalidModelError(f"model {body.model!r} is not in the gateway model list")
        new_values: dict[str, Any] = {
            "budget_ceiling_usd": str(body.budget_ceiling_usd),
            "timeout_seconds": body.timeout_seconds,
            "max_retries": body.max_retries,
            "max_challenge_rounds": body.max_challenge_rounds,
            "model": body.model,
        }
        old_values = _snapshot(current)
        changes = {k: [old_values[k], v] for k, v in new_values.items() if old_values[k] != v}
        version = current.version + 1
        now = utcnow()
        if row is None:
            self._session.add(
                RoleSettingRow(
                    role=role,
                    version=version,
                    updated_by=actor,
                    reason=body.reason,
                    updated_at=now,
                    **new_values,
                )
            )
            try:
                await self._session.flush()
            except IntegrityError as exc:
                await self._session.rollback()
                raise SettingsVersionConflictError(role, body.expected_version, 1) from exc
        else:
            result = await self._session.execute(
                update(RoleSettingRow)
                .where(RoleSettingRow.role == role, RoleSettingRow.version == body.expected_version)
                .values(
                    version=version,
                    updated_by=actor,
                    reason=body.reason,
                    updated_at=now,
                    **new_values,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:  # type: ignore[attr-defined]
                await self._session.rollback()
                raise SettingsVersionConflictError(role, body.expected_version, current.version + 1)
        self._session.add(
            RoleSettingVersionRow(
                role=role,
                version=version,
                author=actor,
                reason=body.reason,
                created_at=now,
                **new_values,
            )
        )
        await write_audit(
            self._session,
            "role_settings.update",
            actor,
            actor_kind,
            role,
            {"version": version, "changes": changes, "reason": body.reason},
        )
        await self._session.flush()
        self._session.expire_all()
        return await self.get_role(role), changes
