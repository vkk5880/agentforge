import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agent_runtime import KiroSpawnRequest
from backend.api.missions import get_gateway_client
from backend.config import Settings
from backend.main import create_app
from tests.fixtures.fake_gateway import RecordingGateway

AGENTS = Path(__file__).resolve().parents[2] / "agents"
MID = "mission-1"
TARGET = "Research/Inventory/Database"


def responder(request: KiroSpawnRequest) -> dict[str, Any]:
    if request.role == "permission-agent":
        return {
            "summary": "reviewed",
            "structured_output": {
                "outcome": "APPROVE",
                "rationale": "needed for the task",
                "alternative_summary_path": None,
                "approved_read_prefixes": [TARGET],
                "approved_write_prefixes": [],
            },
        }
    return {
        "summary": "verified",
        "structured_output": {"passed": True, "summary": "ok", "defect_notes": []},
    }


def who(agent: str, role: str, run: str = "RUN-1", **extra: str) -> dict[str, str]:
    headers = {"X-Agent-Id": agent, "X-Agent-Run-Id": run, "X-Agent-Role": role}
    if "branch" in extra:
        headers["X-Assigned-Branch"] = extra["branch"]
    if "task" in extra:
        headers["X-Task-Id"] = extra["task"]
    return headers


MASTER = who("master", "MASTER", "RUN-M")
AUTH_SUB = who("sub-auth", "SUBMASTER", "RUN-A", branch="Research/Auth")
PAY_SUB = who("sub-pay", "SUBMASTER", "RUN-P", branch="Research/Payments")
GUARDIAN = who("guardian", "MISSION_GUARDIAN", "RUN-G")


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    db_path = tmp_path / "api.db"
    settings = Settings(database_url=f"sqlite+aiosqlite:///{db_path}", agents_dir=AGENTS)
    app = create_app(settings)
    gateway = RecordingGateway(responder)
    app.dependency_overrides[get_gateway_client] = lambda: gateway
    async with app.router.lifespan_context(app):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO missions (mission_id, title, raw_request, constraints_json, stage,"
                " clarification_round, created_at, updated_at)"
                " VALUES (?, 't', 'r', '[]', 'BROAD_RESEARCH', 0, '2026-01-01', '2026-01-01')",
                (MID,),
            )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


def art(zone: str, path: str) -> dict[str, str]:
    return {"zone": zone, "branch_path": path}


async def test_artifact_acl_over_http(client: httpx.AsyncClient) -> None:
    base = f"/api/v1/hub/{MID}/artifacts"
    r = await client.post(
        base, params=art("MISSION_CHARTER", "charter"), json={"content": "{}"}, headers=MASTER
    )
    assert r.status_code == 201 and r.json()["version"] == 1
    r = await client.post(
        base,
        params=art("RESEARCH_LIBRARY", "Research/Auth/tokens.md"),
        json={"content": "private"},
        headers=AUTH_SUB,
    )
    assert r.status_code == 201
    got = await client.get(
        base, params=art("RESEARCH_LIBRARY", "Research/Auth/tokens.md"), headers=AUTH_SUB
    )
    assert got.status_code == 200 and got.json()["content"] == "private"
    sibling = await client.get(
        base, params=art("RESEARCH_LIBRARY", "Research/Auth/tokens.md"), headers=PAY_SUB
    )
    assert sibling.status_code == 403 and sibling.json()["code"] == "PERMISSION_DENIED"
    listing = await client.get(base, params={"zone": "RESEARCH_LIBRARY"}, headers=AUTH_SUB)
    assert listing.status_code == 200 and len(listing.json()) == 1
    wide = await client.get(
        base, params={"zone": "RESEARCH_LIBRARY", "branch_prefix": "Research"}, headers=AUTH_SUB
    )
    assert wide.status_code == 403
    guardian_write = await client.post(
        base,
        params=art("RESEARCH_LIBRARY", "Research/x.md"),
        json={"content": "x"},
        headers=GUARDIAN,
    )
    assert guardian_write.status_code == 403
    assert (
        await client.post(
            base, params=art("MISSION_CHARTER", "charter"), json={"content": "x"}, headers=AUTH_SUB
        )
    ).status_code == 403
    missing = await client.get(
        base, params=art("RESEARCH_LIBRARY", "Research/Auth/none.md"), headers=AUTH_SUB
    )
    assert missing.status_code == 404
    traversal = await client.get(
        base, params=art("RESEARCH_LIBRARY", "Research/Auth/../Payments/x"), headers=AUTH_SUB
    )
    assert traversal.status_code == 403
    no_scope = await client.get(base, params={"zone": "RESEARCH_LIBRARY"}, headers=MASTER)
    assert no_scope.status_code == 422
    bad_zone = await client.get(base, params={"zone": "NOPE"}, headers=MASTER)
    assert bad_zone.status_code == 422


async def test_identity_headers_required(client: httpx.AsyncClient) -> None:
    url = f"/api/v1/hub/{MID}/watchlist"
    assert (await client.get(url)).status_code == 422
    assert (await client.get(url, headers=who("a", "WIZARD"))).status_code == 422
    assert (await client.get("/api/v1/hub/ghost/watchlist", headers=MASTER)).status_code == 404


