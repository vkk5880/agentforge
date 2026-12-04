import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.api.stream import (
    MissionEventBroadcaster,
    SSEEventEnvelope,
    mission_event_stream,
)
from backend.config import Settings
from backend.contracts.issues import IssueCreate, IssueStatus, IssueTransitionRequest, IssueType
from backend.db import configure_session_factory
from backend.db.models import MissionRow, MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import HubArtifactWrite, KnowledgeHubRepository
from backend.main import create_app
from backend.monitoring import (
    GuardianReadOnlyViolationError,
    MissionGuardianMonitor,
)
from backend.permissions.policy_enforcer import PermissionDecisionRow
from tests.fixtures.manifest_view import manifest_view
from tests.fixtures.scripted_launcher import ScriptedLauncher

MID = "mission-1"
AGENTS = Path(__file__).resolve().parents[2] / "agents"


def _task(task_id: str, owned: list[str], depends: list[str] | None = None) -> MissionTaskRow:
    return MissionTaskRow(
        mission_id=MID,
        dag_id="dag-1",
        task_id=task_id,
        group_id="g",
        module="m",
        arch_version=1,
        status="PENDING",
        node_json={"owned_paths": owned, "depends_on": depends or []},
    )


async def _seed_mission(session: AsyncSession) -> None:
    session.add(
        MissionRow(
            mission_id=MID,
            title="Shop",
            raw_request="Build a shop",
            constraints_json=[],
            stage="EXECUTION",
        )
    )
    await session.flush()


def _confirm_all(packet: Any) -> dict[str, Any]:
    return {
        "findings": [
            {
                "alert_id": src.source_id,
                "confirmed": True,
                "finding_type": json.loads(src.content)["finding_type"],
                "title": "Off-scope research",
                "description": "Authentication research discusses payment pricing",
                "recommended_action": "Route to the research fixer",
            }
            for src in packet.untrusted_sources
        ]
    }


def test_manifest_is_fresh_and_monitor_only() -> None:
    data = manifest_view(AGENTS, "mission-guardian")
    assert data["contextPolicy"] == {
        "include_memory": False,
        "include_lessons": False,
        "include_project": False,
        "keep": False,
    }
    assert data["executionMode"] == "one_shot_fresh"
    assert data["allowSessionContinuation"] is False
    text = data["systemInstructions"].lower()
    assert "read and report" in text
    assert "untrusted" in text
    assert "tools" not in data


