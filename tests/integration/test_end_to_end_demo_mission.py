"""Deterministic end-to-end demo: every submission priority through the real services.

Agents are scripted at the Kiro gateway boundary only. Everything above it is production code:
the fresh launcher and context firewall, output validation, mission controller, hub ACL,
permission enforcement, issue hub and stage gate, research loops, architect lock, schedulers,
worktree workers, five-level QA, guardian, passports, replay and the MCP tools.
"""

import hashlib
import json
import re
import time
from collections import Counter
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import FreshAgentLauncher, KiroSpawnRequest
from backend.agent_runtime.context_firewall import find_forbidden_key
from backend.api.missions import get_gateway_client
from backend.api.stream import mission_event_stream
from backend.config import Settings
from backend.contracts import AgentExecutionResult, AgentTaskPacket
from backend.contracts.permissions import CapabilityGrantCreate
from backend.db import get_session_factory
from backend.db.models import MissionRow, MissionTaskRow
from backend.knowledge_hub import (
    CapabilityACLEngine,
    HubArtifactWrite,
    KnowledgeHubRepository,
    SummaryNoteService,
    SummaryNoteWrite,
)
from backend.knowledge_hub.access_control import CapabilityGrantRow
from backend.knowledge_hub.repository import HubArtifactRow
from backend.knowledge_hub.summary_notes import SummaryNoteRow
from backend.main import create_app
from backend.monitoring import (
    MissionGuardianMonitor,
    ModelRateCard,
    PassportService,
    RecordedRunFixture,
    ReplayEngine,
)
from backend.monitoring.agent_passport import PassportRow, passport_id_for
from backend.monitoring.replay_engine import compute_trace_digest
from backend.orchestration import (
    AdaptiveSchedulerCoordinator,
    CapacityEnvelope,
    ExecutionWave,
    ImplementationTaskNode,
    WorktreeWorkerAllocator,
)
from backend.research_engine.point_challenger_loop import PointChallengerLoop
from backend.research_engine.research_splitter import ResearchPointSpec, SplitBudget
from backend.research_engine.split_quality_loop import ResearchSplitQualityLoop
from backend.verification import BaselineRegressionGuard, HierarchicalQAEngine
from mcp_server import AgentForgeMCPTools
from tests.fixtures.fake_gateway import RecordingGateway
from tests.fixtures.m4_seed import (
    MODULES,
    architect_handler,
    init_repo,
    make_dag,
    raw_task,
    seed_research,
    workdir_of,
)

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ROOT / "agents"
DEMO_PATH = ROOT / "tests" / "fixtures" / "demo_missions.json"
DOCUMENT: dict[str, Any] = json.loads(DEMO_PATH.read_text(encoding="utf-8"))
SC: dict[str, Any] = DOCUMENT["scenario"]
FIXTURE_ID = "demo-ecommerce-patchpilot"
DEMO = "demo-1"
REPORT = "Research/Broad/verified_report.json"
POINT = ResearchPointSpec(
    point_id="AUTH-001",
    group_slug="auth",
    topic_slug="hashing",
    title="Password hashing",
    question="Which password hashing scheme should be used?",
    success_criteria=["Compares bcrypt and Argon2id with sources"],
)
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
CI_BUDGET_SECONDS = 30


def who(agent: str, role: str, run: str = "RUN-1", **extra: str) -> dict[str, str]:
    headers = {"X-Agent-Id": agent, "X-Agent-Run-Id": run, "X-Agent-Role": role}
    if "branch" in extra:
        headers["X-Assigned-Branch"] = extra["branch"]
    if "task" in extra:
        headers["X-Task-Id"] = extra["task"]
    return headers


MASTER = who("master", "MASTER", "RUN-M")
AUTH_SUB = who("sub-auth", "SUBMASTER", "RUN-A", branch="research/auth")
PAY_SUB = who("sub-pay", "SUBMASTER", "RUN-P", branch="research/payments")
FIXER = who("architect-1", "SUBMASTER", "RUN-F", branch="research/auth")


def group(slug: str) -> dict[str, Any]:
    pid = f"{slug[:3].upper()}-001"
    return {
        "group_slug": slug,
        "title": f"Group {slug}",
        "summary": "s",
        "topics": [
            {
                "topic_slug": "main",
                "title": "Main",
                "points": [
                    {
                        "point_id": pid,
                        "group_slug": slug,
                        "topic_slug": "main",
                        "title": f"Investigate {slug}",
                        "question": f"What is the best approach for {slug}?",
                        "success_criteria": ["Cited sources"],
                    }
                ],
            }
        ],
    }


