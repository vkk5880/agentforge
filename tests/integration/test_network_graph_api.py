from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from backend.agent_runtime import KiroSpawnRequest
from backend.contracts.graph import MissionGraph
from backend.db import get_session_factory
from backend.db.models import MissionTaskRow
from tests.fixtures.m4_seed import make_dag, raw_task
from tests.fixtures.network_app import (
    GUARDIAN,
    HUMAN,
    MASTER,
    WORKER,
    NetworkHarness,
    default_responder,
    network_app,
)

SUB = {
    "X-Agent-Id": "sub-1",
    "X-Agent-Run-Id": "RUN-S",
    "X-Agent-Role": "SUBMASTER",
    "X-Assigned-Branch": "Research/Auth",
}
OTHER = {
    **SUB,
    "X-Agent-Id": "sub-2",
    "X-Agent-Run-Id": "RUN-O",
    "X-Assigned-Branch": "Research/Pay",
}
IMPL = {**WORKER, "X-Task-Id": "task-9"}


def permission_body(request_id: str, path: str = "Research/Inventory/Database") -> dict[str, Any]:
    return {
        "request_id": request_id,
        "requesting_agent_id": "impl-1",
        "requesting_run_id": "RUN-W",
        "requesting_role": "IMPLEMENTATION_WORKER",
        "task_id": "task-9",
        "zone": "RESEARCH_LIBRARY",
        "requested_path": path,
        "action": "READ",
        "reason": "need the schema",
    }


async def graph_of(client: httpx.AsyncClient, mission: str) -> MissionGraph:
    r = await client.get(f"/api/v1/missions/{mission}/graph")
    assert r.status_code == 200, r.text
    return MissionGraph.model_validate(r.json())


def edges_of(graph: MissionGraph, kind: str) -> list[Any]:
    return [e for e in graph.edges if e.kind == kind]


async def build_mission(h: NetworkHarness) -> str:
    created = await h.client.post(
        "/api/v1/missions", json={"title": "Shop", "raw_request": "build a shop"}
    )
    assert created.status_code == 201, created.text
    return str(created.json()["mission_id"])


async def test_graph_is_assembled_from_real_rows(tmp_path: Path) -> None:
    deny = {"on": False}

    def responder(request: KiroSpawnRequest) -> dict[str, Any]:
        out = default_responder(request)
        if request.role == "permission-agent" and deny["on"]:
            out["structured_output"].update(outcome="DENY", approved_read_prefixes=[])
        return out

    async with network_app(tmp_path, responder) as h:
        mission = await build_mission(h)
        base = f"/api/v1/hub/{mission}/artifacts"
        with h.app.state.broadcaster.subscribe(mission) as queue:
            wrote = await h.client.post(
                base,
                params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Auth/a.md"},
                json={"content": "notes"},
                headers=SUB,
            )
            assert wrote.status_code == 201
            for _ in range(2):
                await h.client.get(
                    base,
                    params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Auth/a.md"},
                    headers=SUB,
                )
            refused = await h.client.get(
                base,
                params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Auth/a.md"},
                headers=OTHER,
            )
            assert refused.status_code == 403
            approved = await h.client.post(
                f"/api/v1/permissions/{mission}/requests",
                json=permission_body("req-1"),
                headers=IMPL,
            )
            assert approved.json()["outcome"] == "APPROVE"
            deny["on"] = True
            denied = await h.client.post(
                f"/api/v1/permissions/{mission}/requests",
                json=permission_body("req-2", "Research/Other/Notes"),
                headers=IMPL,
            )
            assert denied.json()["outcome"] == "DENY"
            issue = await h.client.post(
                f"/api/v1/issues/{mission}",
                json={
                    "issue_type": "MISSION_DRIFT",
                    "severity": "MANDATORY",
                    "title": "Scope drift",
                    "description": "The work no longer matches the charter.",
                },
                headers=GUARDIAN,
            )
            assert issue.status_code == 201, issue.text
            run_id = (await graph_of(h.client, mission)).nodes[3].id.removeprefix("run:")
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())

        graph = await graph_of(h.client, mission)
        kinds = {n.kind for n in graph.nodes}
        assert kinds == {"mission", "knowledge_hub", "issue_hub", "run"}
        runs = {n.id: n for n in graph.nodes if n.kind == "run"}
        roles = {n.role for n in runs.values()}
        assert {"clarifier", "master", "permission-agent", "SUBMASTER", "MISSION_GUARDIAN"} <= roles
        assert runs["run:RUN-W"].status == "running"
        recorded = runs[f"run:{run_id}"].cost_usd  # recorded by the production launcher path
        assert recorded is not None and recorded > Decimal(0)

        spawned = edges_of(graph, "spawned_by")
        permission_runs = [n.id for n in runs.values() if n.role == "permission-agent"]
        assert len(permission_runs) == 2
        assert {(e.source, e.target) for e in spawned if e.source in permission_runs} == {
            (pid, "run:RUN-W") for pid in permission_runs
        }
        assert any(e.target == f"mission:{mission}" for e in spawned)
        # the requester is recorded on the decision; every other parent is a guess from order
        assert all(not e.inferred for e in spawned if e.source in permission_runs)
        by_role = {n.id: n.role for n in runs.values()}
        assert all(not e.inferred for e in spawned if by_role.get(e.source) == "master")
        guessed = [
            e
            for e in spawned
            if e.source not in permission_runs and by_role.get(e.source) != "master"
        ]
        assert guessed and all(e.inferred for e in guessed)

        writes = edges_of(graph, "hub_write")
        assert [(e.source, e.zone, e.path, e.allowed) for e in writes] == [
            ("run:RUN-S", "RESEARCH_LIBRARY", "Research/Auth/a.md", True)
        ]
        reads = {(e.source, e.allowed): e for e in edges_of(graph, "hub_read")}
        assert reads[("run:RUN-S", True)].count == 2
        assert reads[("run:RUN-O", False)].count == 1

        permissions = {e.request_id: e for e in edges_of(graph, "permission_request")}
        assert (
            permissions["req-1"].decision == "APPROVE" and not permissions["req-1"].pending_review
        )
        assert permissions["req-2"].decision == "DENY" and permissions["req-2"].pending_review
        assert permissions["req-2"].path == "Research/Other/Notes"
        assert permissions["req-2"].source == "run:RUN-W" and permissions["req-2"].target == (
            "knowledge_hub"
        )

        (guardian,) = edges_of(graph, "guardian_issue")
        assert guardian.source == "run:RUN-G" and guardian.target == "issue_hub"
        assert guardian.severity == "MANDATORY" and guardian.issue_status == "OPEN"
        assert guardian.id and guardian.issue_id == issue.json()["issue_id"]

        kinds_seen = {e.event_type for e in events}
        assert {"graph.edge_added", "graph.node_updated"} <= kinds_seen
        edge_payloads = [e.payload for e in events if e.event_type == "graph.edge_added"]
        assert {p["kind"] for p in edge_payloads} == {
            "hub_read",
            "hub_write",
            "permission_request",
            "guardian_issue",
        }
        known_edge_ids = {e.id for e in graph.edges}
        assert all(p["id"] in known_edge_ids for p in edge_payloads)
        assert graph.version > 0