async def test_summaries_and_watchlist(client: httpx.AsyncClient) -> None:
    s = f"/api/v1/hub/{MID}/summaries"
    body = {"summary": "auth digest", "evidence_refs": ["Research/Auth/a.md"]}
    r = await client.post(s, params={"branch_path": "Research/Auth"}, json=body, headers=AUTH_SUB)
    assert r.status_code == 201
    r = await client.post(
        s, params={"branch_path": "Research/Payments"}, json=body, headers=AUTH_SUB
    )
    assert r.status_code == 403
    r = await client.post(
        s,
        params={"branch_path": "Research/Auth"},
        json={**body, "evidence_refs": []},
        headers=AUTH_SUB,
    )
    assert r.status_code == 422
    r = await client.get(s, params={"branch_prefix": "Research"}, headers=GUARDIAN)
    assert r.status_code == 200 and len(r.json()) == 1

    w = f"/api/v1/hub/{MID}/watchlist"
    entry = {"domain_tag": "auth", "warning_text": "rotate keys"}
    assert (await client.post(w, json=entry, headers=AUTH_SUB)).status_code == 201
    assert (await client.post(w, json=entry, headers=GUARDIAN)).status_code == 403
    listed = await client.get(w, params={"domain_tag": "auth"}, headers=GUARDIAN)
    assert listed.status_code == 200 and len(listed.json()) == 1


async def test_request_claim_conflict(client: httpx.AsyncClient) -> None:
    base = f"/api/v1/hub/{MID}/requests"
    created = await client.post(
        base,
        json={"finding": "refund edge", "suggested_destination": "Payments/Refunds"},
        headers=AUTH_SUB,
    )
    assert created.status_code == 201
    rid = created.json()["request_id"]
    first = await client.post(
        f"{base}/{rid}/claim", json={"target_task_id": "T-1"}, headers=PAY_SUB
    )
    assert first.status_code == 200 and first.json()["status"] == "CLAIMED"
    second = await client.post(
        f"{base}/{rid}/claim", json={"target_task_id": "T-2"}, headers=who("w2", "RESEARCH_WORKER")
    )
    assert second.status_code == 409 and second.json()["code"] == "REQUEST_ALREADY_CLAIMED"
    assert (await client.get(base, headers=PAY_SUB)).json() == []
    ghost = await client.post(f"{base}/nope/claim", json={"target_task_id": "T"}, headers=PAY_SUB)
    assert ghost.status_code == 404
    assert (
        await client.post(f"{base}/{rid}/claim", json={"target_task_id": "T"}, headers=GUARDIAN)
    ).status_code == 403


async def test_permission_request_grant_and_expiry(client: httpx.AsyncClient) -> None:
    worker = who(
        "pay-worker", "RESEARCH_WORKER", "RUN-W", branch="Research/Payments/p3", task="TASK-PAY"
    )
    await client.post(
        f"/api/v1/hub/{MID}/artifacts",
        params=art("RESEARCH_LIBRARY", f"{TARGET}/schema.md"),
        json={"content": "schema"},
        headers=who("inv", "SUBMASTER", branch=TARGET),
    )
    read = {"zone": "RESEARCH_LIBRARY", "branch_path": f"{TARGET}/schema.md"}
    url = f"/api/v1/hub/{MID}/artifacts"
    assert (await client.get(url, params=read, headers=worker)).status_code == 403

    request = {
        "request_id": "PR-001",
        "requesting_agent_id": "pay-worker",
        "requesting_run_id": "RUN-W",
        "requesting_role": "RESEARCH_WORKER",
        "task_id": "TASK-PAY",
        "zone": "RESEARCH_LIBRARY",
        "requested_path": TARGET,
        "action": "READ",
        "reason": "need schema",
    }
    perm = f"/api/v1/permissions/{MID}"
    forged = await client.post(f"{perm}/requests", json=request, headers=AUTH_SUB)
    assert forged.status_code == 403
    created = await client.post(f"{perm}/requests", json=request, headers=worker)
    assert created.status_code == 201 and created.json()["outcome"] == "APPROVE"
    assert (await client.get(url, params=read, headers=worker)).status_code == 200

    assert (await client.get(f"{perm}/decisions", headers=worker)).status_code == 403
    decisions = await client.get(f"{perm}/decisions", headers=MASTER)
    assert decisions.status_code == 200 and len(decisions.json()) == 1

    body = {"task_id": "TASK-PAY", "agent_run_id": "RUN-W"}
    assert (
        await client.post(f"{perm}/grants/expire", json=body, headers=worker)
    ).status_code == 403
    expired = await client.post(f"{perm}/grants/expire", json=body, headers=MASTER)
    assert expired.status_code == 200 and expired.json() == {"expired_count": 1}
    assert (await client.get(url, params=read, headers=worker)).status_code == 403

    sensitive = {
        **request,
        "request_id": "PR-002",
        "zone": "MISSION_CHARTER",
        "requested_path": "charter",
        "action": "WRITE",
    }
    blocked = await client.post(f"{perm}/requests", json=sensitive, headers=worker)
    assert blocked.status_code == 201
    assert blocked.json()["outcome"] == "DENY" and blocked.json()["requires_human_approval"]
    invalid = await client.post(f"{perm}/requests", json={**request, "extra": 1}, headers=worker)
    assert invalid.status_code == 422


