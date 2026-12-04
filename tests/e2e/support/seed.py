"""Seed the end-to-end database with a governed demo mission before the backend starts.

Run as: python -m tests.e2e.support.seed (the Playwright config does this right before uvicorn).

Everything goes through production code: the REST API through an ASGI transport, the mission
controller, the hub ACL, the Permission Agent review, the Guardian, the architect lock, the
schedulers, a real git worktree worker, the five-level QA pyramid, passports and Time-Machine
Replay. Only the Kiro gateway is scripted (tests.e2e.support.studio).

The script wipes the run directory first, writes the SQLite database and a throwaway git repository
into it, and records the generated mission ids in ``ids.json`` for the specs.
"""

import asyncio
import hashlib
import json
import os
import re
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel
from sqlalchemy import select, update

from backend.agent_runtime import FreshAgentLauncher
from backend.api.missions import get_gateway_client
from backend.config import Settings
from backend.contracts import AgentExecutionResult, AgentTaskPacket
from backend.db import get_session_factory
from backend.db.models import AgentRunAuditRow, MissionRow, MissionTaskRow
from backend.knowledge_hub import HubArtifactWrite, KnowledgeHubRepository
from backend.main import create_app
from backend.monitoring import (
    MissionGuardianMonitor,
    ModelRateCard,
    PassportService,
)
from backend.monitoring.agent_passport import PassportRow, passport_id_for
from backend.orchestration import (
    AdaptiveSchedulerCoordinator,
    CapacityEnvelope,
    ExecutionWave,
    ImplementationTaskNode,
    WorktreeWorkerAllocator,
)
from backend.verification import BaselineRegressionGuard, HierarchicalQAEngine
from tests.e2e.support.studio import DEMO_PATH, ROOT, SCENARIO, Studio
from tests.fixtures.fake_gateway import RecordingGateway
from tests.fixtures.m4_seed import init_repo, make_dag, raw_task, seed_research
from tests.fixtures.research_seed import seed_charter

AGENTS = ROOT / "agents"
FIXTURE_ID = "demo-ecommerce-patchpilot"
GATE_ID = "gate-demo"
LIVE_ID = "live-demo"
EMPTY_ID = "empty-demo"
BASE = "http://seed"


def who(agent: str, role: str, run: str, **extra: str) -> dict[str, str]:
    headers = {"X-Agent-Id": agent, "X-Agent-Run-Id": run, "X-Agent-Role": role}
    if "branch" in extra:
        headers["X-Assigned-Branch"] = extra["branch"]
    if "task" in extra:
        headers["X-Task-Id"] = extra["task"]
    return headers


MASTER = who("master", "MASTER", "RUN-M")
AUTH_SUB = who("sub-auth", "SUBMASTER", "RUN-A", branch="research/auth")
PAY_SUB = who("sub-pay", "SUBMASTER", "RUN-P", branch="research/payments")
PERM = SCENARIO["permission"]
WORKER = who(
    PERM["agent_id"], "RESEARCH_WORKER", "RUN-W", branch=PERM["branch"], task=PERM["task_id"]
)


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


def reset_run_dir(run_dir: Path) -> None:
    allowed = (ROOT / "tests" / "e2e" / ".run").resolve()
    if run_dir.resolve() != allowed and allowed not in run_dir.resolve().parents:
        raise SystemExit(f"refusing to wipe {run_dir}: it must be {allowed} or sit under it")
    if run_dir.exists():
        shutil.rmtree(run_dir)
    run_dir.mkdir(parents=True)


def _expect(response: httpx.Response, code: int) -> Any:
    if response.status_code != code:
        raise SystemExit(
            f"seed step failed: {response.request.method} {response.request.url} -> "
            f"{response.status_code} {response.text}"
        )
    return response.json()


