"""Shared helpers for orchestration services."""

from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import AgentRole
from backend.research_engine._common import log_completion, scoped_access


async def log_outcome(
    session: AsyncSession,
    mission_id: str,
    *,
    name: str,
    task_id: str,
    summary: str,
    outputs: list[str] | None = None,
    outstanding: list[str] | None = None,
    status: str = "COMPLETED",
    next_step: str = "",
) -> None:
    """Append a structured completion log entry on behalf of the backend service."""
    async with scoped_access(
        session, mission_id, role=AgentRole.MASTER, name=name, task_id=task_id
    ) as access:
        await log_completion(
            session,
            access,
            summary=summary,
            outputs=outputs or [],
            outstanding=outstanding,
            status=status,
            next_step=next_step,
        )
