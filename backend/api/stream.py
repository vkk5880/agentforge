"""Live mission telemetry over Server-Sent Events with in-process asyncio fan-out."""

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from backend.config import Settings
from backend.db import get_session_factory
from backend.db.models import MissionRow

EventType = Literal[
    "stage_changed",
    "agent_started",
    "agent_completed",
    "issue_updated",
    "permission_decided",
    "guardian_alert",
    "passport_recorded",
    "heartbeat",
]

QUEUE_BOUND = 256
HISTORY_BOUND = 512


class SSEEventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(default_factory=lambda: uuid4().hex)
    mission_id: str
    event_type: EventType
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payload: dict[str, Any] = Field(default_factory=dict)


class MissionEventBroadcaster:
    """Per-mission fan-out with bounded subscriber queues and a bounded replay history."""

    def __init__(self, queue_bound: int = QUEUE_BOUND, history_bound: int = HISTORY_BOUND) -> None:
        self._queue_bound = queue_bound
        self._subscribers: dict[str, set[asyncio.Queue[SSEEventEnvelope]]] = {}
        self._history: dict[str, deque[SSEEventEnvelope]] = {}
        self._history_bound = history_bound

    def subscriber_count(self, mission_id: str) -> int:
        return len(self._subscribers.get(mission_id, ()))

    def total_subscribers(self) -> int:
        return sum(len(queues) for queues in self._subscribers.values())

    @contextmanager
    def subscribe(self, mission_id: str) -> Iterator[asyncio.Queue[SSEEventEnvelope]]:
        queue: asyncio.Queue[SSEEventEnvelope] = asyncio.Queue(maxsize=self._queue_bound)
        self._subscribers.setdefault(mission_id, set()).add(queue)
        try:
            yield queue
        finally:
            queues = self._subscribers.get(mission_id)
            if queues is not None:
                queues.discard(queue)
                if not queues:
                    del self._subscribers[mission_id]

    def history_after(self, mission_id: str, last_event_id: str | None) -> list[SSEEventEnvelope]:
        events = list(self._history.get(mission_id, ()))
        if last_event_id is None:
            return []
        for index, event in enumerate(events):
            if event.event_id == last_event_id:
                return events[index + 1 :]
        return events

    async def publish(self, event: SSEEventEnvelope) -> None:
        if event.event_type != "heartbeat":
            history = self._history.setdefault(event.mission_id, deque(maxlen=self._history_bound))
            history.append(event)
        for queue in tuple(self._subscribers.get(event.mission_id, ())):
            if queue.full():
                queue.get_nowait()  # a slow consumer loses its oldest frame, never blocks others
            queue.put_nowait(event)


def format_frame(event: SSEEventEnvelope) -> str:
    data = json.dumps(event.model_dump(mode="json"), sort_keys=True)
    return f"id: {event.event_id}\nevent: {event.event_type}\ndata: {data}\n\n"


async def mission_event_stream(
    broadcaster: MissionEventBroadcaster,
    mission_id: str,
    heartbeat_seconds: float,
    last_event_id: str | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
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