async def seed_governed_mission(
    client: httpx.AsyncClient,
    factory: Any,
    launcher: AuditedLauncher,
    broadcaster: Any,
    run_dir: Path,
) -> str:
    """Charter, hub knowledge, permissions, guardian drift, architecture, execution, QA."""
    created = _expect(await client.post("/api/v1/missions", json=SCENARIO["mission"]), 201)
    mission_id: str = created["mission_id"]
    _expect(
        await client.post(
            f"/api/v1/missions/{mission_id}/clarify", json={"answers": SCENARIO["answers"]}
        ),
        200,
    )
    _expect(
        await client.post(
            f"/api/v1/missions/{mission_id}/approve-charter", json={"approved_by": "e2e-reviewer"}
        ),
        200,
    )
    async with factory() as s:
        await s.execute(
            update(MissionRow).where(MissionRow.mission_id == mission_id).values(stage="EXECUTION")
        )
        await seed_research(s, mission_id)
        await s.commit()

    hub = f"/api/v1/hub/{mission_id}"
    _expect(
        await client.post(
            f"{hub}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": "research/auth/overview"},
            json={
                "content": "Auth research overview: Argon2id for password hashing.",
                "title": "Auth overview",
            },
            headers=AUTH_SUB,
        ),
        201,
    )
    _expect(
        await client.post(
            f"{hub}/artifacts",
            params={"zone": PERM["denied_zone"], "branch_path": PERM["denied_path"]},
            json={"content": "raw payments schema", "title": "Payments schema"},
            headers=PAY_SUB,
        ),
        201,
    )
    _expect(
        await client.post(
            f"{hub}/summaries",
            params={"branch_path": PERM["summary_branch"]},
            json={"summary": PERM["summary"], "evidence_refs": [PERM["denied_path"]]},
            headers=PAY_SUB,
        ),
        201,
    )
    _expect(
        await client.post(
            f"{hub}/watchlist",
            json={
                "domain_tag": "payments",
                "warning_text": "Provider rate limits apply to refund calls.",
                "evidence_refs": ["https://example.org/refund-limits"],
            },
            headers=MASTER,
        ),
        201,
    )
    _expect(
        await client.post(
            f"{hub}/requests",
            json={
                "finding": "Checkout needs the refund reconciliation window.",
                "suggested_destination": "research/payments",
                "evidence_refs": [],
            },
            headers=MASTER,
        ),
        201,
    )
    _expect(
        await client.post(
            f"{hub}/logs",
            json={
                "mission_id": mission_id,
                "agent_id": "master",
                "task_id": "t-catalog",
                "role": "MASTER",
                "status": "COMPLETED",
                "completed_summary": "Charter approved and research package finalized.",
            },
            headers=MASTER,
        ),
        201,
    )

    # Backend ACL denies the out-of-branch read; the Permission Agent answers three requests.
    denied = await client.get(
        f"{hub}/artifacts",
        params={"zone": PERM["denied_zone"], "branch_path": PERM["denied_path"]},
        headers=WORKER,
    )
    if denied.status_code != 403:
        raise SystemExit(f"expected the ACL to deny the worker read, got {denied.status_code}")
    requests: list[tuple[str, str, str]] = [
        ("PR-ALT-1", PERM["denied_path"], "Need payments pricing for the auth design"),
        ("PR-APPROVE-1", "research/auth/overview", "Need the auth overview for hashing details"),
        ("PR-DENY-1", "research/payments/pricing.md", "Curious about pricing"),
        ("PR-DENY-2", "research/auth/.env", "Need the credentials file"),
    ]
    for request_id, path, reason in requests:
        _expect(
            await client.post(
                f"/api/v1/permissions/{mission_id}/requests",
                json={
                    "request_id": request_id,
                    "requesting_agent_id": PERM["agent_id"],
                    "requesting_run_id": "RUN-W",
                    "requesting_role": "RESEARCH_WORKER",
                    "task_id": PERM["task_id"],
                    "zone": PERM["denied_zone"],
                    "requested_path": path,
                    "action": "READ",
                    "reason": reason,
                },
                headers=WORKER,
            ),
            201,
        )

    # Guardian 2.0 flags drift and opens a mandatory issue. It edits nothing.
    drift = SCENARIO["drift"]
    _expect(
        await client.post(
            f"{hub}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": drift["branch_path"]},
            json={"content": drift["content"]},
            headers=AUTH_SUB,
        ),
        201,
    )
    async with factory() as s:
        monitor = MissionGuardianMonitor(s, launcher, broadcaster)
        alerts = await monitor.evaluate_deterministic(mission_id)
        await monitor.run_fresh_ai_audit(mission_id, alerts)
        await s.commit()

    await seed_execution(factory, launcher, mission_id, run_dir)
    return mission_id


