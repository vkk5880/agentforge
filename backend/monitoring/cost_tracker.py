"""Deterministic Decimal cost accounting. No float arithmetic and no LLM math."""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models import Base, UTCDateTime, utcnow

SIX_PLACES = Decimal("0.000001")
_TOKENS_PER_UNIT = Decimal(1000)


def quantize_usd(value: Decimal) -> Decimal:
    return value.quantize(SIX_PLACES, rounding=ROUND_HALF_UP)


class BudgetExceededError(Exception):
    def __init__(self, summary: "MissionCostSummary") -> None:
        super().__init__(
            f"mission {summary.mission_id} spent {summary.total_cost_usd} USD, "
            f"above the ceiling of {summary.budget_ceiling_usd} USD"
        )
        self.summary = summary


class ModelRateCard(BaseModel):
    """USD per 1,000 tokens."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt_usd_per_1k: Decimal = Field(ge=0)
    completion_usd_per_1k: Decimal = Field(ge=0)


class MissionCostSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: str
    entries: int
    total_prompt_tokens: int
    total_completion_tokens: int
    total_cost_usd: Decimal
    budget_ceiling_usd: Decimal | None
    remaining_usd: Decimal | None
    over_budget: bool


class CostLedgerRow(Base):
    """Append-only: one row per recorded passport."""

    __tablename__ = "mission_cost_ledgers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    passport_id: Mapped[str] = mapped_column(String(64), unique=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer)
    completion_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class CostTracker:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def price(prompt_tokens: int, completion_tokens: int, rate_card: ModelRateCard) -> Decimal:
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("token counts must not be negative")
        prompt = Decimal(prompt_tokens) * rate_card.prompt_usd_per_1k / _TOKENS_PER_UNIT
        completion = Decimal(completion_tokens) * rate_card.completion_usd_per_1k / _TOKENS_PER_UNIT
        return quantize_usd(prompt + completion)

    async def record_usage(
        self,
        mission_id: str,
        passport_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        rate_card: ModelRateCard,
        budget_ceiling_usd: Decimal | None = None,
        cost_usd: Decimal | None = None,
    ) -> MissionCostSummary:
        """Append one ledger row; cost_usd, when given, replaces the token price."""
        cost = (
            quantize_usd(cost_usd)
            if cost_usd is not None
            else self.price(prompt_tokens, completion_tokens, rate_card)
        )
        self._session.add(
            CostLedgerRow(
                mission_id=mission_id,
                passport_id=passport_id,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=str(cost),
            )
        )
        await self._session.flush()
        summary = await self.summarize(mission_id, budget_ceiling_usd)
        if summary.over_budget:
            raise BudgetExceededError(summary)
        return summary

    async def summarize(
        self, mission_id: str, budget_ceiling_usd: Decimal | None = None
    ) -> MissionCostSummary:
        rows = (
            await self._session.execute(
                select(
                    CostLedgerRow.prompt_tokens,
                    CostLedgerRow.completion_tokens,
                    CostLedgerRow.cost_usd,
                ).where(CostLedgerRow.mission_id == mission_id)
            )
        ).all()
        total = sum((Decimal(r[2]) for r in rows), Decimal(0))
        ceiling = quantize_usd(budget_ceiling_usd) if budget_ceiling_usd is not None else None
        return MissionCostSummary(
            mission_id=mission_id,
            entries=len(rows),
            total_prompt_tokens=sum(r[0] for r in rows),
            total_completion_tokens=sum(r[1] for r in rows),
            total_cost_usd=quantize_usd(total),
            budget_ceiling_usd=ceiling,
            remaining_usd=quantize_usd(max(ceiling - total, Decimal(0)))
            if ceiling is not None
            else None,
            over_budget=ceiling is not None and total > ceiling,
        )