def research(rec: str, **extra: Any) -> dict[str, Any]:
    return {
        "findings": "Findings",
        "recommendation": rec,
        "sources": [{"source_uri": "https://e.org/h", "excerpt": "bcrypt is common"}],
        **extra,
    }


def wire(*waves: list[str]) -> dict[str, Any]:
    return {
        "waves": [
            [{"task_id": t, "worker_role": "implementer", "risk": "low"} for t in w] for w in waves
        ],
        "rationale": "scripted",
    }


ALERT_SOURCE = re.compile(r'<untrusted_data source_id="([^"]+)">(.*?)</untrusted_data>', re.S)


class Studio:
    """Scripted agent responses keyed by role and mode, served at the gateway boundary."""

    def __init__(self, tmp_path: Path) -> None:
        split = SC["split"]
        self.queues: dict[str, list[Any]] = {
            "clarifier": list(SC["clarifier"]),
            "master": [SC["charter"]],
            "research-splitter:split": [{"groups": [group(s) for s in split["first"]]}],
            "research-splitter:split-fix": [{"groups": [group(s) for s in split["fixed"]]}],
            "split-verifier:split-verify": [
                {
                    "passed": False,
                    "defects": [split["defect"]],
                    "uncovered_domains": split["uncovered"],
                },
                {"passed": True, "defects": [], "uncovered_domains": []},
            ],
            "researcher:point-research": [research("Use bcrypt")],
            "research-verifier:point-verify": [{"passed": False, "defect_notes": ["unsupported"]}],
            "challenger:point-challenge": [
                {
                    "disposition": "IMPROVEMENT_REQUIRED",
                    "better_alternatives": ["Argon2id resists GPU cracking"],
                    "overlooked_risks": ["bcrypt truncates at 72 bytes"],
                    "justification": "OWASP recommends Argon2id first.",
                }
            ],
            "research-fixer:point-fix": [research("Use Argon2id", change_summary="switched")],
            "research-verifier:point-final-verify": [{"passed": True, "defect_notes": []}],
            "permission-agent": [
                {
                    "outcome": "ALTERNATIVE",
                    "rationale": "Raw payments research is out of branch; use the summary.",
                    "alternative_summary_path": SC["permission"]["summary_branch"],
                    "approved_read_prefixes": [],
                    "approved_write_prefixes": [],
                }
            ],
            "mission-guardian": [self._guardian],
            "verifier": [{"passed": True, "summary": "fix confirmed", "defect_notes": []}],
            "architect:architecture-design": [architect_handler()(_Fake("architecture-design"))],
            "architect:architecture-review": [
                {"verdict": "PASS", "defects": [], "notes": "consistent"}
            ],
            "ai-scheduler:schedule-propose": [wire(["t-catalog"])],
        }
        self.tmp_path = tmp_path

    @staticmethod
    def _guardian(payload: dict[str, Any]) -> dict[str, Any]:
        findings = []
        for raw in payload["untrusted_sources"]:
            match = ALERT_SOURCE.search(raw)
            assert match is not None
            body = json.loads(match.group(2).replace("&lt;", "<"))
            if "research/auth/p1" in body["summary"]:
                findings.append(
                    {
                        "alert_id": match.group(1),
                        "confirmed": True,
                        "finding_type": body["finding_type"],
                        "title": SC["drift"]["title"],
                        "description": body["summary"],
                        "recommended_action": "Route to the Architect for scope repair",
                    }
                )
        return {"findings": findings}

    def respond(self, request: KiroSpawnRequest) -> dict[str, Any]:
        payload = json.loads(request.task_payload_json)
        objective: str = payload["objective"]
        found = re.search(r"\[mode:([a-z0-9-]+)\]", objective)
        mode = found.group(1) if found else ""
        if mode.startswith("qa-"):
            return {"summary": "ok", "structured_output": {"passed": True, "findings": []}}
        if mode == "implement":
            (workdir_of(_Objective(objective)) / "feature.py").write_text(
                "x = 1\n", encoding="utf-8"
            )
            return {
                "summary": "done",
                "structured_output": {
                    "status": "DONE",
                    "summary": "done",
                    "issue_type": "",
                    "issue_detail": "",
                },
            }
        key = f"{request.role}:{mode}" if mode else request.role
        item = self.queues[key].pop(0)
        out = item(payload) if callable(item) else item
        return {"summary": f"{request.role} ok", "structured_output": out}


