import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import RoleManifest
from backend.contracts.issues import IssueCreate, IssueType
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.orchestration import (
    ExecutionWave,
    ImplementationTaskNode,
    WorkerExecutionResult,
    WorktreeWorkerAllocator,
)
from backend.verification import (
    BaselineManifestStore,
    BaselineRegressionGuard,
    BaselineTamperError,
    HierarchicalQAEngine,
    MissionQAPyramidSummary,
    QALevel,
)
from backend.verification.hierarchical_qa import QAReportRow
from tests.fixtures.m4_seed import (
    MID,
    architect_handler,
    init_repo,
    lock_v1,
    raw_task,
    resolved_test_change,
    seed_research,
    workdir_of,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"
QA_ROLES = ["qa-agent", "security-agent", "group-handler", "integration-qa", "final-verifier"]
REPO_FILES = {
    "lib.py": "def value() -> int:\n    return 1\n",
    "tests/baseline/test_ok.py": "def test_ok():\n    assert True\n",
    "tests/baseline/test_known_bad.py": "def test_known_bad():\n    assert False\n",
    "tests/baseline/test_lib.py": "import lib\n\n\ndef test_lib():\n    assert lib.value() == 1\n",
}
OK = {"passed": True, "findings": []}
DONE = {"status": "DONE", "summary": "done", "issue_type": "", "issue_detail": ""}


def task_node(task_id: str, group: str, path: str) -> ImplementationTaskNode:
    return ImplementationTaskNode.model_validate(
        {**raw_task(task_id, "catalog", paths=[path], group=group), "arch_version": 1}
    )


class Pyramid:
    def __init__(self, session: AsyncSession, tmp_path: Path) -> None:
        self.session = session
        self.tmp_path = tmp_path
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.launcher = ScriptedLauncher(self._handle)
        self.repo = tmp_path / "repo"
        self.results: list[WorkerExecutionResult] = []
        self.candidate = ""
        self.manifest = BaselineRegressionGuard().snapshot_baseline(str(self.repo))

    def _handle(self, packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "implement":
            body = (
                {"lib.py": "def value() -> int:\n    return 2\n"}
                if packet.task_id == "t-lib"
                else {}
            )
            for rel, text in body.items():
                (workdir_of(packet) / rel).write_text(text, encoding="utf-8")
            if packet.task_id == "t-feat":
                (workdir_of(packet) / "feature.py").write_text("x = 1\n", encoding="utf-8")
            return dict(DONE)
        if mode.startswith("qa-"):
            return self.verdicts.get(packet.agent_role, OK)
        return architect_handler()(packet)


async def build(session: AsyncSession, tmp_path: Path, break_lib: bool = False) -> Pyramid:
    await seed_research(session)
    env = Pyramid.__new__(Pyramid)
    env.session, env.tmp_path, env.verdicts = session, tmp_path, {}
    env.launcher = ScriptedLauncher(env._handle)
    env.repo = await init_repo(tmp_path / "repo", REPO_FILES)
    await lock_v1(session, env.launcher)
    env.manifest = BaselineRegressionGuard().snapshot_baseline(str(env.repo))
    tasks = {"t-feat": task_node("t-feat", "g1", "feature.py")}
    if break_lib:
        tasks["t-lib"] = task_node("t-lib", "g2", "lib.py")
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
                node_json=t.model_dump(mode="json"),
            )
        )
    allocator = WorktreeWorkerAllocator(session, env.launcher, env.repo, tmp_path / "wt")
    summary = await allocator.execute_wave(
        MID, ExecutionWave(wave_index=0, task_ids=list(tasks)), tasks, "main"
    )
    assert summary.failed_task_ids == []
    env.results = summary.results
    env.candidate = summary.results[-1].worktree_path
    return env


def engine(env: Pyramid) -> HierarchicalQAEngine:
    return HierarchicalQAEngine(env.session, env.launcher, env.repo)


def run(env: Pyramid, candidate: str | None = None) -> Any:
    return engine(env).run_full_pyramid(
        MID, "charter-1", 1, env.results, candidate or str(env.repo), env.manifest
    )


# --- baseline guard ---------------------------------------------------------------------------


async def test_snapshot_is_deterministic_and_ignores_bytecode(
    session: AsyncSession, tmp_path: Path
) -> None:
    repo = await init_repo(tmp_path / "repo", REPO_FILES)
    guard = BaselineRegressionGuard()
    first, second = guard.snapshot_baseline(str(repo)), guard.snapshot_baseline(str(repo))
    assert first.root_hash == second.root_hash and len(first.root_hash) == 64
    assert sorted(first.file_hashes) == [
        "tests/baseline/test_known_bad.py",
        "tests/baseline/test_lib.py",
        "tests/baseline/test_ok.py",
    ]
    cache = repo / "tests/baseline/__pycache__"
    cache.mkdir()
    (cache / "x.pyc").write_bytes(b"\0")
    assert guard.snapshot_baseline(str(repo)).root_hash == first.root_hash
    (repo / "tests/baseline/test_ok.py").write_text("def test_ok():\n    assert 1\n")
    assert guard.snapshot_baseline(str(repo)).root_hash != first.root_hash


