"""Append-only shared watchlist of cross-cutting warnings. Entries are never edited or removed."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.mission import NonBlank
from backend.db.models import Base, UTCDateTime, utcnow


class WatchlistRow(Base):
    __tablename__ = "hub_shared_watchlist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    domain_tag: Mapped[str] = mapped_column(String(128))
    warning_text: Mapped[str] = mapped_column(Text)
    evidence_refs: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32))
    supersedes_entry_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    author_agent_id: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WatchlistEntryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    domain_tag: NonBlank = Field(max_length=128)
    warning_text: NonBlank = Field(max_length=2000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=50)
    requires_review: bool = False
    supersedes_entry_id: str | None = None


class WatchlistEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entry_id: str
    mission_id: str
    domain_tag: str
    warning_text: str
    evidence_refs: list[str]
    status: Literal["APPROVED", "PENDING_REVIEW"]
    supersedes_entry_id: str | None
    author_agent_id: str
    created_at: datetime


def _entry(row: WatchlistRow) -> WatchlistEntry:
    return WatchlistEntry(
        entry_id=row.entry_id,
        mission_id=row.mission_id,
        domain_tag=row.domain_tag,
        warning_text=row.warning_text,
        evidence_refs=list(row.evidence_refs),
        status="APPROVED" if row.status == "APPROVED" else "PENDING_REVIEW",
        supersedes_entry_id=row.supersedes_entry_id,
        author_agent_id=row.author_agent_id,
        created_at=row.created_at,
    )


class SharedWatchlistService:
    """Deliberately exposes submit and list only: no update or delete path exists."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def submit_entry(
        self, mission_id: str, entry: WatchlistEntryCreate, author_agent_id: str
    ) -> WatchlistEntry:
        row = WatchlistRow(
            entry_id=uuid4().hex,
            mission_id=mission_id,
            domain_tag=entry.domain_tag,
            warning_text=entry.warning_text,
            evidence_refs=list(entry.evidence_refs),
            status="PENDING_REVIEW" if entry.requires_review else "APPROVED",
            supersedes_entry_id=entry.supersedes_entry_id,
            author_agent_id=author_agent_id,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return _entry(row)

    async def list_active_entries(
        self, mission_id: str, domain_tag: str | None = None
    ) -> list[WatchlistEntry]:
        stmt = select(WatchlistRow).where(
            WatchlistRow.mission_id == mission_id, WatchlistRow.status == "APPROVED"
        )
        if domain_tag is not None:
            stmt = stmt.where(WatchlistRow.domain_tag == domain_tag)
        rows = await self._session.scalars(stmt.order_by(WatchlistRow.id))
        entries = [_entry(r) for r in rows]
        superseded = {e.supersedes_entry_id for e in entries if e.supersedes_entry_id}
        return [e for e in entries if e.entry_id not in superseded]