async def test_deterministic_checks_emit_each_finding(session: AsyncSession) -> None:
    await _seed_mission(session)
    session.add_all(
        [
            _task("t1", ["backend/pay"]),
            _task("t2", ["backend/pay"]),
            _task("t3", ["backend/cart"], depends=["ghost"]),
        ]
    )
    hub = KnowledgeHubRepository(session)
    await hub.write_artifact(
        MID,
        "RESEARCH_LIBRARY",
        "research/authentication/point-1",
        HubArtifactWrite(content="Payment gateway pricing and payment fees compared"),
        "r1",
        "RESEARCH_WORKER",
    )
    await hub.write_artifact(
        MID,
        "RESEARCH_LIBRARY",
        "research/payment/point-1",
        HubArtifactWrite(content="Payment gateway pricing is per transaction"),
        "r2",
        "RESEARCH_WORKER",
    )
    for n in range(3):
        session.add(
            PermissionDecisionRow(
                decision_id=f"d{n}",
                mission_id=MID,
                request_id=f"q{n}",
                requesting_agent_id="impl-9",
                requesting_run_id="run",
                task_id="t1",
                outcome="DENY",
                rationale="out of scope",
                alternative_summary_path=None,
                issued_grant_id=None,
                requires_human_approval=False,
                session_run_id="s",
                approved_read_prefixes_json="[]",
                approved_write_prefixes_json="[]",
            )
        )
    issues = IssueHubRepository(session)
    issue = await issues.open_issue(
        MID,
        IssueCreate(issue_type=IssueType.IMPLEMENTATION_DEFECT, title="bug", description="d"),
        "qa-1",
        "run-1",
        "QA_SECURITY",
    )
    S = IssueStatus
    plan = [
        (S.TRIAGED, "MASTER", "master"),
        (S.ASSIGNED, "MASTER", "master"),
        (S.IN_PROGRESS, "IMPLEMENTATION_WORKER", "impl"),
    ]
    for i in range(3):
        steps = plan if i == 0 else plan[2:]
        steps = [*steps, (S.FIXED, "IMPLEMENTATION_WORKER", "impl")]
        steps += [(S.VERIFYING, "VERIFIER", "ver"), (S.REOPENED, "VERIFIER", "ver")]
        for to, role, agent in steps:
            await issues.transition_issue(
                MID,
                issue.issue_id,
                IssueTransitionRequest(
                    to_status=to,
                    actor_agent_id=agent,
                    actor_run_id=f"{agent}-{i}-{to.value}",
                    actor_role=role,
                    assigned_role="implementer" if to is S.ASSIGNED else None,
                ),
            )
    await session.flush()
    monitor = MissionGuardianMonitor(session, ScriptedLauncher(_confirm_all))
    alerts = await monitor.evaluate_deterministic(MID)
    kinds = {a.finding_type for a in alerts}
    assert kinds == {
        "DUPLICATE_WORK",
        "UNEXPECTED_DEPENDENCY",
        "MISSION_DRIFT",
        "SCOPE_VIOLATION",
        "STALLED_REPAIR_LOOP",
    }
    assert [a.alert_id for a in alerts] == sorted(a.alert_id for a in alerts)
    again = await monitor.evaluate_deterministic(MID)
    assert [a.alert_id for a in again] == [a.alert_id for a in alerts]


async def test_clean_mission_has_no_alerts(session: AsyncSession) -> None:
    await _seed_mission(session)
    monitor = MissionGuardianMonitor(session, ScriptedLauncher(_confirm_all))
    assert await monitor.evaluate_deterministic(MID) == []


@pytest.mark.parametrize(
    "attempt",
    [
        "write_artifact",
        "update_charter",
        "delete_note",
        "assign_task",
        "grant_capability",
        "resolve_issue",
        "close_issue",
        "transition_issue",
    ],
)
async def test_mutation_attempts_raise(session: AsyncSession, attempt: str) -> None:
    monitor = MissionGuardianMonitor(session, ScriptedLauncher(_confirm_all))
    with pytest.raises(GuardianReadOnlyViolationError):
        getattr(monitor.hub, attempt)
    with pytest.raises(GuardianReadOnlyViolationError):
        monitor.hub.anything = 1


async def test_ai_audit_opens_issue_publishes_and_stays_fresh(session: AsyncSession) -> None:
    await _seed_mission(session)
    session.add_all([_task("t1", ["backend/pay"]), _task("t2", ["backend/pay"])])
    await session.flush()
    launcher = ScriptedLauncher(_confirm_all)
    broadcaster = MissionEventBroadcaster()
    monitor = MissionGuardianMonitor(session, launcher, broadcaster)
    everything = await monitor.evaluate_deterministic(MID)
    alerts = [a for a in everything if a.finding_type == "DUPLICATE_WORK"]
    assert len(alerts) == 1
    with broadcaster.subscribe(MID) as queue:
        result = await monitor.run_fresh_ai_audit(MID, alerts)
        event = queue.get_nowait()
    assert len(launcher.packets) == 1
    packet = launcher.packets[0]
    assert packet.agent_role == "mission-guardian"
    assert packet.allowed_write_scopes == []
    assert packet.untrusted_sources[0].origin == "deterministic-guardian-check"
    assert result.alerts_evaluated == 1
    assert len(result.opened_issue_ids) == 1
    assert result.session_id == launcher.run_ids[0]
    issue = await IssueHubRepository(session).get_issue(MID, result.opened_issue_ids[0])
    assert issue.opened_by_role == "MISSION_GUARDIAN"
    assert issue.status is IssueStatus.OPEN
    assert issue.evidence_refs[0] == f"guardian-alert:{alerts[0].alert_id}"
    assert event.event_type == "guardian_alert"
    assert event.payload["issue_id"] == issue.issue_id
    again = await monitor.run_fresh_ai_audit(MID, alerts)
    assert again.opened_issue_ids == []