async def test_edit_delete_and_addition_are_detected(session: AsyncSession, tmp_path: Path) -> None:
    repo = await init_repo(tmp_path / "repo", REPO_FILES)
    guard = BaselineRegressionGuard(IssueHubRepository(session))
    manifest = guard.snapshot_baseline(str(repo))
    clean = await guard.verify_integrity(str(repo), manifest)
    assert clean.intact and clean.modified_files == [] and clean.authorized_by_issue_id is None

    (repo / "tests/baseline/test_ok.py").write_text("def test_ok():\n    pass\n")
    with pytest.raises(BaselineTamperError) as edit:
        await guard.verify_integrity(str(repo), manifest)
    assert edit.value.modified_files == ["tests/baseline/test_ok.py"]

    (repo / "tests/baseline/test_lib.py").unlink()
    (repo / "tests/baseline/test_new.py").write_text("def test_new():\n    pass\n")
    with pytest.raises(BaselineTamperError) as many:
        await guard.verify_integrity(str(repo), manifest)
    assert many.value.deleted_files == ["tests/baseline/test_lib.py"]
    assert "tests/baseline/test_new.py" in many.value.modified_files


async def test_only_a_resolved_test_change_issue_authorizes_a_baseline_edit(
    session: AsyncSession, tmp_path: Path
) -> None:
    repo = await init_repo(tmp_path / "repo", REPO_FILES)
    issues = IssueHubRepository(session)
    guard = BaselineRegressionGuard(issues)
    manifest = guard.snapshot_baseline(str(repo))
    (repo / "tests/baseline/test_ok.py").write_text("def test_ok():\n    assert 2\n")

    open_test_change = await issues.open_issue(
        MID,
        IssueCreate(issue_type=IssueType.TEST_CHANGE, title="t", description="d"),
        "dev",
        "run-dev",
        "IMPLEMENTATION_WORKER",
    )
    wrong_type = await issues.open_issue(
        MID,
        IssueCreate(issue_type=IssueType.MISSION_DRIFT, title="t", description="d"),
        "dev",
        "run-dev",
        "IMPLEMENTATION_WORKER",
    )
    for candidate in (open_test_change.issue_id, wrong_type.issue_id, "no-such-issue"):
        with pytest.raises(BaselineTamperError):
            await guard.verify_integrity(str(repo), manifest, candidate, MID)
    with pytest.raises(BaselineTamperError):  # approval without a mission context
        await guard.verify_integrity(str(repo), manifest, open_test_change.issue_id)

    approved = await resolved_test_change(session)
    result = await guard.verify_integrity(str(repo), manifest, approved, MID)
    assert result.intact and result.authorized_by_issue_id == approved
    assert result.modified_files == ["tests/baseline/test_ok.py"]


async def test_manifest_store_keeps_the_first_trusted_snapshot(
    session: AsyncSession, tmp_path: Path
) -> None:
    repo = await init_repo(tmp_path / "repo", REPO_FILES)
    store = BaselineManifestStore(session)
    assert await store.load(MID) is None
    first = await store.ensure(MID, str(repo))
    (repo / "tests/baseline/test_ok.py").write_text("changed\n")
    again = await store.ensure(MID, str(repo))
    assert again.root_hash == first.root_hash


# --- hierarchical QA ---------------------------------------------------------------------------