async def test_issue_lifecycle_and_stage_gate(client: httpx.AsyncClient) -> None:
    base = f"/api/v1/issues/{MID}"
    gate = f"{base}/gates/RESEARCH_APPROVAL"
    opener = who("challenger", "CHALLENGER", "RUN-C")
    created = await client.post(
        base,
        json={
            "issue_type": "RESEARCH_GAP",
            "severity": "MANDATORY",
            "title": "Gap",
            "description": "Missing refunds research",
            "evidence_refs": ["Research/Payments/a.md"],
        },
        headers=opener,
    )
    assert created.status_code == 201
    iid = created.json()["issue_id"]
    assert (await client.post(gate, headers=PAY_SUB)).status_code == 403
    blocked = await client.post(gate, headers=MASTER)
    assert blocked.status_code == 409
    assert blocked.json()["blocking_issue_ids"] == [iid]
    assert blocked.json()["code"] == "STAGE_GATE_BLOCKED"

    no_master = await client.post(
        f"{base}/{iid}/triage", json={"severity": "MANDATORY"}, headers=PAY_SUB
    )
    assert no_master.status_code == 403
    triaged = await client.post(
        f"{base}/{iid}/triage", json={"severity": "MANDATORY"}, headers=MASTER
    )
    assert triaged.status_code == 200
    assert triaged.json()["target_specialist_role"] == "researcher"
    assert triaged.json()["new_status"] == "ASSIGNED"

    fixer = who("researcher-1", "RESEARCH_WORKER", "RUN-F")
    for to in ("IN_PROGRESS", "FIXED"):
        r = await client.post(
            f"{base}/{iid}/transition",
            json={"to_status": to, "fix_artifact_refs": ["Research/Payments/fix.md"]},
            headers=fixer,
        )
        assert r.status_code == 200
    illegal = await client.post(
        f"{base}/{iid}/transition",
        json={"to_status": "RESOLVED"},
        headers=who("v", "VERIFIER", "RUN-V"),
    )
    assert illegal.status_code == 409 and illegal.json()["code"] == "ILLEGAL_ISSUE_TRANSITION"
    own = await client.post(
        f"{base}/{iid}/transition", json={"to_status": "RESOLVED"}, headers=fixer
    )
    assert own.status_code == 409 and own.json()["code"] == "SELF_RESOLUTION_FORBIDDEN"
    opener_resolve = await client.post(
        f"{base}/{iid}/transition", json={"to_status": "RESOLVED"}, headers=opener
    )
    assert opener_resolve.status_code == 409

    still = await client.post(gate, headers=MASTER)
    assert still.status_code == 409 and still.json()["unverified_fixed_ids"] == [iid]

    assert (await client.post(f"{base}/{iid}/verify", headers=fixer)).status_code == 403
    verified = await client.post(f"{base}/{iid}/verify", headers=MASTER)
    assert verified.status_code == 200
    assert verified.json()["passed"] and verified.json()["new_status"] == "RESOLVED"

    passed = await client.post(gate, headers=MASTER)
    assert passed.status_code == 200 and passed.json()["passed"] is True
    resolved = await client.get(base, params={"status": "RESOLVED"}, headers=GUARDIAN)
    assert [i["issue_id"] for i in resolved.json()] == [iid]
    assert (await client.get(base, params={"severity": "OPTIONAL"}, headers=GUARDIAN)).json() == []
    missing = await client.post(f"{base}/ghost/verify", headers=MASTER)
    assert missing.status_code == 404
    bad = await client.post(base, json={"issue_type": "NOPE"}, headers=opener)
    assert bad.status_code == 422


async def test_logs_reject_raw_transcripts(client: httpx.AsyncClient) -> None:
    url = f"/api/v1/hub/{MID}/logs"
    log = {
        "mission_id": MID,
        "agent_id": "sub-auth",
        "task_id": "T-1",
        "role": "SUBMASTER",
        "status": "COMPLETED",
        "completed_summary": "done",
        "output_paths": ["Research/Auth/a.md"],
        "outstanding_items": [],
        "next_step": "verify",
    }
    ok = await client.post(url, json=log, headers=AUTH_SUB)
    assert ok.status_code == 201 and ok.json()["created_at"]
    for key in ("messages", "transcript", "chain_of_thought"):
        r = await client.post(url, json={**log, key: "raw"}, headers=AUTH_SUB)
        assert r.status_code == 422
    spoofed = await client.post(url, json={**log, "agent_id": "someone-else"}, headers=AUTH_SUB)
    assert spoofed.status_code == 403
    listed = await client.get(url, headers=GUARDIAN)
    assert listed.status_code == 200 and len(listed.json()) == 1
