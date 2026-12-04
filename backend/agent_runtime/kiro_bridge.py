"""Kiro Crew gateway adapter. Exposes spawn_run and terminate_session only."""

from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict


class SessionIsolationViolationError(Exception):
    pass


class KiroGatewayError(Exception):
    pass


class KiroSpawnRequest(BaseModel):
    """Every inheritance and retention switch is hard-locked to False."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    role: str
    packet_id: str
    system_prompt: str
    task_payload_json: str
    include_memory: Literal[False] = False
    include_lessons: Literal[False] = False
    include_project: Literal[False] = False
    keep: Literal[False] = False


class KiroRawRunResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    run_id: str
    session_id: str
    output: dict[str, Any]


class KiroGatewayClientProtocol(Protocol):
    async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse: ...

    async def terminate_session(self, session_id: str) -> None: ...


_FLAGS = ("include_memory", "include_lessons", "include_project", "keep")


class HttpKiroGatewayClient:
    def __init__(
        self,
        base_url: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url, timeout=timeout_seconds, transport=transport
        )

    async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse:
        payload = request.model_dump()
        for flag in _FLAGS:
            if payload.get(flag) is not False:
                raise SessionIsolationViolationError(f"{flag} must be false on every spawn")
        try:
            response = await self._client.post("/api/v1/runs/spawn", json=payload)
            response.raise_for_status()
            return KiroRawRunResponse.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise KiroGatewayError(f"spawn_run failed: {exc}") from exc

    async def terminate_session(self, session_id: str) -> None:
        try:
            response = await self._client.post(f"/api/v1/sessions/{session_id}/terminate")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise KiroGatewayError(f"terminate_session failed: {exc}") from exc

    async def aclose(self) -> None:
        await self._client.aclose()
