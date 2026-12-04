"""Protected M4 invariants: architecture authority, scheduling, worktrees and 5-level QA."""

import json
import shutil
import sqlite3
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.agent_runtime import RoleManifest
from backend.api.missions import get_fresh_launcher
from backend.config import Settings
from backend.contracts.architecture import StaleArchitectureVersionError
from backend.contracts.issues import (
    IssueCreate,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.db import create_db_engine, create_session_factory
from backend.issue_hub import IssueHubRepository
from backend.main import create_app
from backend.orchestration import (
    ApprovedExecutionSchedule,
    ExecutionWave,
    ImplementationPlannerLoop,
    TaskDAGBuilder,
    VerifiedTaskDAG,
    WorktreeWorkerAllocator,
)
from tests.fixtures.m4_seed import (
    MID,
    NO_IMPROVEMENT,
    PASS_REPORT,
    architect_handler,
    git,
    init_repo,
    plan_payload,
    raw_task,
    seed_research,
    spec_payload,
    workdir_of,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"
M4_ROLES = (
    "architect",
    "implementation-planner",
    "task-splitter",
    "ai-scheduler",
    "implementer",
    "qa-agent",
    "security-agent",
    "group-handler",
    "integration-qa",
    "final-verifier",
)
ENVELOPE = {"c_api": 2, "c_budget": 4, "c_runtime": 3, "c_project": 5}
REPO_FILES = {
    "README.md": "demo\n",
    "tests/baseline/test_ok.py": "def test_ok():\n    assert True\n",
}
TASKS = [
    raw_task("cat-1", "catalog", paths=["backend/catalog/a.py"]),
    raw_task("pay-1", "payments", paths=["backend/payments/p.py"]),
    raw_task("pay-2", "payments", paths=["backend/payments/q.py"], depends_on=["pay-1"]),
]
WAVES = [["cat-1", "pay-1"], ["pay-2"]]
DONE = {"status": "DONE", "summary": "done", "issue_type": "", "issue_detail": ""}


def _handler(packet: Any) -> dict[str, Any]:
    mode = mode_of(packet)
    if mode == "plan-draft":
        return plan_payload()
    if mode == "plan-verify" or mode == "task-verify":
        return PASS_REPORT
    if mode == "plan-challenge":
        return NO_IMPROVEMENT
    if mode == "task-split":
        return {"tasks": TASKS}
    if mode == "schedule-propose":
        return {
            "waves": [
                [{"task_id": t, "worker_role": "implementer", "risk": "low"} for t in w]
                for w in WAVES
            ],
            "rationale": "layered",
        }
    if mode == "implement":
        owned = next(t for t in TASKS if t["task_id"] == packet.task_id)["owned_paths"][0]
        target = workdir_of(packet) / owned
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("value = 1\n", encoding="utf-8")
        return dict(DONE)
    if mode.startswith("qa-"):
        return {"passed": True, "findings": []}
    if mode == "architecture-change":
        return {
            "decision": "APPROVE",
            "rationale": "payments needs refunds",
            "updated_spec": spec_payload(("catalog", "payments", "refunds")),
            "affected_modules": ["payments", "refunds"],
            "research_request": "",
        }
    return architect_handler()(packet)


@dataclass
class Env:
    client: httpx.AsyncClient
    launcher: ScriptedLauncher
    factory: async_sessionmaker[AsyncSession]
    repo: Path
    wt_root: Path
    settings: Settings


async def _boot(
    tmp_path: Path,
    candidate: Path | None = None,
    handler: Callable[[Any], dict[str, Any]] = _handler,
) -> AsyncIterator[Env]:
    db_path = tmp_path / "api.db"
    repo = await init_repo(tmp_path / "repo", REPO_FILES)
    wt_root = tmp_path / "worktrees"
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        agents_dir=AGENTS,
        repo_root=repo,
        worktree_root=wt_root,
        candidate_worktree=candidate,
    )
    app = create_app(settings)
    launcher = ScriptedLauncher(handler)
    app.dependency_overrides[get_fresh_launcher] = lambda: launcher
    async with app.router.lifespan_context(app):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO missions (mission_id, title, raw_request, constraints_json, stage,"
                " clarification_round, created_at, updated_at)"
                " VALUES (?, 't', 'r', '[]', 'ARCHITECTURE', 0, '2026-01-01', '2026-01-01')",
                (MID,),
            )
        engine = create_db_engine(settings.database_url)
        factory = create_session_factory(engine)
        async with factory() as session:
            await seed_research(session)
            await session.commit()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(client, launcher, factory, repo, wt_root, settings)
        await engine.dispose()


@pytest.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    async for value in _boot(tmp_path):
        yield value


def url(suffix: str) -> str:
    return f"/api/v1/missions/{MID}/{suffix}"


LOCK_BODY = {
    "charter_id": "charter-1",
    "research_package_id": "package-1",
    "approved_by_master_run_id": "master-run-1",
}


async def _plan_and_split(env: Env) -> VerifiedTaskDAG:
    async with env.factory() as session:
        lock = await _active_lock(env)
        plan = await ImplementationPlannerLoop(session, env.launcher).generate_verified_plan(
            MID, lock
        )
        assert plan.status == "VERIFIED"
        dag = await TaskDAGBuilder(session, env.launcher).split_and_verify_dag(MID, plan)
        await session.commit()
    return dag


async def _active_lock(env: Env) -> Any:
    from backend.contracts.architecture import ArchitectureLockRecord

    response = await env.client.get(url("architecture"))
    assert response.status_code == 200
    return ArchitectureLockRecord.model_validate(response.json())


async def test_schedule_before_the_architecture_lock_is_a_409(env: Env) -> None:
    response = await env.client.post(url("schedule"), json=ENVELOPE)
    assert response.status_code == 409
    assert response.json() == {"detail": "ARCHITECTURE_STALE_OR_UNLOCKED"}
    assert (await env.client.get(url("architecture"))).status_code == 404
    assert (await env.client.post(url("qa/run"))).status_code == 409


async def test_full_pipeline_from_lock_to_charter_acceptance(env: Env) -> None:
    locked = await env.client.post(url("architecture/lock"), json=LOCK_BODY)
    assert locked.status_code == 200 and locked.json()["arch_version"] == 1
    assert locked.json()["status"] == "LOCKED"
    assert (await env.client.post(url("architecture/lock"), json=LOCK_BODY)).status_code == 409

    dag = await _plan_and_split(env)
    assert {t.arch_version for t in dag.tasks} == {1}

    response = await env.client.post(url("schedule"), json=ENVELOPE)
    assert response.status_code == 200
    schedule = ApprovedExecutionSchedule.model_validate(response.json())
    assert schedule.c_max == 2 and schedule.arch_version == 1
    assert all(len(w.task_ids) <= schedule.c_max for w in schedule.waves)
    assert [w.task_ids for w in schedule.waves] == WAVES

    tasks_by_id = {t.task_id: t for t in dag.tasks}
    async with env.factory() as session:
        allocator = WorktreeWorkerAllocator(session, env.launcher, env.repo, env.wt_root)
        for wave in schedule.waves:
            summary = await allocator.execute_wave(MID, wave, tasks_by_id, "main")
            assert summary.failed_task_ids == []
        await session.commit()
    listing = await git("worktree", "list", cwd=env.repo)
    assert len(listing.splitlines()) == 1 + len(TASKS)

    tasks = await env.client.get(url("tasks"))
    assert tasks.status_code == 200
    body = tasks.json()
    assert body["arch_version"] == 1
    assert body["dag_metrics"]["critical_path_minutes"] == 60
    assert {t["status"] for t in body["tasks"]} == {"COMPLETED"}
    assert [
        t["task_id"] for t in (await env.client.get(url("tasks?group=payments"))).json()["tasks"]
    ] == [
        "pay-1",
        "pay-2",
    ]
    assert (await env.client.get(url("tasks?status=FAILED"))).json()["tasks"] == []
    assert (await env.client.get(url("tasks?status=NOPE"))).status_code == 422

    assert (await env.client.get(url("qa"))).status_code == 404
    qa = await env.client.post(url("qa/run"))
    assert qa.status_code == 200
    summary_json = qa.json()
    assert summary_json["charter_accepted"] is True
    assert set(summary_json["level_reports"]) == {
        "L1_POINT_AND_SECURITY",
        "L2_GROUP_HANDLER",
        "L3_MODULE_INTEGRATION",
        "L4_BASELINE_REGRESSION",
        "L5_FINAL_VERIFIER",
    }
    assert (await env.client.get(url("qa"))).json() == summary_json
    qa_packets = [p for p in env.launcher.packets if mode_of(p).startswith("qa-")]
    assert qa_packets and all(p.allowed_write_scopes == [] for p in qa_packets)


async def test_architecture_change_fences_stale_version_one_work(env: Env) -> None:
    assert (await env.client.post(url("architecture/lock"), json=LOCK_BODY)).status_code == 200
    dag = await _plan_and_split(env)
    async with env.factory() as session:
        repo = IssueHubRepository(session)
        issue = await repo.open_issue(
            MID,
            IssueCreate(
                issue_type=IssueType.ARCHITECTURE_CHANGE, title="ARCH-022", description="refunds"
            ),
            "payments-implementer",
            "run-impl",
            "IMPLEMENTATION_WORKER",
        )
        await repo.transition_issue(
            MID,
            issue.issue_id,
            IssueTransitionRequest(
                to_status=IssueStatus.TRIAGED,
                actor_agent_id="master",
                actor_run_id="run-master",
                actor_role="MASTER",
            ),
        )
        await session.commit()

    change = {
        "issue_id": issue.issue_id,
        "request": {"summary": "refund endpoint", "affected_modules": ["payments"]},
        "master_triage_run_id": "run-master",
    }
    response = await env.client.post(url("architecture/changes"), json=change)
    assert response.status_code == 200
    decision = response.json()
    assert decision["decision"] == "APPROVE" and decision["new_arch_version"] == 2
    assert sorted(decision["replan_directive"]["invalidated_task_ids"]) == ["pay-1", "pay-2"]
    assert (await env.client.get(url("architecture"))).json()["arch_version"] == 2

    stale = await env.client.post(url("schedule"), json=ENVELOPE)
    assert stale.status_code == 409 and stale.json() == {"detail": "ARCHITECTURE_STALE_OR_UNLOCKED"}
    states = {
        t["task_id"]: t["status"] for t in (await env.client.get(url("tasks"))).json()["tasks"]
    }
    assert states == {"cat-1": "PENDING", "pay-1": "INVALIDATED", "pay-2": "INVALIDATED"}

    async with env.factory() as session:
        allocator = WorktreeWorkerAllocator(session, env.launcher, env.repo, env.wt_root)
        with pytest.raises(StaleArchitectureVersionError):
            await allocator.execute_wave(
                MID,
                ExecutionWave(wave_index=0, task_ids=["cat-1"]),
                {t.task_id: t for t in dag.tasks},
                "main",
            )

    ineligible = await env.client.post(
        url("architecture/changes"), json={**change, "issue_id": "missing"}
    )
    assert ineligible.status_code == 404


async def test_unauthorized_baseline_edit_in_a_candidate_copy_is_a_409(tmp_path: Path) -> None:
    repo_copy = tmp_path / "candidate"
    async for env in _boot(tmp_path, candidate=repo_copy):
        assert (await env.client.post(url("architecture/lock"), json=LOCK_BODY)).status_code == 200
        await _plan_and_split(env)
        assert (await env.client.post(url("schedule"), json=ENVELOPE)).status_code == 200
        shutil.copytree(env.repo, repo_copy, ignore=shutil.ignore_patterns(".git"))
        (repo_copy / "tests/baseline/test_ok.py").write_text("def test_ok():\n    pass\n")
        response = await env.client.post(url("qa/run"))
        assert response.status_code == 409
        assert response.json() == {"detail": "BASELINE_TAMPER_DETECTED"}
        assert (await env.client.get(url("qa"))).status_code == 404


async def test_validation_and_unknown_missions(env: Env) -> None:
    bad = await env.client.post(url("schedule"), json={**ENVELOPE, "c_api": -1})
    assert bad.status_code == 422
    assert (
        await env.client.post(url("architecture/lock"), json={"charter_id": "x"})
    ).status_code == 422
    for method, path in (
        ("GET", "architecture"),
        ("GET", "tasks"),
        ("POST", "schedule"),
        ("POST", "qa/run"),
        ("GET", "qa"),
    ):
        response = await env.client.request(
            method, f"/api/v1/missions/ghost/{path}", json=ENVELOPE if method == "POST" else None
        )
        assert response.status_code == 404


async def test_review_failure_returns_422_and_keeps_the_defect_issue(tmp_path: Path) -> None:
    def failing_review(packet: Any) -> dict[str, Any]:
        if mode_of(packet) == "architecture-review":
            return {"verdict": "FAIL", "defects": ["no payments module"], "notes": ""}
        return _handler(packet)

    async for env in _boot(tmp_path, handler=failing_review):
        response = await env.client.post(url("architecture/lock"), json=LOCK_BODY)
        assert (
            response.status_code == 422
            and response.json()["detail"] == "ARCHITECTURE_REVIEW_FAILED"
        )
        async with env.factory() as session:
            issues = await IssueHubRepository(session).list_issues(MID)
        assert [i.issue_id for i in issues] == [response.json()["issue_id"]]
        assert (await env.client.get(url("architecture"))).status_code == 404


def test_m4_routes_are_registered() -> None:
    app = create_app(Settings(agents_dir=AGENTS))
    paths = app.openapi()["paths"]
    base = "/api/v1/missions/{mission_id}"
    expected = {
        f"{base}/architecture": {"get"},
        f"{base}/architecture/lock": {"post"},
        f"{base}/architecture/changes": {"post"},
        f"{base}/tasks": {"get"},
        f"{base}/schedule": {"post"},
        f"{base}/qa/run": {"post"},
        f"{base}/qa": {"get"},
    }
    for path, methods in expected.items():
        assert methods <= set(paths[path])


@pytest.mark.parametrize("role", M4_ROLES)
def test_all_ten_m4_role_manifests_are_strict_fresh_roles(role: str) -> None:
    path = AGENTS / f"{role}.json"
    manifest = RoleManifest.model_validate_json(path.read_text())
    assert manifest.role == role
    assert manifest.execution_mode == "one_shot_fresh"
    assert manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
    assert "untrusted" in manifest.system_instructions.lower()
    assert set(json.loads(path.read_text())) == {
        "role",
        "displayName",
        "executionMode",
        "systemInstructions",
        "contextPolicy",
        "allowSessionContinuation",
    }