async def seed_execution(
    factory: Any, launcher: AuditedLauncher, mission_id: str, run_dir: Path
) -> None:
    from backend.architect import ArchitectAuthorityService

    async with factory() as s:
        await ArchitectAuthorityService(s, launcher).create_and_lock_initial_architecture(
            mission_id, "charter-1", "package-1", "master-run-1"
        )
        await s.commit()

    repo = await init_repo(run_dir / "repo", SCENARIO["baseline"]["files"])
    task = ImplementationTaskNode.model_validate(
        {
            **raw_task("t-catalog", "catalog", paths=["feature.py"], group="g1"),
            "arch_version": 1,
        }
    )
    async with factory() as s:
        schedule = await AdaptiveSchedulerCoordinator(s, launcher).build_approved_schedule(
            make_dag(
                [raw_task("t-catalog", "catalog", paths=["feature.py"], group="g1")], mission_id
            ),
            set(),
            CapacityEnvelope(**SCENARIO["envelope"]),
            {},
        )
        s.add(
            MissionTaskRow(
                mission_id=mission_id,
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
        summary = await WorktreeWorkerAllocator(
            s, launcher, repo, run_dir / "worktrees"
        ).execute_wave(
            mission_id,
            ExecutionWave(wave_index=0, task_ids=list(schedule.waves[0].task_ids)),
            {task.task_id: task},
            "main",
        )
        manifest = BaselineRegressionGuard().snapshot_baseline(str(repo))
        qa = await HierarchicalQAEngine(s, launcher, repo).run_full_pyramid(
            mission_id,
            "charter-1",
            1,
            summary.results,
            summary.results[-1].worktree_path,
            manifest,
        )
        await s.commit()
    if summary.failed_task_ids or not qa.charter_accepted:
        raise SystemExit("seed execution or QA did not pass")


async def record_audit_and_passports(
    factory: Any, launcher: AuditedLauncher, settings: Settings
) -> None:
    """Every run gets a workforce audit row and a fresh-session passport with token costs."""
    rate = ModelRateCard(
        prompt_usd_per_1k=settings.prompt_usd_per_1k,
        completion_usd_per_1k=settings.completion_usd_per_1k,
    )
    start = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
    async with factory() as s:
        service = PassportService(s, rate, settings.budget_ceiling_usd, None)
        for index, (packet, result) in enumerate(launcher.calls):
            if await s.get(AgentRunAuditRow, result.run_id) is None:
                s.add(
                    AgentRunAuditRow(
                        run_id=result.run_id,
                        packet_id=result.packet_id,
                        mission_id=result.mission_id,
                        task_id=result.task_id,
                        agent_role=result.agent_role,
                        session_id=result.run_id,
                        status=result.status.value,
                        summary=result.summary,
                        spawn_flags_json=result.spawn_flags.model_dump(),
                        session_terminated=result.session_terminated,
                    )
                )
            if await s.scalar(
                select(PassportRow.id).where(
                    PassportRow.passport_id == passport_id_for(packet.mission_id, result.run_id)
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
                start + timedelta(seconds=index),
                start + timedelta(seconds=index + 1),
                result.status.value,
                [],
                900 + 10 * index,
                300 + index,
            )
        await s.commit()


async def seed_plain_missions(client: httpx.AsyncClient, factory: Any) -> None:
    async with factory() as s:
        s.add_all(
            [
                MissionRow(
                    mission_id=GATE_ID,
                    title="Issue gate walkthrough",
                    raw_request="Mission used to walk an issue through the Master stage gate",
                    constraints_json=[],
                    stage="BROAD_RESEARCH",
                ),
                MissionRow(
                    mission_id=LIVE_ID,
                    title="Live telemetry mission",
                    raw_request="Mission whose guardian audit is triggered while the UI is open",
                    constraints_json=[],
                    stage="BROAD_RESEARCH",
                ),
                MissionRow(
                    mission_id=EMPTY_ID,
                    title="Empty mission with no activity",
                    raw_request="Mission that has no agents, tasks, issues or passports",
                    constraints_json=[],
                    stage="DRAFT",
                ),
            ]
        )
        await s.flush()
        await seed_charter(s, LIVE_ID)
        await s.commit()
    drift = SCENARIO["drift"]
    _expect(
        await client.post(
            f"/api/v1/hub/{LIVE_ID}/artifacts",
            params={"zone": PERM["denied_zone"], "branch_path": PERM["denied_path"]},
            json={"content": "raw payments schema", "title": "Payments schema"},
            headers=PAY_SUB,
        ),
        201,
    )
    _expect(
        await client.post(
            f"/api/v1/hub/{LIVE_ID}/artifacts",
            params={"zone": "RESEARCH_LIBRARY", "branch_path": drift["branch_path"]},
            json={"content": drift["content"]},
            headers=AUTH_SUB,
        ),
        201,
    )
    async with factory() as s:
        await KnowledgeHubRepository(s).write_artifact(
            GATE_ID,
            "RESEARCH_LIBRARY",
            "research/gate/notes",
            HubArtifactWrite(content="Gate mission notes", title="Gate notes"),
            "seed",
            "MASTER",
        )
        await s.commit()


async def main() -> None:
    run_dir = Path(os.environ.get("E2E_RUN_DIR", str(ROOT / "tests" / "e2e" / ".run"))).resolve()
    reset_run_dir(run_dir)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{run_dir / 'agentforge.db'}",
        agents_dir=AGENTS,
        replay_fixture_path=DEMO_PATH,
        repo_root=run_dir / "repo",
    )
    gateway = RecordingGateway(Studio().respond)
    launcher = AuditedLauncher(FreshAgentLauncher(gateway, AGENTS))
    app = create_app(settings)
    app.dependency_overrides[get_gateway_client] = lambda: gateway
    app.state.launcher = launcher
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            factory = get_session_factory()
            demo_id = await seed_governed_mission(
                client, factory, launcher, app.state.broadcaster, run_dir
            )
            await seed_plain_missions(client, factory)
            await record_audit_and_passports(factory, launcher, settings)
            replay = _expect(
                await client.post(
                    f"/api/v1/missions/{demo_id}/replay", json={"fixture_id": FIXTURE_ID}
                ),
                200,
            )
            ids = {
                "demo": demo_id,
                "replay": replay["replayed_mission_id"],
                "gate": GATE_ID,
                "live": LIVE_ID,
                "empty": EMPTY_ID,
            }
    (run_dir / "ids.json").write_text(json.dumps(ids, indent=2), encoding="utf-8")
    print(f"seeded {len(launcher.calls)} agent runs; ids: {ids}")


if __name__ == "__main__":
    if not re.fullmatch(r"[\w./-]*", os.environ.get("E2E_RUN_DIR", "")):
        raise SystemExit("E2E_RUN_DIR contains unexpected characters")
    asyncio.run(main())
