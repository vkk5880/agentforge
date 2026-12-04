"""Live mission telemetry over Server-Sent Events with in-process asyncio fan-out."""

import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from backend.config import Settings
from backend.db import get_session_factory
from backend.db.models import MissionRow
from backend.monitoring.events import (
    HISTORY_BOUND,
    QUEUE_BOUND,
    EventType,
    MissionEventBroadcaster,
    SSEEventEnvelope,
)


def format_frame(event: SSEEventEnvelope) -> str:
    data = json.dumps(event.model_dump(mode="json"), sort_keys=True)
    return f"id: {event.event_id}\nevent: {event.event_type}\ndata: {data}\n\n"


async def mission_event_stream(
    broadcaster: MissionEventBroadcaster,
    mission_id: str,
    heartbeat_seconds: float,
    last_event_id: str | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncGenerator[str, None]:
    with broadcaster.subscribe(mission_id) as queue:
        for event in broadcaster.history_after(mission_id, last_event_id):
            yield format_frame(event)
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                if is_disconnected is not None and await is_disconnected():
                    return
                event = SSEEventEnvelope(mission_id=mission_id, event_type="heartbeat")
            yield format_frame(event)
            if is_disconnected is not None and await is_disconnected():
                return


def get_broadcaster(request: Request) -> MissionEventBroadcaster:
    broadcaster: MissionEventBroadcaster = request.app.state.broadcaster
    return broadcaster


Broadcaster = Annotated[MissionEventBroadcaster, Depends(get_broadcaster)]

router = APIRouter(prefix="/api/v1/missions", tags=["stream"])
stream_router = router


@router.get("/{mission_id}/stream")
async def stream_mission(
    mission_id: str,
    request: Request,
    broadcaster: Broadcaster,
    last_event_id: str | None = None,
) -> StreamingResponse:
    async with get_session_factory()() as session:  # released before the long-lived stream starts
        found = await session.scalar(
            select(MissionRow.mission_id).where(MissionRow.mission_id == mission_id)
        )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"mission {mission_id!r} not found")
    settings: Settings = request.app.state.settings
    header_id = request.headers.get("last-event-id")
    return StreamingResponse(
        mission_event_stream(
            broadcaster,
            mission_id,
            settings.sse_heartbeat_seconds,
            last_event_id or header_id,
            request.is_disconnected,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


__all__ = [
    "HISTORY_BOUND",
    "QUEUE_BOUND",
    "Broadcaster",
    "EventType",
    "MissionEventBroadcaster",
    "SSEEventEnvelope",
    "format_frame",
    "get_broadcaster",
    "mission_event_stream",
    "router",
    "stream_router",
]