async def test_graph_version_grows_and_unknown_mission_is_404(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        assert (await h.client.get("/api/v1/missions/ghost/graph")).status_code == 404
        mission = await build_mission(h)
        before = (await graph_of(h.client, mission)).version
        await h.client.post(
            f"/api/v1/hub/{mission}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Auth/a.md"},
            json={"content": "x"},
            headers=SUB,
        )
        assert (await graph_of(h.client, mission)).version == before + 1


async def test_human_resolves_a_denied_permission_once(tmp_path: Path) -> None:
    def responder(request: KiroSpawnRequest) -> dict[str, Any]:
        out = default_responder(request)
        if request.role == "permission-agent":
            out["structured_output"].update(outcome="DENY", approved_read_prefixes=[])
        return out

    async with network_app(tmp_path, responder) as h:
        mission = await build_mission(h)
        decision = (
            await h.client.post(
                f"/api/v1/permissions/{mission}/requests",
                json=permission_body("req-1"),
                headers=IMPL,
            )
        ).json()
        url = f"/api/v1/permissions/{mission}/decisions/{decision['decision_id']}/resolve"
        body = {"outcome": "APPROVE", "rationale": "owner approves this read"}
        for headers in ({}, GUARDIAN, IMPL):
            assert (await h.client.post(url, json=body, headers=headers)).status_code == 403
        assert (await h.client.post(url + "x", json=body, headers=HUMAN)).status_code == 404
        with h.app.state.broadcaster.subscribe(mission) as queue:
            ok = await h.client.post(url, json=body, headers=HUMAN)
            assert ok.status_code == 200, ok.text
            assert ok.json()["issued_grant_id"] and ok.json()["resolved_by"] == "alice"
            event = queue.get_nowait()
        assert event.event_type == "graph.edge_added" and event.payload["pending_review"] is False
        assert event.payload["resolved_decision"] == "APPROVE"
        again = await h.client.post(url, json=body, headers=MASTER)
        assert again.status_code == 409 and again.json()["code"] == "PERMISSION_ALREADY_RESOLVED"
        graph = await graph_of(h.client, mission)
        (edge,) = edges_of(graph, "permission_request")
        assert edge.decision == "DENY" and edge.resolved_decision == "APPROVE"
        audit = (await h.client.get("/api/v1/settings/audit")).json()
        assert audit[0]["action"] == "permission.resolve"


