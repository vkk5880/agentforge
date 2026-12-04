"""Seven-zone Central Knowledge Hub artifact store with immutable versioning."""

import hashlib
from datetime import datetime
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.contracts.permissions import HubZone, normalize_branch_path, path_within
from backend.db.models import Base, UTCDateTime, utcnow


class HubAuthorityError(ValueError):
    """Raised when a write lacks the authority its zone demands."""


class HubArtifactRow(Base):
    __tablename__ = "hub_artifacts"
    __table_args__ = (
        UniqueConstraint("mission_id", "zone", "branch_path", "version", name="uq_hub_artifact"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    artifact_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    zone: Mapped[str] = mapped_column(String(48))
    branch_path: Mapped[str] = mapped_column(String(512))
    version: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255), default="")
    content: Mapped[str] = mapped_column(Text)
    sha256_digest: Mapped[str] = mapped_column(String(64))
    author_agent_id: Mapped[str] = mapped_column(String(128))
    author_role: Mapped[str] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class HubArtifactWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str = Field(min_length=1, max_length=200_000)
    title: str = Field(default="", max_length=255)


class HubArtifactRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str
    mission_id: str
    zone: str
    branch_path: str
    version: int
    title: str
    content: str
    sha256_digest: str
    author_agent_id: str
    author_role: str
    created_at: datetime


def _record(row: HubArtifactRow) -> HubArtifactRecord:
    return HubArtifactRecord(
        artifact_id=row.artifact_id,
        mission_id=row.mission_id,
        zone=row.zone,
        branch_path=row.branch_path,
        version=row.version,
        title=row.title,
        content=row.content,
        sha256_digest=row.sha256_digest,
        author_agent_id=row.author_agent_id,
        author_role=row.author_role,
        created_at=row.created_at,
    )


class KnowledgeHubRepository:
    """Artifacts are append-only: every write creates the next version of its path."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def write_artifact(
        self,
        mission_id: str,
        zone: str,
        branch_path: str,
        payload: HubArtifactWrite,
        author_agent_id: str,
        author_role: str,
    ) -> HubArtifactRecord:
        hub_zone = HubZone(zone)
        path = normalize_branch_path(branch_path)
        if hub_zone is HubZone.MISSION_CHARTER and author_role != "MASTER":
            raise HubAuthorityError("MISSION_CHARTER writes require MASTER authority")
        latest = await self._session.scalar(
            select(func.max(HubArtifactRow.version)).where(
                HubArtifactRow.mission_id == mission_id,
                HubArtifactRow.zone == hub_zone.value,
                HubArtifactRow.branch_path == path,
            )
        )
        row = HubArtifactRow(
            artifact_id=uuid4().hex,
            mission_id=mission_id,
            zone=hub_zone.value,
            branch_path=path,
            version=(latest or 0) + 1,
            title=payload.title,
            content=payload.content,
            sha256_digest=hashlib.sha256(payload.content.encode("utf-8")).hexdigest(),
            author_agent_id=author_agent_id,
            author_role=author_role,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return _record(row)

    async def read_artifact(
        self, mission_id: str, zone: str, branch_path: str, version: int | None = None
    ) -> HubArtifactRecord | None:
        stmt = select(HubArtifactRow).where(
            HubArtifactRow.mission_id == mission_id,
            HubArtifactRow.zone == HubZone(zone).value,
            HubArtifactRow.branch_path == normalize_branch_path(branch_path),
        )
        if version is not None:
            stmt = stmt.where(HubArtifactRow.version == version)
        row = await self._session.scalar(stmt.order_by(HubArtifactRow.version.desc()).limit(1))
        return _record(row) if row else None

    async def list_zone_artifacts(
        self, mission_id: str, zone: str, branch_prefix: str | None = None
    ) -> list[HubArtifactRecord]:
        rows = await self._session.scalars(
            select(HubArtifactRow)
            .where(
                HubArtifactRow.mission_id == mission_id,
                HubArtifactRow.zone == HubZone(zone).value,
            )
            .order_by(HubArtifactRow.branch_path, HubArtifactRow.version)
        )
        records = [_record(r) for r in rows]
        if branch_prefix is None:
            return records
        prefix = normalize_branch_path(branch_prefix)
        return [r for r in records if path_within(r.branch_path, prefix)]
