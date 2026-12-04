import asyncio
import inspect
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import RoleManifest
from backend.architect import ArchitectAuthorityService
from backend.contracts.architecture import (
    ArchitectureReviewVerdict,
    ArchitectureSpec,
    StaleArchitectureVersionError,
)
from backend.contracts.issues import IssueType
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.orchestration import (
    ExecutionWave,
    ImplementationTaskNode,
    WorktreeWorkerAllocator,
)
from backend.orchestration.worker_allocator import (
    WorktreeLeaseRow,
    audit_paths,
    parse_status_paths,
)
from tests.fixtures.m4_seed import (
    MID,
    architect_handler,
    git,
    init_repo,
    lock_v1,
    raw_task,
    seed_research,
    spec_payload,
    workdir_of,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"


def node(task_id: str, module: str = "catalog", **kw: Any) -> ImplementationTaskNode:
    return ImplementationTaskNode.model_validate(
        {**raw_task(task_id, module, **kw), "arch_version": 1}
    )


def write(packet: Any, files: dict[str, str]) -> None:
    root = workdir_of(packet)
    for rel, body in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")


DONE: dict[str, Any] = {
    "status": "DONE",
    "summary": "implemented",
    "issue_type": "",
    "issue_detail": "",
}


def worker_handler(plans: dict[str, Any]) -> Any:
    base = architect_handler()

    async def handle(packet: Any) -> dict[str, Any]:
        if mode_of(packet) != "implement":
            return base(packet)
        plan = plans[packet.task_id]
        if callable(plan):
            out = plan(packet)
            return dict(await out if inspect.isawaitable(out) else out)
        write(packet, plan)
        return dict(DONE)

    return handle


class Env:
    def __init__(
        self,
        session: AsyncSession,
        launcher: ScriptedLauncher,
        repo: Path,
        root: Path,
    ) -> None:
        self.session = session
        self.launcher = launcher
        self.repo = repo
        self.root = root
        self.allocator = WorktreeWorkerAllocator(session, launcher, repo, root)


async def make_env(session: AsyncSession, tmp_path: Path, plans: dict[str, Any]) -> Env:
    await seed_research(session)
    launcher = ScriptedLauncher(worker_handler(plans))
    await lock_v1(session, launcher)
    repo = await init_repo(
        tmp_path / "repo",
        {"README.md": "x\n", "backend/catalog/__init__.py": "", "tests/baseline/test_a.py": "A\n"},
    )
    return Env(session, launcher, repo, tmp_path / "worktrees")


def worktree_paths(listing: str) -> list[str]:
    return [line.split(" ", 1)[1] for line in listing.splitlines() if line.startswith("worktree ")]


def test_pure_helpers() -> None:
    z = "R  new.py\0old.py\0 M a/b.py\0?? c.py\0"
    assert parse_status_paths(z) == ["new.py", "old.py", "a/b.py", "c.py"]
    owned = ["backend/catalog"]
    assert audit_paths(["backend/catalog/x.py", "tests/unit/test_x.py"], owned) == []
    assert audit_paths(["backend/pay/x.py", "tests/baseline/t.py", "tests/unitx/a.py"], owned) == [
        "OUT_OF_SCOPE backend/pay/x.py",
        "BASELINE_TAMPER tests/baseline/t.py",
        "OUT_OF_SCOPE tests/unitx/a.py",
    ]


async def test_three_concurrent_tasks_get_isolated_worktrees_and_branches(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await make_env(session, tmp_path, {})
    tasks = [node(f"t{i}", paths=[f"backend/catalog/m{i}.py"]) for i in range(3)]
    leases = await asyncio.gather(*(env.allocator.allocate_worktree(MID, t, "main") for t in tasks))
    assert len({lease.worktree_path for lease in leases}) == 3
    assert {lease.branch_name for lease in leases} == {f"wt/{MID}/t{i}" for i in range(3)}
    listing = await git("worktree", "list", "--porcelain", cwd=env.repo)
    assert len(worktree_paths(listing)) == 4
    for lease in leases:
        assert Path(lease.worktree_path).is_dir()
        assert (
            await git("rev-parse", "HEAD", cwd=lease.worktree_path)
        ).strip() == lease.base_commit
        assert lease.arch_version == 1 and lease.owned_paths


async def test_wave_runs_fresh_implementers_and_commits_on_task_branches(
    session: AsyncSession, tmp_path: Path
) -> None:
    plans = {
        "t0": {"backend/catalog/m0.py": "x = 0\n", "tests/unit/test_m0.py": "def test(): pass\n"},
        "t1": {"backend/catalog/m1.py": "x = 1\n"},
        "t2": {},
    }
    env = await make_env(session, tmp_path, plans)
    tasks = {f"t{i}": node(f"t{i}", paths=[f"backend/catalog/m{i}.py"]) for i in range(3)}
    wave = ExecutionWave(wave_index=0, task_ids=["t0", "t1", "t2"])
    for t in tasks.values():
        session.add(
            MissionTaskRow(
                mission_id=MID,
                dag_id="d",
                task_id=t.task_id,
                group_id=t.group_id,
                module=t.module,
                arch_version=1,
                status="SCHEDULED",
                node_json={},
            )
        )

    summary = await env.allocator.execute_wave(MID, wave, tasks, "main")

    assert summary.succeeded_task_ids == ["t0", "t1", "t2"] and summary.failed_task_ids == []
    packets = env.launcher.packets_for("implement")
    assert len(packets) == 3 and len({p.packet_id for p in packets}) == 3
    assert all(p.agent_role == "implementer" for p in packets)
    assert {str(workdir_of(p)) for p in packets} == {r.worktree_path for r in summary.results}
    t0 = next(p for p in packets if p.task_id == "t0")
    assert t0.allowed_write_scopes == ["backend/catalog/m0.py", "tests/unit", "tests/integration"]
    by_task = {r.task_id: r for r in summary.results}
    assert by_task["t0"].changed_paths == ["backend/catalog/m0.py", "tests/unit/test_m0.py"]
    for result in by_task.values():
        log = await git("log", "--format=%H", result.branch_name, cwd=env.repo)
        head = log.split()[0]
        assert head == result.commit_sha
    assert by_task["t2"].commit_sha == by_task["t2"].base_commit  # nothing to commit
    assert (await git("rev-parse", "main", cwd=env.repo)).strip() == by_task["t0"].base_commit
    shown = await git(
        "show", "--name-only", "--format=", by_task["t0"].commit_sha or "", cwd=env.repo
    )
    assert shown.split() == ["backend/catalog/m0.py", "tests/unit/test_m0.py"]
    rows = (await session.scalars(select(MissionTaskRow))).all()
    assert {r.status for r in rows} == {"COMPLETED"}
    stored = await env.allocator.list_results(MID)
    assert sorted(r.task_id for r in stored) == ["t0", "t1", "t2"]


async def test_out_of_scope_and_baseline_edits_are_rejected_and_rolled_back(
    session: AsyncSession, tmp_path: Path
) -> None:
    plans = {
        "good": {"backend/catalog/good.py": "ok\n"},
        "wander": {"backend/catalog/wander.py": "ok\n", "backend/payments/steal.py": "no\n"},
        "tamper": {"tests/baseline/test_a.py": "weakened\n"},
        "delete": lambda p: (workdir_of(p) / "tests/baseline/test_a.py").unlink() or dict(DONE),
    }
    env = await make_env(session, tmp_path, plans)
    tasks = {
        "good": node("good", paths=["backend/catalog/good.py"]),
        "wander": node("wander", paths=["backend/catalog/wander.py"]),
        "tamper": node("tamper", paths=["backend/catalog/tamper.py"]),
        "delete": node("delete", paths=["backend/catalog/delete.py"]),
    }
    wave = ExecutionWave(wave_index=1, task_ids=list(tasks))

    summary = await env.allocator.execute_wave(MID, wave, tasks, "main")

    assert summary.succeeded_task_ids == ["good"]
    assert summary.failed_task_ids == ["wander", "tamper", "delete"]
    by_task = {r.task_id: r for r in summary.results}
    assert by_task["wander"].violations == ["OUT_OF_SCOPE backend/payments/steal.py"]
    assert by_task["tamper"].violations == ["BASELINE_TAMPER tests/baseline/test_a.py"]
    assert by_task["delete"].violations == ["BASELINE_TAMPER tests/baseline/test_a.py"]
    assert len(summary.opened_issue_ids) == 3
    issues = await IssueHubRepository(session).list_issues(MID)
    scope = [i for i in issues if i.issue_type is IssueType.IMPLEMENTATION_DEFECT]
    assert {i.affected_task_id for i in scope} == {"wander", "tamper", "delete"}
    assert all(i.severity.value == "MANDATORY" for i in scope)
    listing = worktree_paths(await git("worktree", "list", "--porcelain", cwd=env.repo))
    assert len(listing) == 2  # main + the accepted worker
    branches = (
        await git("branch", "--list", "wt/*", "--format=%(refname:short)", cwd=env.repo)
    ).split()
    assert branches == [f"wt/{MID}/good"]
    assert (env.repo / "tests/baseline/test_a.py").read_text() == "A\n"


async def test_stale_architecture_is_fenced_before_and_during_a_wave(
    session: AsyncSession, tmp_path: Path
) -> None:
    holder: dict[str, Any] = {}

    async def bump(packet: Any) -> dict[str, Any]:
        write(packet, {"backend/catalog/m0.py": "x\n"})
        spec = ArchitectureSpec.model_validate(spec_payload(("catalog", "payments", "refunds")))
        await ArchitectAuthorityService(session, holder["launcher"]).lock_version(
            MID, spec, ArchitectureReviewVerdict(verdict="PASS"), "run-2"
        )
        return dict(DONE)

    env = await make_env(session, tmp_path, {"t0": bump, "t1": {"backend/catalog/m1.py": "x\n"}})
    holder["launcher"] = env.launcher
    tasks = {
        "t0": node("t0", paths=["backend/catalog/m0.py"]),
        "t1": node("t1", paths=["backend/catalog/m1.py"]),
    }
    summary = await env.allocator.execute_wave(
        MID, ExecutionWave(wave_index=0, task_ids=["t0", "t1"]), tasks, "main"
    )
    assert {r.status for r in summary.results} == {"STALE_ARCH_VERSION"}
    assert summary.succeeded_task_ids == []
    assert len(worktree_paths(await git("worktree", "list", "--porcelain", cwd=env.repo))) == 1

    launched = len(env.launcher.packets)
    with pytest.raises(StaleArchitectureVersionError):
        await env.allocator.execute_wave(
            MID, ExecutionWave(wave_index=1, task_ids=["t0"]), tasks, "main"
        )
    assert len(env.launcher.packets) == launched
    assert not (tmp_path / "worktrees" / MID / "t0").exists()


async def test_blocked_worker_opens_a_routed_issue(session: AsyncSession, tmp_path: Path) -> None:
    def blocked(_: Any) -> dict[str, Any]:
        return {
            "status": "BLOCKED",
            "summary": "needs refunds",
            "issue_type": "ARCHITECTURE_CHANGE",
            "issue_detail": "no refund endpoint in the architecture",
        }

    def weird(_: Any) -> dict[str, Any]:
        return {"status": "BLOCKED", "summary": "?", "issue_type": "OTHER", "issue_detail": ""}

    env = await make_env(session, tmp_path, {"t0": blocked, "t1": weird})
    tasks = {"t0": node("t0"), "t1": node("t1", paths=["backend/catalog/other.py"])}
    summary = await env.allocator.execute_wave(
        MID, ExecutionWave(wave_index=0, task_ids=["t0", "t1"]), tasks, "main"
    )
    by_task = {r.task_id: r for r in summary.results}
    assert by_task["t0"].status == "BLOCKED" and by_task["t1"].status == "FAILED"
    issues = await IssueHubRepository(session).list_issues(MID)
    assert [i.issue_type for i in issues] == [IssueType.ARCHITECTURE_CHANGE]


async def test_launcher_failure_fails_one_task_without_aborting_the_wave(
    session: AsyncSession, tmp_path: Path
) -> None:
    def boom(_: Any) -> dict[str, Any]:
        raise RuntimeError("gateway down")

    env = await make_env(session, tmp_path, {"t0": boom, "t1": {"backend/catalog/m1.py": "x\n"}})
    tasks = {
        "t0": node("t0", paths=["backend/catalog/m0.py"]),
        "t1": node("t1", paths=["backend/catalog/m1.py"]),
    }
    summary = await env.allocator.execute_wave(
        MID, ExecutionWave(wave_index=0, task_ids=["t0", "t1"]), tasks, "main"
    )
    assert summary.succeeded_task_ids == ["t1"] and summary.failed_task_ids == ["t0"]


async def test_release_prunes_the_worktree_and_optionally_the_branch(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await make_env(session, tmp_path, {})
    lease = await env.allocator.allocate_worktree(MID, node("t0"), "main")
    await env.allocator.release_worktree(lease)
    listing = worktree_paths(await git("worktree", "list", "--porcelain", cwd=env.repo))
    assert listing == [str(env.repo.resolve())]
    assert not Path(lease.worktree_path).exists()
    assert await git("branch", "--list", lease.branch_name, cwd=env.repo)
    again = await env.allocator.allocate_worktree(MID, node("t1"), "main")
    await env.allocator.release_worktree(again, delete_branch=True)
    assert not (await git("branch", "--list", again.branch_name, cwd=env.repo)).strip()
    states = {r.task_id: r.status for r in (await session.scalars(select(WorktreeLeaseRow))).all()}
    assert states == {"t0": "RELEASED", "t1": "RELEASED"}


@pytest.mark.parametrize("bad", ["../x", "a b", "-rf", "x;y", "a/../b", "t.lock", ""])
async def test_unsafe_identifiers_never_reach_git(
    session: AsyncSession, tmp_path: Path, bad: str
) -> None:
    env = await make_env(session, tmp_path, {})
    with pytest.raises(ValueError):
        await env.allocator.allocate_worktree(bad, node("t0"), "main")
    good_task = node("t0")
    with pytest.raises(ValueError):
        await env.allocator.allocate_worktree(MID, good_task, "--output=x")
    assert not (tmp_path / "worktrees").exists()


async def test_unknown_task_in_wave_is_rejected(session: AsyncSession, tmp_path: Path) -> None:
    env = await make_env(session, tmp_path, {})
    with pytest.raises(ValueError, match="unknown"):
        await env.allocator.execute_wave(
            MID, ExecutionWave(wave_index=0, task_ids=["ghost"]), {}, "main"
        )


def test_implementer_manifest_is_fresh_and_scoped() -> None:
    manifest = RoleManifest.model_validate_json((AGENTS / "implementer.json").read_text())
    assert manifest.role == "implementer" and manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
    assert "tests/baseline" in manifest.system_instructions
