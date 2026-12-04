"""Scripted Kiro gateway served over HTTP for the end-to-end suite.

Start it with uvicorn on module tests.e2e.support.gateway_server:app.

It implements the two gateway endpoints the backend uses and records what it saw, so specs can
prove that every agent run was a fresh, isolated, terminated session.
"""

from typing import Any
from uuid import uuid4

from fastapi import FastAPI, HTTPException

from backend.agent_runtime import KiroSpawnRequest
from tests.e2e.support.studio import GatewayFailure, Studio

app = FastAPI(title="Scripted Kiro gateway (e2e)")
_studio = Studio()
_spawns: list[dict[str, Any]] = []
_terminated: list[str] = []


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/runs/spawn")
async def spawn(request: KiroSpawnRequest) -> dict[str, Any]:
    session_id = f"sess-{uuid4().hex[:12]}"
    try:
        output = _studio.respond(request)
    except GatewayFailure as exc:
        _spawns.append({"role": request.role, "session_id": session_id, "failed": True})
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _spawns.append(
        {
            "role": request.role,
            "session_id": session_id,
            "failed": False,
            "flags": {
                "include_memory": request.include_memory,
                "include_lessons": request.include_lessons,
                "include_project": request.include_project,
                "keep": request.keep,
            },
        }
    )
    return {"run_id": f"run-{uuid4().hex[:12]}", "session_id": session_id, "output": output}


@app.post("/api/v1/sessions/{session_id}/terminate")
async def terminate(session_id: str) -> dict[str, str]:
    _terminated.append(session_id)
    return {"status": "terminated"}


@app.get("/_e2e/spawns")
async def spawns() -> dict[str, Any]:
    return {"spawns": _spawns, "terminated": _terminated}
