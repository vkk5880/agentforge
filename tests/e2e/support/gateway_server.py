"""Scripted Kiro Crew gateway served over HTTP for the end-to-end suite.

Start it with uvicorn on module tests.e2e.support.gateway_server:app.

It emulates the real Kiro Crew gateway shape (token exchange, spawn, poll, delete) around the
scripted studio and records what it saw, so specs can prove that every agent run was a fresh,
isolated run that was deleted afterwards.
"""

from typing import Any

from tests.e2e.support.studio import Studio
from tests.fixtures.fake_kiro_crew import FakeKiroCrew

APP_NAME = "agentforge"  # keep in sync with KIRO_APP_NAME in env.ts
APP_SECRET = "e2e-app-secret"  # keep in sync with KIRO_APP_SECRET in env.ts

_studio = Studio()
_gateway = FakeKiroCrew(_studio.respond, app_name=APP_NAME, secret=APP_SECRET)
app = _gateway.app


@app.get("/_e2e/spawns")
async def spawns() -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for run_id, body in _gateway.spawn_log:
        entries.append(
            {
                "role": str(body["agent"]).split("--", 1)[1],
                "session_id": run_id,
                "failed": run_id in _gateway.failed_runs,
                "flags": {
                    flag: body.get(flag)
                    for flag in ("include_memory", "include_lessons", "include_project", "keep")
                },
            }
        )
    return {"spawns": entries, "terminated": list(_gateway.deleted)}
