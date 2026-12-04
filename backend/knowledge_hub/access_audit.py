"""Append-only record of every hub access decision made for an agent identity."""

from datetime import datetime

from sqlalchemy import Boolean, Integer, String
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from backend.contracts.permissions import AccessCheckDecision, AccessCheckRequest
from backend.db.models import Base, UTCDateTime, utcnow


class HubAccessAuditRow(Base):
    __tablename__ = "hub_access_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mission_id: Mapped[str] = mapped_column(String(64), index=True)
    agent_id: Mapped[str] = mapped_column(String(128))
    run_id: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(48))
    task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    action: Mapped[str] = mapped_column(String(8))
    zone: Mapped[str] = mapped_column(String(48))
    path: Mapped[str] = mapped_column(String(512))
    allowed: Mapped[bool] = mapped_column(Boolean)
    matched_rule: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


async def record_access(
    session: AsyncSession, req: AccessCheckRequest, decision: AccessCheckDecision
) -> HubAccessAuditRow:
    row = HubAccessAuditRow(
        mission_id=req.mission_id,
        agent_id=req.agent_id,
        run_id=req.agent_run_id,
        role=req.role.value,
        task_id=req.task_id,
        action=req.action.value,
        zone=req.zone.value,
        path=req.branch_path[:512],
        allowed=decision.allowed,
        matched_rule=decision.matched_rule[:256],
    )
    session.add(row)
    await session.flush()
    return row
