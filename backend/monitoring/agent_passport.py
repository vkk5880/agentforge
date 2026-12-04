"""Immutable Agent Passports: one provenance record per disposable agent run."""

import hashlib
import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Integer, String, event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.contracts.graph import map_run_status, run_node_id
from backend.db.models import Base, UTCDateTime, utcnow
from backend.monitoring.cost_tracker import (
    BudgetExceededError,
    CostTracker,
    ModelRateCard,
    quantize_usd,
)
from backend.monitoring.events import MissionEventBroadcaster, SSEEventEnvelope

REDACTED = "[REDACTED]"
_SECRET_PATTERNS = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b\s*[=:]\s*\S+"),
)


class PassportImmutableError(Exception):
    """A recorded passport can never be updated or deleted."""


class PassportAlreadyRecordedError(PassportImmutableError):
    pass


def scrub(text: str) -> str:
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


class AgentPassport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passport_id: str
    mission_id: str
    session_id: str
    agent_role: str
    task_id: str | None
    packet_sha256: str
    grant_ids: list[str]
    tools_invoked: list[str]
    evidence_refs: list[str]
    started_at: datetime
    completed_at: datetime
    status: str
    policy_decisions: list[str]
    token_usage: int = Field(ge=0)
    cost_usd: Decimal
    digest: str


class PassportRow(Base):
    __tablename__ = "agent_passports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    passport_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    session_id: Mapped[str] = mapped_column(String(128))
    agent_role: Mapped[str] = mapped_column(String(64))
    task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    packet_sha256: Mapped[str] = mapped_column(String(64))
    grant_ids: Mapped[list[str]] = mapped_column(JSON)
    tools_invoked: Mapped[list[str]] = mapped_column(JSON)
    evidence_refs: Mapped[list[str]] = mapped_column(JSON)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(32))
    policy_decisions: Mapped[list[str]] = mapped_column(JSON)
    prompt_tokens: Mapped[int] = mapped_column(Integer)
    completion_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[str] = mapped_column(String(40))
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


@event.listens_for(PassportRow, "before_update")
def _reject_update(*_: Any) -> None:
    raise PassportImmutableError("agent passports are append-only and cannot be updated")


@event.listens_for(PassportRow, "before_delete")
def _reject_delete(*_: Any) -> None:
    raise PassportImmutableError("agent passports are append-only and cannot be deleted")


@event.listens_for(Session, "do_orm_execute")
def _reject_bulk(state: Any) -> None:
    if (state.is_update or state.is_delete) and any(
        m.class_ is PassportRow for m in state.all_mappers
    ):
        raise PassportImmutableError("agent passports are append-only")


def canonical_digest(fields: dict[str, Any]) -> str:
    payload = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _digest_fields(row: PassportRow) -> dict[str, Any]:
    return {
        "passport_id": row.passport_id,
        "mission_id": row.mission_id,
        "session_id": row.session_id,
        "agent_role": row.agent_role,
        "task_id": row.task_id,
        "packet_sha256": row.packet_sha256,
        "grant_ids": row.grant_ids,
        "tools_invoked": row.tools_invoked,
        "evidence_refs": row.evidence_refs,
        "started_at": row.started_at.isoformat(),
        "completed_at": row.completed_at.isoformat(),
        "status": row.status,
        "policy_decisions": row.policy_decisions,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "cost_usd": row.cost_usd,
    }


def passport_from_row(row: PassportRow) -> AgentPassport:
    return AgentPassport(
        passport_id=row.passport_id,
        mission_id=row.mission_id,
        session_id=row.session_id,
        agent_role=row.agent_role,
        task_id=row.task_id,
        packet_sha256=row.packet_sha256,
        grant_ids=list(row.grant_ids),
        tools_invoked=list(row.tools_invoked),
        evidence_refs=list(row.evidence_refs),
        started_at=row.started_at,
        completed_at=row.completed_at,
        status=row.status,
        policy_decisions=list(row.policy_decisions),
        token_usage=row.prompt_tokens + row.completion_tokens,
        cost_usd=Decimal(row.cost_usd),
        digest=row.digest,
    )


