"""Cross-agent research request queue with atomic, race-free claiming."""

from datetime import datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Integer, String, Text, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import JSON

from backend.contracts.mission import NonBlank
from backend.contracts.permissions import normalize_branch_path, path_within
from backend.db.models import Base, UTCDateTime, utcnow


class RequestStatus(StrEnum):
    OPEN = "OPEN"
    CLAIMED = "CLAIMED"
    COMPLETED = "COMPLETED"


class RequestAlreadyClaimedError(Exception):
    pass


class RequestNotFoundError(LookupError):
    pass


class RequestOwnershipError(Exception):
    """Completion attempted by an agent that does not hold the claim."""


class ResearchRequestRow(Base):
    __tablename__ = "hub_research_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), unique=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    source_agent_id: Mapped[str] = mapped_column(String(128))
    finding: Mapped[str] = mapped_column(Text)
    suggested_destination: Mapped[str] = mapped_column(String(512))
    evidence_refs: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))
    claiming_agent_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    target_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    resolution_artifact_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class ResearchRequestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    finding: NonBlank = Field(max_length=4000)
    suggested_destination: NonBlank = Field(max_length=512)
    evidence_refs: list[str] = Field(default_factory=list, max_length=50)


class ResearchRequestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    mission_id: str
    source_agent_id: str
    finding: str
    suggested_destination: str
    evidence_refs: list[str]
    status: RequestStatus
    claiming_agent_id: str | None
    target_task_id: str | None
    claimed_at: datetime | None
    resolution_artifact_path: str | None
    completed_at: datetime | None
    created_at: datetime


def _record(row: ResearchRequestRow) -> ResearchRequestRecord:
    return ResearchRequestRecord(
        request_id=row.request_id,
        mission_id=row.mission_id,
        source_agent_id=row.source_agent_id,
        finding=row.finding,
        suggested_destination=row.suggested_destination,
        evidence_refs=list(row.evidence_refs),
        status=RequestStatus(row.status),
        claiming_agent_id=row.claiming_agent_id,
        target_task_id=row.target_task_id,
        claimed_at=row.claimed_at,
        resolution_artifact_path=row.resolution_artifact_path,
        completed_at=row.completed_at,
        created_at=row.created_at,
    )


class CrossAgentRequestQueue:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def enqueue_request(
        self, mission_id: str, req: ResearchRequestCreate, source_agent_id: str
    ) -> ResearchRequestRecord:
        row = ResearchRequestRow(
            request_id=uuid4().hex,
            mission_id=mission_id,
            source_agent_id=source_agent_id,
            finding=req.finding,
            suggested_destination=normalize_branch_path(req.suggested_destination),
            evidence_refs=list(req.evidence_refs),
            status=RequestStatus.OPEN.value,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return _record(row)

    async def get_request(self, mission_id: str, request_id: str) -> ResearchRequestRecord:
        row = await self._session.scalar(
            select(ResearchRequestRow).where(
                ResearchRequestRow.mission_id == mission_id,
                ResearchRequestRow.request_id == request_id,
            )
        )
        if row is None:
            raise RequestNotFoundError(request_id)
        await self._session.refresh(row)
        return _record(row)

    async def claim_request(
        self, mission_id: str, request_id: str, claiming_agent_id: str, target_task_id: str
    ) -> ResearchRequestRecord:
        """Single conditional UPDATE: exactly one concurrent caller can win."""
        result = await self._session.execute(
            update(ResearchRequestRow)
            .where(
                ResearchRequestRow.mission_id == mission_id,
                ResearchRequestRow.request_id == request_id,
                ResearchRequestRow.status == RequestStatus.OPEN.value,
            )
            .values(
                status=RequestStatus.CLAIMED.value,
                claiming_agent_id=claiming_agent_id,
                target_task_id=target_task_id,
                claimed_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await self.get_request(mission_id, request_id)  # raises RequestNotFoundError
            raise RequestAlreadyClaimedError(f"request {request_id} is not open")
        return await self.get_request(mission_id, request_id)

    async def complete_request(
        self,
        mission_id: str,
        request_id: str,
        claiming_agent_id: str,
        resolution_artifact_path: str,
    ) -> ResearchRequestRecord:
        path = normalize_branch_path(resolution_artifact_path)
        result = await self._session.execute(
            update(ResearchRequestRow)
            .where(
                ResearchRequestRow.mission_id == mission_id,
                ResearchRequestRow.request_id == request_id,
                ResearchRequestRow.status == RequestStatus.CLAIMED.value,
                ResearchRequestRow.claiming_agent_id == claiming_agent_id,
            )
            .values(
                status=RequestStatus.COMPLETED.value,
                resolution_artifact_path=path,
                completed_at=utcnow(),
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:  # type: ignore[attr-defined]
            await self.get_request(mission_id, request_id)
            raise RequestOwnershipError(
                f"request {request_id} is not claimed by agent {claiming_agent_id!r}"
            )
        return await self.get_request(mission_id, request_id)

    async def list_open_requests(
        self, mission_id: str, suggested_destination_prefix: str | None = None
    ) -> list[ResearchRequestRecord]:
        rows = await self._session.scalars(
            select(ResearchRequestRow)
            .where(
                ResearchRequestRow.mission_id == mission_id,
                ResearchRequestRow.status == RequestStatus.OPEN.value,
            )
            .order_by(ResearchRequestRow.id)
        )
        records = [_record(r) for r in rows]
        if suggested_destination_prefix is None:
            return records
        prefix = normalize_branch_path(suggested_destination_prefix)
        return [r for r in records if path_within(r.suggested_destination, prefix)]

    async def list_all_requests(self, mission_id: str) -> list[ResearchRequestRecord]:
        """Full audit history including claimed and completed rows."""
        rows = await self._session.scalars(
            select(ResearchRequestRow)
            .where(ResearchRequestRow.mission_id == mission_id)
            .order_by(ResearchRequestRow.id)
        )
        return [_record(r) for r in rows]
