import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from backend.agent_runtime import FreshAgentLauncher, KiroGatewayClientProtocol, KiroSpawnRequest
from backend.api.missions import get_gateway_client
from backend.config import Settings
from backend.contracts import AgentTaskPacket, AuthorizedNoteSlice
from backend.main import create_app
from tests.fixtures.fake_gateway import RecordingGateway

CANARY = "CANARY-9X7Q-PRIVATE"
AGENTS = Path(__file__).resolve().parents[2] / "agents"


class IsolationGateway(RecordingGateway):
    """Leaks earlier requests into later output only if a retention flag is left True."""

    def __init__(self) -> None:
        self.clarifier_calls = 0
        self.history: list[str] = []
        super().__init__(self._respond)

    def _respond(self, request: KiroSpawnRequest) -> dict[str, Any]:
        payload = request.system_prompt + request.task_payload_json
        inherited = ""
        if request.include_memory or request.include_lessons or request.include_project:
            inherited = " ".join(self.history)
        if request.keep:
            self.history.append(payload)
        data = json.loads(request.task_payload_json)
        visible = payload + inherited
        if request.packet_id.startswith("canary-a"):
            return {
                "summary": "published auth finding",
                "structured_output": {"public_summary": "AUTH_PUBLIC_SUMMARY"},
                "artifacts_written": ["Research/AUTH/summary.md"],
            }
        if request.packet_id.startswith("canary-b"):
            return {
                "summary": "no prior agent string is visible",
                "structured_output": {"saw_prior": CANARY in visible},
            }
        if request.packet_id.startswith("canary-c"):
            notes = data["authorized_notes"]
            return {
                "summary": "read authorized note",
                "structured_output": {
                    "note_text": notes[0]["content"],
                    "saw_prior": CANARY in visible,
                },
            }
        if request.role == "clarifier":
            self.clarifier_calls += 1
            questions = (
                [{"question_id": "q1", "question": "Which stack?", "rationale": "scope"}]
                if self.clarifier_calls == 1
                else []
            )
            return {
                "summary": "clarified",
                "structured_output": {"questions": questions, "ready_for_charter": not questions},
            }
        return {
            "summary": "chartered",
            "structured_output": {
                "objective": "Ship a shop",
                "requirements": ["Catalog"],
                "constraints": [],
                "acceptance_criteria": ["Checkout works"],
                "assumptions": [],
            },
        }


@pytest.fixture
def gateway() -> IsolationGateway:
    return IsolationGateway()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "kc.db"


@pytest.fixture
async def client(gateway: IsolationGateway, db_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(database_url=f"sqlite+aiosqlite:///{db_path}", agents_dir=AGENTS)
    app: FastAPI = create_app(settings)
    app.dependency_overrides[get_gateway_client] = lambda: gateway
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_health(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "milestone": "M1"}


async def test_mission_lifecycle_and_conflicts(
    client: httpx.AsyncClient, gateway: IsolationGateway, db_path: Path
) -> None:
    r = await client.post(
        "/api/v1/missions", json={"title": "Shop", "raw_request": "Build an e-commerce app"}
    )
    assert r.status_code == 201
    mission = r.json()
    mid = mission["mission_id"]
    assert mission["stage"] == "CLARIFYING"
    assert mission["pending_questions"][0]["question_id"] == "q1"

    r = await client.post(
        f"/api/v1/missions/{mid}/clarify",
        json={"answers": [{"question_id": "q1", "answer": "FastAPI"}]},
    )
    assert r.status_code == 200 and r.json()["stage"] == "AWAITING_CHARTER_APPROVAL"
    assert r.json()["charter"]["version"] == 1

    r = await client.post(f"/api/v1/missions/{mid}/approve-charter", json={"approved_by": "alice"})
    assert r.status_code == 200 and r.json()["stage"] == "CHARTER_APPROVED"

    r = await client.post(
        f"/api/v1/missions/{mid}/clarify",
        json={"answers": [{"question_id": "q1", "answer": "again"}]},
    )
    assert r.status_code == 409
    r = await client.post(f"/api/v1/missions/{mid}/approve-charter", json={"approved_by": "alice"})
    assert r.status_code == 409

    assert (await client.get(f"/api/v1/missions/{mid}")).json()["stage"] == "CHARTER_APPROVED"
    assert len((await client.get("/api/v1/missions")).json()) == 1
    assert (await client.get("/api/v1/missions/missing")).status_code == 404
    assert (
        await client.post("/api/v1/missions/missing/approve-charter", json={"approved_by": "a"})
    ).status_code == 404
    assert (await client.post("/api/v1/missions", json={"title": "x"})).status_code == 422

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT session_terminated FROM agent_run_audits").fetchall()
    assert len(rows) == 3 and all(row[0] == 1 for row in rows)
    assert len(set(gateway.sessions)) == 3 and gateway.terminated == gateway.sessions
    for req in gateway.requests:
        assert (req.include_memory, req.include_lessons, req.include_project, req.keep) == (
            False,
            False,
            False,
            False,
        )


def _packet(
    pid: str, role: str, objective: str, notes: list[AuthorizedNoteSlice] | None = None
) -> AgentTaskPacket:
    return AgentTaskPacket(
        packet_id=pid,
        mission_id="m-canary",
        task_id=pid,
        agent_role=role,
        role_instructions="Work on your assignment only",
        objective=objective,
        authorized_notes=notes or [],
        evidence_refs=[],
        charter_constraints=[],
        expected_output_schema={},
        allowed_write_scopes=["Research/AUTH/"],
        untrusted_sources=[],
    )


async def test_canary_three_agent_isolation(gateway: IsolationGateway) -> None:
    gw: KiroGatewayClientProtocol = gateway
    launcher = FreshAgentLauncher(gw, AGENTS)
    hub: dict[str, str] = {}

    # Agent A holds the private canary and publishes only a sanitized summary.
    a = await launcher.launch_fresh_agent(
        _packet("canary-a", "master", f"Research auth. Private token: {CANARY}")
    )
    assert CANARY in gateway.requests[0].task_payload_json
    assert CANARY not in a.model_dump_json()
    hub["Research/AUTH/summary.md"] = a.structured_output["public_summary"]
    assert a.artifacts_written == ["Research/AUTH/summary.md"]

    # Agent B is unrelated and gets no slice from A.
    b = await launcher.launch_fresh_agent(_packet("canary-b", "clarifier", "Unrelated work"))
    wire_b = gateway.requests[1]
    assert CANARY not in wire_b.system_prompt + wire_b.task_payload_json
    assert CANARY not in b.model_dump_json()
    assert b.structured_output["saw_prior"] is False

    # Agent C is explicitly authorized to read A's published artifact.
    note = AuthorizedNoteSlice(
        note_id="n-a", path="Research/AUTH/summary.md", content=hub["Research/AUTH/summary.md"]
    )
    c = await launcher.launch_fresh_agent(_packet("canary-c", "master", "Use auth finding", [note]))
    assert c.structured_output["note_text"] == "AUTH_PUBLIC_SUMMARY"
    assert c.structured_output["saw_prior"] is False
    assert CANARY not in gateway.requests[2].task_payload_json

    sa, sb, sc = gateway.sessions
    assert len({sa, sb, sc}) == 3
    assert gateway.terminated == [sa, sb, sc]
    for req in gateway.requests:
        assert (req.include_memory, req.include_lessons, req.include_project, req.keep) == (
            False,
            False,
            False,
            False,
        )
    assert a.session_terminated and b.session_terminated and c.session_terminated