def passport_id_for(mission_id: str, session_id: str) -> str:
    digest = hashlib.sha256(f"{mission_id}|{session_id}".encode()).hexdigest()
    return f"passport-{digest[:20]}"


class PassportService:
    def __init__(
        self,
        session: AsyncSession,
        rate_card: ModelRateCard,
        budget_ceiling_usd: Decimal | None = None,
        broadcaster: MissionEventBroadcaster | None = None,
    ) -> None:
        self._session = session
        self._rate_card = rate_card
        self._ceiling = budget_ceiling_usd
        self._broadcaster = broadcaster
        self._costs = CostTracker(session)

    async def record_passport(
        self,
        mission_id: str,
        session_id: str,
        agent_role: str,
        task_id: str | None,
        packet_sha256: str,
        grant_ids: list[str],
        tools_invoked: list[str],
        evidence_refs: list[str],
        started_at: datetime,
        completed_at: datetime,
        status: str,
        policy_decisions: list[str],
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: Decimal | None = None,
    ) -> AgentPassport:
        """Record one passport; cost_usd (such as gateway credits) beats the token price."""
        passport_id = passport_id_for(mission_id, session_id)
        existing = await self._session.scalar(
            select(PassportRow.passport_id).where(PassportRow.passport_id == passport_id)
        )
        if existing is not None:
            raise PassportAlreadyRecordedError(f"passport {passport_id} already exists")
        cost = (
            quantize_usd(cost_usd)
            if cost_usd is not None
            else CostTracker.price(prompt_tokens, completion_tokens, self._rate_card)
        )
        row = PassportRow(
            passport_id=passport_id,
            mission_id=mission_id,
            session_id=session_id,
            agent_role=agent_role,
            task_id=task_id,
            packet_sha256=packet_sha256,
            grant_ids=[scrub(v) for v in grant_ids],
            tools_invoked=[scrub(v) for v in tools_invoked],
            evidence_refs=[scrub(v) for v in evidence_refs],
            started_at=started_at,
            completed_at=completed_at,
            status=status,
            policy_decisions=[scrub(v) for v in policy_decisions],
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=str(cost),
            digest="",
        )
        row.digest = canonical_digest(_digest_fields(row))
        self._session.add(row)
        await self._session.flush()
        passport = passport_from_row(row)
        await self._publish(
            mission_id,
            "passport_recorded",
            {"passport_id": passport_id, "agent_role": agent_role, "status": status},
        )
        await self._publish(
            mission_id,
            "graph.node_updated",
            {
                "id": run_node_id(session_id),
                "kind": "run",
                "role": agent_role,
                "status": map_run_status(status),
                "cost_usd": str(cost),
                "task_id": task_id,
            },
        )
        try:
            await self._costs.record_usage(
                mission_id,
                passport_id,
                prompt_tokens,
                completion_tokens,
                self._rate_card,
                self._ceiling,
                cost,
            )
        except BudgetExceededError as exc:
            await self._publish(
                mission_id,
                "guardian_alert",
                {
                    "finding_type": "BUDGET_ANOMALY",
                    "summary": str(exc),
                    "total_cost_usd": str(exc.summary.total_cost_usd),
                },
            )
            raise
        return passport

    async def list_passports(self, mission_id: str) -> list[AgentPassport]:
        rows = await self._session.scalars(
            select(PassportRow).where(PassportRow.mission_id == mission_id).order_by(PassportRow.id)
        )
        return [passport_from_row(r) for r in rows]

    async def verify_integrity(self, mission_id: str) -> list[str]:
        """Return the ids of passports whose stored digest no longer matches their fields."""
        rows = await self._session.scalars(
            select(PassportRow).where(PassportRow.mission_id == mission_id)
        )
        return [r.passport_id for r in rows if canonical_digest(_digest_fields(r)) != r.digest]

    async def _publish(self, mission_id: str, event_type: Any, payload: dict[str, Any]) -> None:
        if self._broadcaster is not None:
            await self._broadcaster.publish(
                SSEEventEnvelope(mission_id=mission_id, event_type=event_type, payload=payload)
            )
