"""Test-only role settings reader returning fixed values."""

from decimal import Decimal

from backend.contracts.settings import EffectiveRoleSettings


class StaticSettingsReader:
    def __init__(self, max_retries: int = 3, max_challenge_rounds: int = 2) -> None:
        self._retries = max_retries
        self._rounds = max_challenge_rounds

    async def effective(self, role: str) -> EffectiveRoleSettings:
        return EffectiveRoleSettings(
            role=role,
            budget_ceiling_usd=Decimal("25"),
            timeout_seconds=60,
            max_retries=self._retries,
            max_challenge_rounds=self._rounds,
            model=None,
            version=1,
            source="override",
        )

    async def role_spend_usd(self, mission_id: str, role: str) -> Decimal:
        return Decimal(0)