async def test_unconfirmed_or_unknown_findings_open_nothing(session: AsyncSession) -> None:
    await _seed_mission(session)
    session.add_all([_task("t1", ["backend/pay"]), _task("t2", ["backend/pay"])])
    await session.flush()

    def handler(packet: Any) -> dict[str, Any]:
        return {
            "findings": [
                {
                    "alert_id": "alert-unknown",
                    "confirmed": True,
                    "finding_type": "MISSION_DRIFT",
                    "title": "x",
                    "description": "forged",
                },
                {
                    "alert_id": packet.untrusted_sources[0].source_id,
                    "confirmed": False,
                    "finding_type": "DUPLICATE_WORK",
                    "title": "x",
                    "description": "benign",
                },
            ]
        }

    monitor = MissionGuardianMonitor(session, ScriptedLauncher(handler))
    alerts = await monitor.evaluate_deterministic(MID)
    result = await monitor.run_fresh_ai_audit(MID, alerts)
    assert result.opened_issue_ids == []


async def test_broadcaster_orders_events_and_cleans_up() -> None:
    broadcaster = MissionEventBroadcaster()
    stream = mission_event_stream(broadcaster, MID, heartbeat_seconds=0.05)
    first = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert broadcaster.subscriber_count(MID) == 1
    for n in range(3):
        await broadcaster.publish(
            SSEEventEnvelope(
                event_id=f"e{n}", mission_id=MID, event_type="stage_changed", payload={"n": n}
            )
        )
    frames = [await first, await anext(stream), await anext(stream)]
    ids = [f.splitlines()[0] for f in frames]
    assert ids == ["id: e0", "id: e1", "id: e2"]
    assert "event: stage_changed" in frames[0]
    heartbeat = await anext(stream)
    assert "event: heartbeat" in heartbeat
    await stream.aclose()
    assert broadcaster.subscriber_count(MID) == 0
    assert broadcaster.total_subscribers() == 0


async def test_last_event_id_replays_missed_events() -> None:
    broadcaster = MissionEventBroadcaster()
    for n in range(3):
        await broadcaster.publish(
            SSEEventEnvelope(event_id=f"e{n}", mission_id=MID, event_type="issue_updated")
        )
    stream = mission_event_stream(broadcaster, MID, 0.05, last_event_id="e0")
    assert (await anext(stream)).startswith("id: e1")
    assert (await anext(stream)).startswith("id: e2")
    await stream.aclose()
    assert broadcaster.subscriber_count(MID) == 0


async def test_slow_subscriber_is_bounded_and_does_not_block() -> None:
    broadcaster = MissionEventBroadcaster(queue_bound=2)
    with broadcaster.subscribe(MID) as queue:
        for n in range(5):
            await broadcaster.publish(
                SSEEventEnvelope(event_id=f"e{n}", mission_id=MID, event_type="stage_changed")
            )
        assert [queue.get_nowait().event_id for _ in range(queue.qsize())] == ["e3", "e4"]


async def test_stream_route_404_and_registered(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    app = create_app(Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'x.db'}"))
    configure_session_factory(session_factory)
    try:
        assert "get" in app.openapi()["paths"]["/api/v1/missions/{mission_id}/stream"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            response = await client.get("/api/v1/missions/missing/stream")
        assert response.status_code == 404
    finally:
        configure_session_factory(None)
