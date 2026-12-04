"""Append-only structured completion logs. Raw transcripts and reasoning are rejected."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.mission import NonBlank
from backend.db.models import Base, UTCDateTime, utcnow


class AgentLogRow(Base):
    __tablename__ = "hub_agent_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(128))
    task_id: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    completed_summary: Mapped[str] = mapped_column(Text)
    output_paths: Mapped[list[str]] = mapped_column(JSON)
    outstanding_items: Mapped[list[str]] = mapped_column(JSON)
    next_step: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AgentCompletionLog(BaseModel):
    """extra='forbid' rejects `messages`, `transcript`, `chain_of_thought` and any other key."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mission_id: NonBlank
    agent_id: NonBlank
    task_id: NonBlank
    role: NonBlank
    status: NonBlank
    completed_summary: str = Field(min_length=1, max_length=2000)
    output_paths: list[str] = Field(default_factory=list, max_length=100)
    outstanding_items: list[str] = Field(default_factory=list, max_length=100)
    next_step: str = Field(default="", max_length=1000)
    created_at: datetime | None = None


class AgentLogService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def append_completion_log(self, log_entry: AgentCompletionLog) -> AgentCompletionLog:
        row = AgentLogRow(
            mission_id=log_entry.mission_id,
            agent_id=log_entry.agent_id,
            task_id=log_entry.task_id,
            role=log_entry.role,
            status=log_entry.status,
            completed_summary=log_entry.completed_summary,
            output_paths=list(log_entry.output_paths),
            outstanding_items=list(log_entry.outstanding_items),
            next_step=log_entry.next_step,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return self._to_model(row)

    async def list_logs(
        self, mission_id: str, task_id: str | None = None
    ) -> list[AgentCompletionLog]:
        stmt = select(AgentLogRow).where(AgentLogRow.mission_id == mission_id)
        if task_id is not None:
            stmt = stmt.where(AgentLogRow.task_id == task_id)
        rows = await self._session.scalars(stmt.order_by(AgentLogRow.id))
        return [self._to_model(r) for r in rows]

    @staticmethod
    def _to_model(row: AgentLogRow) -> AgentCompletionLog:
        return AgentCompletionLog(
            mission_id=row.mission_id,
            agent_id=row.agent_id,
            task_id=row.task_id,
            role=row.role,
            status=row.status,
            completed_summary=row.completed_summary,
            output_paths=list(row.output_paths),
            outstanding_items=list(row.outstanding_items),
            next_step=row.next_step,
            created_at=row.created_at,
        )
