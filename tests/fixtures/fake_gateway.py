"""Test-only Kiro gateway recorder implementing KiroGatewayClientProtocol."""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

from backend.agent_runtime.kiro_bridge import KiroRawRunResponse, KiroSpawnRequest

Responder = Callable[[KiroSpawnRequest], dict[str, Any]]


def default_output(_: KiroSpawnRequest) -> dict[str, Any]:
    return {"summary": "done", "structured_output": {"ok": True}}


class RecordingGateway:
    def __init__(
        self, responder: Responder = default_output, session_ids: list[str] | None = None
    ) -> None:
        self._responder = responder
        self._session_ids = list(session_ids) if session_ids else []
        self.requests: list[KiroSpawnRequest] = []
        self.sessions: list[str] = []
        self.terminated: list[str] = []

    async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse:
        self.requests.append(request)
        session_id = self._session_ids.pop(0) if self._session_ids else f"sess-{uuid4().hex}"
        self.sessions.append(session_id)
        return KiroRawRunResponse(
            run_id=f"run-{uuid4().hex}", session_id=session_id, output=self._responder(request)
        )

    async def terminate_session(self, session_id: str) -> None:
        self.terminated.append(session_id)
