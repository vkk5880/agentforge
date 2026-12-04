"""Mission event envelope and in-process fan-out broadcaster (shared by API and monitoring)."""

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

EventType = Literal[
    "stage_changed",
    "agent_started",
    "agent_completed",
    "issue_updated",
    "permission_decided",
    "guardian_alert",
    "passport_recorded",
    "graph.node_updated",
    "graph.edge_added",
    "graph.setting_changed",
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

    async def publish_to_active_missions(
        self, event_type: EventType, payload: dict[str, Any]
    ) -> int:
        """Send a system-wide change (settings, ACL) to every mission with a live stream."""
        mission_ids = sorted(set(self._subscribers) | set(self._history))
        for mission_id in mission_ids:
            await self.publish(
                SSEEventEnvelope(mission_id=mission_id, event_type=event_type, payload=payload)
            )
        return len(mission_ids)

    async def publish(self, event: SSEEventEnvelope) -> None:
        if event.event_type != "heartbeat":
            history = self._history.setdefault(event.mission_id, deque(maxlen=self._history_bound))
            history.append(event)
        for queue in tuple(self._subscribers.get(event.mission_id, ())):
            if queue.full():
                queue.get_nowait()  # a slow consumer loses its oldest frame, never blocks others
            queue.put_nowait(event)


async def publish_session_event(
    session: Any, mission_id: str, event_type: EventType, payload: dict[str, Any]
) -> None:
    """Publish through the broadcaster the API layer attached to the request session, if any."""
    broadcaster = session.info.get("broadcaster")
    if isinstance(broadcaster, MissionEventBroadcaster):
        await broadcaster.publish(
            SSEEventEnvelope(mission_id=mission_id, event_type=event_type, payload=payload)
        )
