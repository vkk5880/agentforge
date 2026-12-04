"""Database-backed reader for effective role settings and per-role spend."""

from collections.abc import Callable
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.contracts.settings import EffectiveRoleSettings
from backend.monitoring.agent_passport import PassportRow
from backend.settings_engine.models import RoleSettingRow
from backend.settings_engine.provider import RoleDefaults, effective_from_row


async def role_spend(session: AsyncSession, mission_id: str, role: str) -> Decimal:
    rows = await session.scalars(
        select(PassportRow.cost_usd).where(
            PassportRow.mission_id == mission_id, PassportRow.agent_role == role
        )
    )
    return sum((Decimal(v) for v in rows), Decimal(0))


class DbRoleSettingsReader:
    """Reads on demand through short-lived sessions, so a saved change applies to the next run."""

    def __init__(
        self,
        factory: Callable[[], async_sessionmaker[AsyncSession]],
        defaults: RoleDefaults,
    ) -> None:
        self._factory = factory
        self._defaults = defaults

    async def effective(self, role: str) -> EffectiveRoleSettings:
        async with self._factory()() as session:
            row = await session.get(RoleSettingRow, role)
            return effective_from_row(role, row, self._defaults)

    async def role_spend_usd(self, mission_id: str, role: str) -> Decimal:
        async with self._factory()() as session:
            return await role_spend(session, mission_id, role)