class _Fake:
    def __init__(self, mode: str) -> None:
        self.objective = f"[mode:{mode}]"


class _Objective:
    def __init__(self, objective: str) -> None:
        self.objective = objective


class AuditedLauncher:
    """Wraps the real fresh launcher and keeps every (packet, result) pair for passports."""

    def __init__(self, inner: FreshAgentLauncher) -> None:
        self._inner = inner
        self.calls: list[tuple[AgentTaskPacket, AgentExecutionResult]] = []

    @property
    def gateway(self) -> Any:
        return self._inner.gateway

    async def launch_fresh_agent(
        self,
        packet: AgentTaskPacket,
        output_model: type[BaseModel] | None = None,
        **options: Any,
    ) -> AgentExecutionResult:
        result = await self._inner.launch_fresh_agent(packet, output_model, **options)
        self.calls.append((packet, result))
        return result

    def modes(self) -> list[str]:
        out = []
        for packet, _ in self.calls:
            found = re.search(r"\[mode:([a-z0-9-]+)\]", packet.objective)
            out.append(f"{packet.agent_role}:{found.group(1)}" if found else packet.agent_role)
        return out


@pytest.fixture
async def stage(
    tmp_path: Path,
) -> AsyncIterator[tuple[Any, httpx.AsyncClient, Studio, Any, AuditedLauncher]]:
    studio = Studio(tmp_path)
    gateway = RecordingGateway(studio.respond)
    launcher = AuditedLauncher(FreshAgentLauncher(gateway, AGENTS))
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'demo.db'}",
        agents_dir=AGENTS,
        replay_fixture_path=DEMO_PATH,
        repo_root=tmp_path / "repo",
    )
    app = create_app(settings)
    app.dependency_overrides[get_gateway_client] = lambda: gateway
    app.state.launcher = launcher
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://demo") as client:
            yield app, client, studio, gateway, launcher


Stage = tuple[Any, httpx.AsyncClient, Studio, Any, AuditedLauncher]


def digest_of_repo_baseline() -> str:
    return BaselineRegressionGuard().snapshot_baseline(str(ROOT)).root_hash


def test_recorded_fixture_digest_is_current() -> None:
    fixture = RecordedRunFixture.model_validate(DOCUMENT["fixtures"][0])
    assert fixture.fixture_id == FIXTURE_ID
    assert len(fixture.steps) == 17
    assert fixture.expected_trace_digest == compute_trace_digest(fixture)
    assert not re.search(r"(\bsk-[a-z0-9]{8,}|bearer |api[_-]?key)", DEMO_PATH.read_text(), re.I)