async def test_all_five_levels_run_in_fresh_sessions_and_return_structured_reports(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await build(session, tmp_path)
    before = len(env.launcher.packets)

    summary = await run(env)

    qa_packets = env.launcher.packets[before:]
    assert [p.agent_role for p in qa_packets] == QA_ROLES[:2] + QA_ROLES[2:]
    assert len({p.packet_id for p in qa_packets}) == len(qa_packets)
    assert all(p.allowed_write_scopes == [] for p in qa_packets)
    assert set(summary.level_reports) == set(QALevel)
    assert all(summary.level_reports[level] for level in QALevel)
    assert summary.charter_accepted is True and summary.opened_issue_ids == []
    dumped = summary.model_dump_json()
    assert "transcript" not in dumped and "structured_output" not in dumped
    stored = (await session.scalars(select(QAReportRow))).one()
    assert stored.charter_accepted is True
    assert (await engine(env).latest_summary(MID)) == summary
    assert isinstance(summary, MissionQAPyramidSummary)


async def test_level_one_agents_see_only_their_own_task(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await build(session, tmp_path, break_lib=True)
    before = len(env.launcher.packets)
    await run(env, candidate=str(env.repo))
    l1 = [
        p for p in env.launcher.packets[before:] if p.agent_role in {"qa-agent", "security-agent"}
    ]
    assert {p.task_id for p in l1} == {"qa-point-t-feat", "qa-point-t-lib"}
    for packet in l1:
        paths = {n.path for n in packet.authorized_notes}
        assert paths == {"acceptance_criteria", "task_diff"}
        text = " ".join(n.content for n in packet.authorized_notes)
        own = "feature.py" if "t-feat" in packet.task_id else "lib.py"
        other = "lib.py" if own == "feature.py" else "feature.py"
        assert own in text and other not in text
    group = [p for p in env.launcher.packets[before:] if p.agent_role == "group-handler"]
    assert len(group) == 2
    assert all("diff --git" not in n.content for p in group for n in p.authorized_notes)


async def test_failed_reviews_open_defect_issues(session: AsyncSession, tmp_path: Path) -> None:
    env = await build(session, tmp_path)
    env.verdicts = {
        "qa-agent": {"passed": False, "findings": ["criterion 1 is not tested"]},
        "security-agent": {"passed": False, "findings": ["unvalidated input"]},
    }
    summary = await run(env)
    assert summary.charter_accepted is False
    issues = await IssueHubRepository(session).list_issues(MID)
    types = {i.issue_type for i in issues}
    assert {IssueType.IMPLEMENTATION_DEFECT, IssueType.SECURITY_VULNERABILITY} <= types
    assert {i.issue_id for i in issues} == set(summary.opened_issue_ids)
    assert all(i.affected_task_id == "t-feat" for i in issues)


async def test_baseline_level_separates_pre_existing_from_new_failures(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await build(session, tmp_path, break_lib=True)
    by_task = {r.task_id: r for r in env.results}
    candidate = by_task["t-lib"].worktree_path

    summary = await run(env, candidate=candidate)

    comparison = summary.baseline_comparison
    assert comparison.pre_existing_failures == ["tests.baseline.test_known_bad::test_known_bad"]
    assert comparison.newly_introduced_failures == ["tests.baseline.test_lib::test_lib"]
    assert comparison.candidate_total == 3
    assert summary.charter_accepted is False
    l4 = summary.level_reports[QALevel.L4_BASELINE_REGRESSION][0]
    assert l4.passed is False and len(l4.opened_issue_ids) == 1
    issue = await IssueHubRepository(session).get_issue(MID, l4.opened_issue_ids[0])
    assert issue.issue_type is IssueType.IMPLEMENTATION_DEFECT and "test_lib" in issue.title


async def test_only_pre_existing_failures_do_not_block_acceptance(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await build(session, tmp_path)
    summary = await run(env)
    assert summary.baseline_comparison.pre_existing_failures == [
        "tests.baseline.test_known_bad::test_known_bad"
    ]
    assert summary.baseline_comparison.newly_introduced_failures == []
    assert summary.charter_accepted is True


async def test_baseline_tamper_stops_the_pyramid_before_any_reviewer_runs(
    session: AsyncSession, tmp_path: Path
) -> None:
    env = await build(session, tmp_path)
    candidate = env.results[0].worktree_path
    (Path(candidate) / "tests/baseline/test_ok.py").write_text("def test_ok():\n    pass\n")
    before = len(env.launcher.packets)
    with pytest.raises(BaselineTamperError):
        await run(env, candidate=candidate)
    assert len(env.launcher.packets) == before
    assert (await session.scalars(select(QAReportRow))).all() == []


async def test_authorized_baseline_change_proceeds(session: AsyncSession, tmp_path: Path) -> None:
    env = await build(session, tmp_path)
    candidate = Path(env.results[0].worktree_path)
    (candidate / "tests/baseline/test_ok.py").write_text("def test_ok():\n    assert 3\n")
    approved = await resolved_test_change(session)
    summary = await engine(env).run_full_pyramid(
        MID, "charter-1", 1, env.results, str(candidate), env.manifest, approved
    )
    assert summary.baseline_comparison.integrity.authorized_by_issue_id == approved


async def test_missing_task_definitions_fail_loudly(session: AsyncSession, tmp_path: Path) -> None:
    env = await build(session, tmp_path)
    rows = (await session.scalars(select(MissionTaskRow))).all()
    for row in rows:
        row.status = "SUPERSEDED"
    await session.flush()
    with pytest.raises(LookupError):
        await run(env)


@pytest.mark.parametrize("role", QA_ROLES)
def test_qa_manifests_are_fresh_and_report_only(role: str) -> None:
    path = AGENTS / f"{role}.json"
    manifest = RoleManifest.model_validate_json(path.read_text())
    assert manifest.role == role and manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
    text = manifest.system_instructions.lower()
    assert "read-only" in text and "report-only" in text and "never edit" in text
    data: dict[str, Any] = json.loads(path.read_text())
    assert "passed" in data["systemInstructions"] and "findings" in data["systemInstructions"]
