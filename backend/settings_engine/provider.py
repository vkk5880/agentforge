"""Effective role settings: the database override when present, else the configured default."""

from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from backend.config import Settings
from backend.contracts.settings import EffectiveRoleSettings
from backend.settings_engine.models import RoleSettingRow

# Roles whose limit a running mission reads. No production code builds ImplementationPlannerLoop
# or ResearchVerifierService, so both sets are empty: the service refuses to change either limit
# and the UI shows it read-only. Add a role here when its loop is built with a settings reader.
RETRY_LIMIT_ROLES: frozenset[str] = frozenset()
CHALLENGE_ROUND_ROLES: frozenset[str] = frozenset()


class RoleBudgetExceededError(Exception):
    def __init__(self, role: str, spent: Decimal, ceiling: Decimal) -> None:
        super().__init__(
            f"role {role} spent {spent} USD in this mission, at or above its ceiling of "
            f"{ceiling} USD"
        )
        self.role = role
        self.spent = spent
        self.ceiling = ceiling


class RoleDefaults(BaseModel):
    model_config = ConfigDict(frozen=True)

    budget_ceiling_usd: Decimal
    timeout_seconds: float
    max_retries: int
    max_challenge_rounds: int
    model: str | None

    @classmethod
    def from_settings(cls, settings: Settings) -> "RoleDefaults":
        return cls(
            budget_ceiling_usd=settings.budget_ceiling_usd,
            timeout_seconds=settings.kiro_gateway_timeout_seconds,
            max_retries=settings.role_default_max_retries,
            max_challenge_rounds=settings.role_default_max_challenge_rounds,
            model=settings.kiro_model,
        )


class RoleSettingsReader(Protocol):
    async def effective(self, role: str) -> EffectiveRoleSettings: ...

    async def role_spend_usd(self, mission_id: str, role: str) -> Decimal: ...


def effective_from_row(
    role: str, row: RoleSettingRow | None, defaults: RoleDefaults
) -> EffectiveRoleSettings:
    if row is None:
        return EffectiveRoleSettings(
            role=role,
            budget_ceiling_usd=defaults.budget_ceiling_usd,
            timeout_seconds=defaults.timeout_seconds,
            max_retries=defaults.max_retries,
            max_challenge_rounds=defaults.max_challenge_rounds,
            model=defaults.model,
            version=0,
            source="default",
        )
    return EffectiveRoleSettings(
        role=role,
        budget_ceiling_usd=Decimal(row.budget_ceiling_usd),
        timeout_seconds=float(row.timeout_seconds),
        max_retries=row.max_retries,
        max_challenge_rounds=row.max_challenge_rounds,
        model=row.model,
        version=row.version,
        source="override",
    )