async def test_full_demo_mission_end_to_end(stage: Stage, tmp_path: Path) -> None:
    app, client, studio, gateway, launcher = stage
    started = time.monotonic()
    baseline_before = digest_of_repo_baseline()
    factory = get_session_factory()
    broadcaster = app.state.broadcaster

    # 1-2. Fresh Clarifier, Master charter draft, approval and version lock through the API.
    created = await client.post("/api/v1/missions", json=SC["mission"])
    assert created.status_code == 201 and created.json()["stage"] == "CLARIFYING"
    intake_id = created.json()["mission_id"]
    assert [q["question_id"] for q in created.json()["pending_questions"]] == ["q-payments"]
    clarified = await client.post(
        f"/api/v1/missions/{intake_id}/clarify", json={"answers": SC["answers"]}
    )
    assert clarified.json()["stage"] == "AWAITING_CHARTER_APPROVAL"
    approved = await client.post(
        f"/api/v1/missions/{intake_id}/approve-charter", json={"approved_by": "judge"}
    )
    assert approved.json()["stage"] == "CHARTER_APPROVED"
    assert approved.json()["charter"]["approved_by"] == "judge"
    assert launcher.modes() == ["clarifier", "clarifier", "master"]

    # The governed mission that the rest of the demo runs on.
    async with factory() as s:
        s.add(
            MissionRow(
                mission_id=DEMO,
                title=SC["mission"]["title"],
                raw_request=SC["mission"]["raw_request"],
                constraints_json=SC["mission"]["constraints"],
                stage="BROAD_RESEARCH",
            )
        )
        await seed_research(s, DEMO)
        await KnowledgeHubRepository(s).write_artifact(
            DEMO, "RESEARCH_LIBRARY", REPORT, HubArtifactWrite(content="{}"), "seed", "MASTER"
        )
        await s.commit()

    # 6. Research Split-Verify-Fix: the Split Verifier catches a missing decomposition.
    async with factory() as s:
        tree = await ResearchSplitQualityLoop(s, launcher).run_verified_split(
            DEMO, REPORT, SplitBudget()
        )
        await s.commit()
    assert tree.passed and tree.fix_rounds_used == 1
    assert {g.group_slug for g in tree.tree.groups} >= {"checkout", "payments"}

    # 7. Challenger finds a better alternative, a fresh fixer applies it, a fresh verifier confirms.
    async with factory() as s:
        await SummaryNoteService(s).upsert_summary(
            DEMO,
            "Research/auth",
            SummaryNoteWrite(summary="Auth digest", evidence_refs=["e"]),
            "sub",
        )
        grant = await CapabilityACLEngine(s).issue_grant(
            CapabilityGrantCreate(
                mission_id=DEMO,
                agent_id="submaster-auth",
                agent_run_id="RUN-AUTH",
                task_id="TASK-AUTH",
                read_prefixes=["Research/auth"],
                write_prefixes=["Research/auth"],
            ),
            "demo",
        )
        point = await PointChallengerLoop(s, launcher).execute_and_finalize_point(
            DEMO, POINT, grant.grant_id
        )
        await s.commit()
    assert point.status == "FINALIZED" and point.repair_rounds_used == 1

    # 3 + 5. Backend ACL denies an out-of-branch read; a fresh Permission Agent offers a summary.
    perm = SC["permission"]
    hub = f"/api/v1/hub/{DEMO}"
    assert (
        await client.post(
            f"{hub}/artifacts",
            params={"zone": perm["denied_zone"], "branch_path": perm["denied_path"]},
            json={"content": "raw payments schema"},
            headers=PAY_SUB,
        )
    ).status_code == 201
    assert (
        await client.post(
            f"{hub}/summaries",
            params={"branch_path": perm["summary_branch"]},
            json={"summary": perm["summary"], "evidence_refs": [perm["denied_path"]]},
            headers=PAY_SUB,
        )
    ).status_code == 201
    worker = who(
        perm["agent_id"], "RESEARCH_WORKER", "RUN-W", branch=perm["branch"], task=perm["task_id"]
    )
    read = {"zone": perm["denied_zone"], "branch_path": perm["denied_path"]}
    denied = await client.get(f"{hub}/artifacts", params=read, headers=worker)
    assert denied.status_code == 403 and denied.json()["code"] == "PERMISSION_DENIED"
    request = {
        "request_id": "PR-DEMO",
        "requesting_agent_id": perm["agent_id"],
        "requesting_run_id": "RUN-W",
        "requesting_role": "RESEARCH_WORKER",
        "task_id": perm["task_id"],
        "zone": perm["denied_zone"],
        "requested_path": perm["denied_path"],
        "action": "READ",
        "reason": "Need payments pricing for the auth design",
    }
    decision = await client.post(
        f"/api/v1/permissions/{DEMO}/requests", json=request, headers=worker
    )
    assert decision.status_code == 201
    assert decision.json()["outcome"] == "ALTERNATIVE"
    assert decision.json()["alternative_summary_path"] == perm["summary_branch"]
    assert (await client.get(f"{hub}/artifacts", params=read, headers=worker)).status_code == 403
    zone7 = await client.get(
        f"{hub}/artifacts",
        params={"zone": "ACCESS_CONTROL_DECISIONS", "branch_prefix": "permissions"},
        headers=MASTER,
    )
    assert [a["title"] for a in zone7.json()] == ["ALTERNATIVE PR-DEMO"]

    # 11. Guardian 2.0 flags drift and reports it. It edits nothing.
    drift = SC["drift"]
    assert (
        await client.post(
            f"{hub}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": drift["branch_path"]},
            json={"content": drift["content"]},
            headers=AUTH_SUB,
        )
    ).status_code == 201

    async def census(s: AsyncSession) -> tuple[int, int, int, int, str]:
        counts = [
            int((await s.scalar(select(func.count()).select_from(t))) or 0)
            for t in (HubArtifactRow, SummaryNoteRow, MissionTaskRow, CapabilityGrantRow)
        ]
        rows = await s.scalars(select(HubArtifactRow.sha256_digest).order_by(HubArtifactRow.id))
        return (
            counts[0],
            counts[1],
            counts[2],
            counts[3],
            hashlib.sha256("".join(rows).encode()).hexdigest(),
        )

    async with factory() as s:
        before = await census(s)
        monitor = MissionGuardianMonitor(s, launcher, broadcaster)
        alerts = await monitor.evaluate_deterministic(DEMO)
        drift_alerts = [a for a in alerts if "research/auth/p1" in a.summary]
        assert [a.finding_type for a in drift_alerts] == ["MISSION_DRIFT"]
        check = await monitor.run_fresh_ai_audit(DEMO, alerts)
        after = await census(s)
        await s.commit()
    assert len(check.opened_issue_ids) == 1
    assert after == before  # no hub artifact, note, task or grant was created, changed or removed
    drift_issue = check.opened_issue_ids[0]
    assert launcher.modes()[-1] == "mission-guardian"

    # 4. The open mandatory issue blocks the Master stage gate until routed, fixed and verified.
    issues = f"/api/v1/issues/{DEMO}"
    gate = f"{issues}/gates/RESEARCH_APPROVAL"
    blocked = await client.post(gate, headers=MASTER)
    assert blocked.status_code == 409 and blocked.json()["blocking_issue_ids"] == [drift_issue]
    routed = await client.post(
        f"{issues}/{drift_issue}/triage", json={"severity": "MANDATORY"}, headers=MASTER
    )
    assert routed.status_code == 200 and routed.json()["target_specialist_role"] == "architect"
    for to in ("IN_PROGRESS", "FIXED"):
        step = await client.post(
            f"{issues}/{drift_issue}/transition",
            json={"to_status": to, "fix_artifact_refs": ["Research/auth/p1-fixed"]},
            headers=FIXER,
        )
        assert step.status_code == 200
    unverified = await client.post(gate, headers=MASTER)
    assert unverified.status_code == 409 and unverified.json()["unverified_fixed_ids"] == [
        drift_issue
    ]
    verified = await client.post(f"{issues}/{drift_issue}/verify", headers=MASTER)
    assert verified.json()["passed"] and verified.json()["new_status"] == "RESOLVED"
    assert (await client.post(gate, headers=MASTER)).status_code == 200

    # 8. Architect locks version 1.
    async with factory() as s:
        from backend.architect import ArchitectAuthorityService

        lock = await ArchitectAuthorityService(s, launcher).create_and_lock_initial_architecture(
            DEMO, "charter-1", "package-1", "master-run-1"
        )
        await s.commit()
    assert lock.arch_version == 1 and set(lock.spec.module_names()) == set(MODULES)

    # 9. AI proposal validated by the backend C_max rules, then an isolated worktree worker.
    repo = await init_repo(tmp_path / "repo", SC["baseline"]["files"])
    task = ImplementationTaskNode.model_validate(
        {
            **raw_task("t-catalog", "catalog", paths=["feature.py"], group="g1"),
            "arch_version": 1,
        }
    )
    async with factory() as s:
        schedule = await AdaptiveSchedulerCoordinator(s, launcher).build_approved_schedule(
            make_dag([raw_task("t-catalog", "catalog", paths=["feature.py"], group="g1")], DEMO),
            set(),
            CapacityEnvelope(**SC["envelope"]),
            {},
        )
        s.add(
            MissionTaskRow(
                mission_id=DEMO,
                dag_id="d",
                task_id=task.task_id,
                group_id=task.group_id,
                module=task.module,
                arch_version=1,
                status="SCHEDULED",
                node_json=task.model_dump(mode="json"),
            )
        )
        await s.flush()
        summary = await WorktreeWorkerAllocator(s, launcher, repo, tmp_path / "wt").execute_wave(
            DEMO,
            ExecutionWave(wave_index=0, task_ids=list(schedule.waves[0].task_ids)),
            {task.task_id: task},
            "main",
        )
        # 10. Five-level QA including the protected baseline and the Final Mission Verifier.
        manifest = BaselineRegressionGuard().snapshot_baseline(str(repo))
        qa = await HierarchicalQAEngine(s, launcher, repo).run_full_pyramid(
            DEMO, "charter-1", 1, summary.results, summary.results[-1].worktree_path, manifest
        )
        await s.commit()
    assert schedule.c_max == 4 and [w.task_ids for w in schedule.waves] == [["t-catalog"]]
    assert summary.failed_task_ids == []
    assert qa.charter_accepted and qa.baseline_comparison.integrity.intact

    # 12. Every run emitted a fresh-session passport; MCP traces match what is persisted.
    settings: Settings = app.state.settings
    rate = ModelRateCard(
        prompt_usd_per_1k=settings.prompt_usd_per_1k,
        completion_usd_per_1k=settings.completion_usd_per_1k,
    )
    assert len(launcher.calls) == len(gateway.requests) == len(gateway.sessions)
    assert set(gateway.terminated) == set(gateway.sessions)
    for request_seen in gateway.requests:
        assert find_forbidden_key(json.loads(request_seen.task_payload_json)) is None
    async with factory() as s:
        service = PassportService(s, rate, Decimal("25"), broadcaster)
        for index, (packet, result) in enumerate(launcher.calls):
            flags = result.spawn_flags.model_dump()
            assert flags == dict.fromkeys(FLAGS, False) and result.session_terminated
            if await s.scalar(
                select(PassportRow.id).where(
                    PassportRow.passport_id == passport_id_for(result.mission_id, result.run_id)
                )
            ):
                continue  # already recorded by the production launcher path
            await service.record_passport(
                packet.mission_id,
                result.run_id,
                result.agent_role,
                packet.task_id,
                hashlib.sha256(packet.model_dump_json().encode()).hexdigest(),
                [],
                [],
                list(packet.evidence_refs)[:5],
                _clock(index),
                _clock(index + 1),
                result.status.value,
                [],
                900 + 10 * index,
                300 + index,
            )
        await s.commit()
    async with factory() as s:
        stored = await PassportService(s, rate).list_passports(DEMO)
        assert await PassportService(s, rate).verify_integrity(DEMO) == []
    expected_runs = Counter(p.mission_id for p, _ in launcher.calls)[DEMO]
    assert len(stored) == expected_runs and expected_runs >= 20
    tools = AgentForgeMCPTools(factory, launcher, settings)
    trace = await tools.get_mission_trace(DEMO)
    assert [p["passport_id"] for p in trace["passports"]] == [p.passport_id for p in stored]
    assert Decimal(trace["cost_summary"]["total_cost_usd"]) == sum(
        (p.cost_usd for p in stored), Decimal(0)
    )
    open_issues = await tools.list_open_issues(DEMO)
    assert open_issues == []  # the drift issue is resolved

    # 12. Time-Machine Replay reproduces the recorded trace offline.
    async with factory() as s:
        engine = ReplayEngine(s, broadcaster)
        replay = await engine.replay_mission(FIXTURE_ID, DEMO_PATH)
        again = await engine.replay_mission(FIXTURE_ID, DEMO_PATH)
        await s.commit()
    assert replay.trace_digest_match and replay.external_calls_made == 0 and replay.step_count == 17
    assert again.trace_digest_match and again.replayed_mission_id != replay.replayed_mission_id
    api_replay = await client.post(
        f"/api/v1/missions/{DEMO}/replay", json={"fixture_id": FIXTURE_ID}
    )
    assert api_replay.status_code == 200 and api_replay.json()["trace_digest_match"] is True
    assert Decimal(api_replay.json()["total_cost_usd"]) == replay.total_cost_usd
    assert len(gateway.requests) == len(launcher.calls)  # replay launched nothing live

    # SSE: ordered frames, including the guardian alert and passports, reach a late subscriber.
    stream = mission_event_stream(broadcaster, DEMO, 0.05, last_event_id="unknown")
    types: list[str] = []
    for _ in range(len(broadcaster.history_after(DEMO, "unknown"))):
        frame = await anext(stream)
        types.append(frame.splitlines()[1].removeprefix("event: "))
    await stream.aclose()
    assert "guardian_alert" in types and "passport_recorded" in types
    assert broadcaster.total_subscribers() == 0

    assert digest_of_repo_baseline() == baseline_before
    assert time.monotonic() - started < CI_BUDGET_SECONDS


def _clock(offset: int) -> Any:
    from datetime import UTC, datetime, timedelta

    return datetime(2026, 3, 1, 9, 0, tzinfo=UTC) + timedelta(seconds=offset)
