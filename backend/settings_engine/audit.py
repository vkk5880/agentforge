"""Writes the append-only settings audit trail."""

from typing import Any

from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.settings import SettingsAuditEntry
from backend.settings_engine.models import SettingsAuditRow


async def write_audit(
    session: AsyncSession,
    action: str,
    actor: str,
    actor_kind: str,
    subject: str,
    detail: dict[str, Any],
) -> SettingsAuditRow:
    row = SettingsAuditRow(
        action=action, actor=actor, actor_kind=actor_kind, subject=subject, detail_json=detail
    )
    session.add(row)
    await session.flush()
    return row


async def list_audit(
    session: AsyncSession, action: str | None = None, limit: int = 200
) -> list[SettingsAuditEntry]:
    stmt = select(SettingsAuditRow).order_by(SettingsAuditRow.id.desc()).limit(limit)
    if action is not None:
        stmt = stmt.where(SettingsAuditRow.action == action)
    rows = await session.scalars(stmt)
    detail_type = dict[str, JsonValue]
    return [
        SettingsAuditEntry(
            id=r.id,
            action=r.action,
            actor=r.actor,
            actor_kind=r.actor_kind,
            subject=r.subject,
            detail=detail_type(r.detail_json),
            created_at=r.created_at,
        )
        for r in rows
    ]