async def test_policy_ceiling_still_blocks_human_approval(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        blocked = (
            await h.client.post(
                f"/api/v1/permissions/{mission}/requests",
                json=permission_body("req-s", "Research/secrets/key.txt"),
                headers=IMPL,
            )
        ).json()
        assert blocked["outcome"] == "DENY" and blocked["requires_human_approval"] is True
        url = f"/api/v1/permissions/{mission}/decisions/{blocked['decision_id']}/resolve"
        approve = await h.client.post(
            url, json={"outcome": "APPROVE", "rationale": "please"}, headers=HUMAN
        )
        assert approve.status_code == 403 and approve.json()["code"] == "SENSITIVE_POLICY_VIOLATION"
        alt = await h.client.post(
            url, json={"outcome": "ALTERNATIVE", "rationale": "use a note"}, headers=HUMAN
        )
        assert alt.status_code == 422
        deny = await h.client.post(
            url, json={"outcome": "DENY", "rationale": "confirmed"}, headers=HUMAN
        )
        assert deny.status_code == 200


async def test_approved_decisions_need_no_resolution(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        decision = (
            await h.client.post(
                f"/api/v1/permissions/{mission}/requests",
                json=permission_body("req-1"),
                headers=IMPL,
            )
        ).json()
        r = await h.client.post(
            f"/api/v1/permissions/{mission}/decisions/{decision['decision_id']}/resolve",
            json={"outcome": "DENY", "rationale": "x"},
            headers=HUMAN,
        )
        assert r.status_code == 409 and r.json()["code"] == "PERMISSION_NOT_PENDING"


async def test_task_graph_has_real_edges_and_waves(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        assert (await h.client.get(f"/api/v1/missions/{mission}/tasks/graph")).status_code == 404
        dag = make_dag(
            [
                raw_task("a"),
                raw_task("b", depends_on=["a"]),
                raw_task("c", depends_on=["a"]),
                raw_task("d", depends_on=["b", "c"]),
            ],
            mission_id=mission,
        )
        async with get_session_factory()() as s:
            for t in dag.tasks:
                s.add(
                    MissionTaskRow(
                        mission_id=mission,
                        dag_id=dag.dag_id,
                        task_id=t.task_id,
                        group_id=t.group_id,
                        module=t.module,
                        arch_version=t.arch_version,
                        status="COMPLETED" if t.task_id == "a" else "PENDING",
                        node_json=t.model_dump(mode="json"),
                    )
                )
            await s.commit()
        body = (await h.client.get(f"/api/v1/missions/{mission}/tasks/graph")).json()
        waves = {n["task_id"]: n["wave"] for n in body["nodes"]}
        assert waves == {"a": 0, "b": 1, "c": 1, "d": 2}
        assert {(e["source"], e["target"]) for e in body["edges"]} == {
            ("a", "b"),
            ("a", "c"),
            ("b", "d"),
            ("c", "d"),
        }
        assert next(n for n in body["nodes"] if n["task_id"] == "a")["status"] == "COMPLETED"
        assert body["waves"] == [["a"], ["b", "c"], ["d"]]


async def test_stage_gate_action_for_human_and_master_only(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        url = f"/api/v1/missions/{mission}/graph/gates/ARCHITECTURE/enforce"
        assert (await h.client.post(url, headers=GUARDIAN)).status_code == 403
        assert (await h.client.post(url)).status_code == 403
        ok = await h.client.post(url, headers=HUMAN)
        assert ok.status_code == 200 and ok.json()["passed"] is True
        issue = await h.client.post(
            f"/api/v1/issues/{mission}",
            json={
                "issue_type": "MISSION_DRIFT",
                "severity": "MANDATORY",
                "title": "Blocker",
                "description": "Something is unresolved.",
                "stage_gate": "ARCHITECTURE",
            },
            headers=GUARDIAN,
        )
        assert issue.status_code == 201
        blocked = await h.client.post(url, headers=MASTER)
        assert blocked.status_code == 409 and blocked.json()["code"] == "STAGE_GATE_BLOCKED"


async def test_dashboard_hub_reads_are_not_drawn_as_agents(tmp_path: Path) -> None:
    dashboard = {
        "X-Agent-Id": "mission-control-ui",
        "X-Agent-Run-Id": "mission-control-session",
        "X-Agent-Role": "MASTER",
    }
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        base = f"/api/v1/hub/{mission}/artifacts"
        params = {"zone": "RESEARCH_LIBRARY", "branch_path": "Research/Auth/a.md"}
        await h.client.post(base, params=params, json={"content": "notes"}, headers=SUB)
        before = await graph_of(h.client, mission)
        read = await h.client.get(base, params=params, headers=dashboard)
        assert read.status_code == 200, read.text
        after = await graph_of(h.client, mission)
        assert [n.id for n in after.nodes] == [n.id for n in before.nodes]
        assert "run:mission-control-session" not in {n.id for n in after.nodes}
        assert len(edges_of(after, "hub_read")) == len(edges_of(before, "hub_read"))
