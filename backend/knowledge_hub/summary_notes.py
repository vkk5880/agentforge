"""Concise per-branch summary notes: the cross-branch sharing surface of the hub."""

from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Integer, String, Text, UniqueConstraint, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.permissions import normalize_branch_path, path_within
from backend.db.models import Base, UTCDateTime, utcnow

MAX_SUMMARY_CHARS = 1200


class SummaryNoteRow(Base):
    __tablename__ = "hub_summary_notes"
    __table_args__ = (UniqueConstraint("mission_id", "branch_path", name="uq_hub_summary_branch"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    note_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    branch_path: Mapped[str] = mapped_column(String(512))
    summary: Mapped[str] = mapped_column(Text)
    evidence_refs: Mapped[list[str]] = mapped_column(JSON)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    author_agent_id: Mapped[str] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class SummaryNoteWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    summary: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)
    evidence_refs: list[str] = Field(min_length=1)

    @field_validator("summary")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("summary must not be blank")
        return value

    @field_validator("evidence_refs")
    @classmethod
    def _refs(cls, value: list[str]) -> list[str]:
        if any(not v.strip() for v in value):
            raise ValueError("evidence_refs must be non-empty identifiers")
        return value


class SummaryNoteRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    note_id: str
    mission_id: str
    branch_path: str
    summary: str
    evidence_refs: list[str]
    revision: int
    author_agent_id: str
    updated_at: datetime


def _record(row: SummaryNoteRow) -> SummaryNoteRecord:
    return SummaryNoteRecord(
        note_id=row.note_id,
        mission_id=row.mission_id,
        branch_path=row.branch_path,
        summary=row.summary,
        evidence_refs=list(row.evidence_refs),
        revision=row.revision,
        author_agent_id=row.author_agent_id,
        updated_at=row.updated_at,
    )


class SummaryNoteService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_summary(
        self, mission_id: str, branch_path: str, summary: SummaryNoteWrite, author_agent_id: str
    ) -> SummaryNoteRecord:
        path = normalize_branch_path(branch_path)
        row = await self._session.scalar(
            select(SummaryNoteRow).where(
                SummaryNoteRow.mission_id == mission_id, SummaryNoteRow.branch_path == path
            )
        )
        if row is None:
            row = SummaryNoteRow(
                note_id=uuid4().hex,
                mission_id=mission_id,
                branch_path=path,
                summary=summary.summary,
                evidence_refs=list(summary.evidence_refs),
                revision=1,
                author_agent_id=author_agent_id,
            )
            self._session.add(row)
        else:
            row.summary = summary.summary
            row.evidence_refs = list(summary.evidence_refs)
            row.revision += 1
            row.author_agent_id = author_agent_id
            row.updated_at = utcnow()
        await self._session.flush()
        await self._session.refresh(row)
        return _record(row)

    async def get_summaries(
        self, mission_id: str, branch_prefix: str | None = None
    ) -> list[SummaryNoteRecord]:
        rows = await self._session.scalars(
            select(SummaryNoteRow)
            .where(SummaryNoteRow.mission_id == mission_id)
            .order_by(SummaryNoteRow.branch_path)
        )
        records = [_record(r) for r in rows]
        if branch_prefix is None:
            return records
        prefix = normalize_branch_path(branch_prefix)
        return [r for r in records if path_within(r.branch_path, prefix)]
