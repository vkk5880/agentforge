"""Test-only HTTP emulation of the Kiro Crew gateway endpoints AgentForge uses.

It follows the real shape: app token exchange with ``X-App-Secret``, the ``mc_token_<port>``
cookie, ``POST /api/spawn``, ``GET /api/spawn/{id}?wait_secs=N``, ``DELETE /api/spawn/{id}``,
``GET /api/models`` and ``GET /api/agents/catalog``. It records every spawn body so tests can
assert the isolation flags and that every run was deleted.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.agent_runtime import KiroSpawnRequest

Responder = Callable[[KiroSpawnRequest], dict[str, Any]]


class FakeKiroCrew:
    def __init__(
        self,
        responder: Responder,
        app_name: str = "agentforge",
        secret: str = "test-secret",
        token_ttl: float = 3600.0,
    ) -> None:
        self.responder = responder
        self.app_name = app_name
        self.secret = secret
        self.token_ttl = token_ttl
        self.tokens: set[str] = set()
        self.token_exchanges = 0
        self.registrations: list[dict[str, Any]] = []
        self.spawn_bodies: list[dict[str, Any]] = []
        self.spawn_log: list[tuple[str, dict[str, Any]]] = []
        self.requested_paths: list[tuple[str, str]] = []
        self.deleted: list[str] = []
        self.failed_runs: set[str] = set()
        self.runs: dict[str, dict[str, Any]] = {}
        self.hang = False
        self.models: list[dict[str, str]] = [
            {"name": "auto", "description": ""},
            {"name": "claude-sonnet-4", "description": "Balanced"},
            {"name": "claude-opus-4", "description": "Strongest"},
        ]
        self.models_status = 200
        self.forced_result: str | None = None
        self.forced_outcome: str | None = None
        self.credits: float | None = None
        self.app = self._build()

    def expire_tokens(self) -> None:
        """Make every issued token invalid, so the next call answers 401."""
        self.tokens.clear()

    def _authorized(self, request: Request) -> bool:
        return any(
            name.startswith("mc_token_") and value in self.tokens
            for name, value in request.cookies.items()
        )

    @staticmethod
    def _unauthorized() -> JSONResponse:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    def _request_for(self, body: dict[str, Any]) -> KiroSpawnRequest:
        role = str(body["agent"]).split("--", 1)[1]
        prompt, _, payload = str(body["task"]).rpartition("\n\n")
        return KiroSpawnRequest(
            role=role,
            packet_id=str(body.get("label", "")),
            system_prompt=prompt,
            task_payload_json=payload,
        )

    def _build(self) -> FastAPI:
        app = FastAPI(title="Kiro Crew gateway emulation (tests)")

        @app.get("/health")
        async def health() -> dict[str, str]:
            return {"status": "ok"}

        @app.post("/api/apps/register")
        async def register(request: Request) -> JSONResponse:
            """Self-managed registration: the response carries the stored app secret."""
            self.requested_paths.append(("POST", request.url.path))
            body = await request.json()
            if not isinstance(body, dict) or not all(
                body.get(key) for key in ("name", "version", "displayName")
            ):
                return JSONResponse(
                    {"error": "name, version, and displayName are required"}, status_code=400
                )
            self.registrations.append(body)
            if body["name"] != self.app_name:
                return JSONResponse({"error": "unexpected app name"}, status_code=400)
            return JSONResponse(
                {"ok": True, "name": body["name"], "secret": self.secret}, status_code=201
            )

        @app.post("/api/apps/{name}/token")
        async def token(name: str, request: Request) -> JSONResponse:
            self.requested_paths.append(("POST", request.url.path))
            if name != self.app_name or request.headers.get("X-App-Secret") != self.secret:
                return JSONResponse({"error": "invalid app secret"}, status_code=401)
            value = f"tok-{uuid4().hex}"
            self.tokens.add(value)
            self.token_exchanges += 1
            return JSONResponse({"token": value, "expires_in": self.token_ttl})

        @app.post("/api/spawn")
        async def spawn(request: Request) -> JSONResponse:
            self.requested_paths.append(("POST", request.url.path))
            if not self._authorized(request):
                return self._unauthorized()
            body: dict[str, Any] = await request.json()
            self.spawn_bodies.append(body)
            agent = str(body.get("agent", "")).strip()
            if not agent or not agent.startswith(f"{self.app_name}--") or not body.get("task"):
                return JSONResponse(
                    {"error": "spawn needs an app agent", "code": "spawn_rejected"},
                    status_code=400,
                )
            run_id = f"run-{uuid4().hex[:12]}"
            run: dict[str, Any] = {"id": run_id, "task": body["task"], "done": True}
            if self.forced_result is not None:
                run["outcome"] = self.forced_outcome or "completed"
                run["result"] = self.forced_result
            else:
                try:
                    output = self.responder(self._request_for(body))
                    run["outcome"] = self.forced_outcome or "completed"
                    run["result"] = json.dumps(output)
                    if self.credits is not None:
                        run["credits"] = self.credits
                except Exception as exc:
                    run["outcome"] = "failed"
                    self.failed_runs.add(run_id)
                    run["error"] = str(exc)
                    run["result"] = ""
            self.runs[run_id] = run
            self.spawn_log.append((run_id, body))
            return JSONResponse({"id": run_id, "task": body["task"], "status": "spawned"})

        @app.get("/api/spawn/{run_id}")
        async def poll(run_id: str, request: Request, wait_secs: int = 0) -> JSONResponse:
            self.requested_paths.append(("GET", request.url.path))
            if not self._authorized(request):
                return self._unauthorized()
            run = self.runs.get(run_id)
            if run is None:
                return JSONResponse({"error": "not found", "code": "task_scope_denied"}, 404)
            if self.hang:
                await asyncio.sleep(min(wait_secs, 0.05))
                return JSONResponse({"id": run_id, "done": False, "turns": 1})
            return JSONResponse(run)

        @app.delete("/api/spawn/{run_id}")
        async def delete(run_id: str, request: Request) -> JSONResponse:
            self.requested_paths.append(("DELETE", request.url.path))
            if not self._authorized(request):
                return self._unauthorized()
            if self.runs.pop(run_id, None) is None:
                return JSONResponse({"error": "not found", "code": "task_scope_denied"}, 404)
            self.deleted.append(run_id)
            return JSONResponse({"id": run_id, "deleted": True})

        @app.get("/api/models")
        async def models(request: Request) -> JSONResponse:
            if not self._authorized(request):
                return self._unauthorized()
            if self.models_status != 200:
                return JSONResponse(
                    {"error": "harness signed out", "code": "harness_signed_out"},
                    status_code=self.models_status,
                )
            return JSONResponse(self.models)

        @app.get("/api/agents/catalog")
        async def catalog(request: Request) -> JSONResponse:
            if not self._authorized(request):
                return self._unauthorized()
            return JSONResponse(
                {
                    "bots": [{"name": f"{self.app_name}--master"}],
                    "templates": [{"name": "ticket-analyst"}],
                }
            )

        return app
