import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import RoleManifest
from backend.contracts.issues import IssueCreate, IssueStatus, IssueTransitionRequest, IssueType
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from backend.orchestration import (
    CyclicDependencyError,
    ImplementationTaskNode,
    TaskDAGBuilder,
    TaskDependencyGraph,
    TaskSplitEscalationError,
)
from backend.orchestration.dependency_graph import DuplicateTaskError
from tests.fixtures.m4_seed import (
    MID,
    PASS_REPORT,
    architect_handler,
    lock_v1,
    raw_task,
    seed_research,
    verified_plan,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"


def node(task_id: str, **kw: Any) -> ImplementationTaskNode:
    return ImplementationTaskNode.model_validate({**raw_task(task_id, **kw), "arch_version": 1})


def test_cycles_and_dangling_dependencies_are_rejected() -> None:
    graph = TaskDependencyGraph()
    with pytest.raises(CyclicDependencyError):
        graph.validate_and_compute_metrics(
            [node("a", depends_on=["b"]), node("b", depends_on=["a"])]
        )
    with pytest.raises(CyclicDependencyError):
        graph.validate_and_compute_metrics(
            [
                node("a", depends_on=["c"]),
                node("b", depends_on=["a"]),
                node("c", depends_on=["b"]),
                node("d"),
            ]
        )
    with pytest.raises(CyclicDependencyError, match="unknown"):
        graph.validate_and_compute_metrics([node("a", depends_on=["ghost"])])
    with pytest.raises(CyclicDependencyError, match="itself"):
        graph.validate_and_compute_metrics([node("a", depends_on=["a"])])
    with pytest.raises(DuplicateTaskError):
        graph.validate_and_compute_metrics([node("a"), node("a")])


def test_metrics_for_a_diamond() -> None:
    metrics = TaskDependencyGraph.validate_and_compute_metrics(
        [
            node("a", minutes=10),
            node("b", depends_on=["a"], minutes=50),
            node("c", depends_on=["a"], minutes=20),
            node("d", depends_on=["b", "c"], minutes=5),
        ]
    )
    assert metrics.topological_order == ["a", "b", "c", "d"]
    assert metrics.parallel_tiers == [["a"], ["b", "c"], ["d"]]
    assert metrics.critical_path_task_ids == ["a", "b", "d"]
    assert metrics.critical_path_minutes == 65
    assert metrics.file_conflict_pairs == []


def test_empty_graph_has_empty_metrics() -> None:
    metrics = TaskDependencyGraph.validate_and_compute_metrics([])
    assert metrics.topological_order == [] and metrics.critical_path_minutes == 0


@st.composite
def acyclic_tasks(draw: st.DrawFn) -> list[ImplementationTaskNode]:
    count = draw(st.integers(min_value=1, max_value=12))
    nodes: list[ImplementationTaskNode] = []
    for i in range(count):
        deps = (
            draw(st.sets(st.integers(min_value=0, max_value=max(i - 1, 0)), max_size=4))
            if i
            else set()
        )
        nodes.append(
            node(
                f"t{i}",
                depends_on=[f"t{d}" for d in deps if d < i],
                minutes=draw(st.integers(min_value=1, max_value=120)),
            )
        )
    shuffled = draw(st.permutations(nodes))
    return list(shuffled)


@given(acyclic_tasks())
@settings(max_examples=60, deadline=None)
def test_topological_order_and_critical_path_hold_for_any_acyclic_graph(
    nodes: list[ImplementationTaskNode],
) -> None:
    metrics = TaskDependencyGraph.validate_and_compute_metrics(nodes)
    position = {t: i for i, t in enumerate(metrics.topological_order)}
    assert sorted(position) == sorted(n.task_id for n in nodes)
    for n in nodes:
        assert all(position[d] < position[n.task_id] for d in n.depends_on)
    by_id = {n.task_id: n for n in nodes}
    memo: dict[str, int] = {}

    def longest(t: str) -> int:
        if t not in memo:
            memo[t] = by_id[t].estimated_minutes + max(
                (longest(d) for d in by_id[t].depends_on), default=0
            )
        return memo[t]

    assert metrics.critical_path_minutes == max(longest(t) for t in by_id)
    path = metrics.critical_path_task_ids
    assert sum(by_id[t].estimated_minutes for t in path) == metrics.critical_path_minutes
    assert all(path[i] in by_id[path[i + 1]].depends_on for i in range(len(path) - 1))
    tier_of = {t: i for i, tier in enumerate(metrics.parallel_tiers) for t in tier}
    assert all(tier_of[d] < tier_of[n.task_id] for n in nodes for d in n.depends_on)


def test_overlapping_paths_without_ordering_are_conflicts() -> None:
    nodes = [
        node("api", paths=["/backend/payments/"]),
        node("refund", paths=["/backend/payments/refunds.py"]),
        node("other", paths=["backend/catalog"]),
        node("globbed", paths=["backend/catalog/*.py"]),
    ]
    metrics = TaskDependencyGraph.validate_and_compute_metrics(nodes)
    assert metrics.file_conflict_pairs == [("api", "refund"), ("globbed", "other")]
    ordered = [nodes[0], node("refund", paths=["/backend/payments/refunds.py"], depends_on=["api"])]
    assert TaskDependencyGraph.validate_and_compute_metrics(ordered).file_conflict_pairs == []


def test_unsafe_paths_are_rejected_by_the_node_contract() -> None:
    for bad in (["../etc"], ["a/../../b"], ["*.py"], [""]):
        with pytest.raises(ValueError):
            node("x", paths=bad)
    with pytest.raises(ValueError):
        node("bad id!")


# --- builder ------------------------------------------------------------------------------


def split_handler(
    splits: list[list[dict[str, Any]]],
    verifies: list[dict[str, Any]] | None = None,
    fixes: list[list[dict[str, Any]]] | None = None,
    recurse: list[dict[str, Any]] | None = None,
) -> Any:
    base = architect_handler()
    counters = {"fix": 0, "verify": 0}
    verifies = verifies or [PASS_REPORT]

    def handle(packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "task-split":
            return {"tasks": splits[0]}
        if mode == "task-recurse":
            return {"tasks": recurse or []}
        if mode == "task-split-fix":
            assert fixes is not None
            out = fixes[min(counters["fix"], len(fixes) - 1)]
            counters["fix"] += 1
            return {"tasks": out}
        if mode == "task-verify":
            out2 = verifies[min(counters["verify"], len(verifies) - 1)]
            counters["verify"] += 1
            return out2
        return base(packet)

    return handle


async def build(
    session: AsyncSession, handler: Any, **kwargs: Any
) -> tuple[ScriptedLauncher, Any, Any]:
    await seed_research(session)
    launcher = ScriptedLauncher(handler)
    lock = await lock_v1(session, launcher)
    plan = await verified_plan(session, MID, lock)
    result = await TaskDAGBuilder(session, launcher).split_and_verify_dag(MID, plan, **kwargs)
    return launcher, lock, result


GOOD = [
    raw_task("cat-1", "catalog"),
    raw_task("pay-1", "payments"),
    raw_task("pay-2", "payments", depends_on=["pay-1"]),
]


async def test_clean_split_yields_a_verified_dag_stamped_with_the_architecture_version(
    session: AsyncSession,
) -> None:
    launcher, lock, dag = await build(session, split_handler([GOOD]))
    assert launcher.modes()[2:] == ["task-split", "task-verify"]
    assert dag.arch_version == 1 and dag.groups == ["catalog", "payments"]
    assert {t.arch_version for t in dag.tasks} == {1}
    assert dag.metrics.topological_order[0] in {"cat-1", "pay-1"}
    assert dag.verifier_verdict.passed
    rows = (await session.scalars(select(MissionTaskRow))).all()
    assert {(r.task_id, r.status, r.arch_version) for r in rows} == {
        ("cat-1", "PENDING", 1),
        ("pay-1", "PENDING", 1),
        ("pay-2", "PENDING", 1),
    }


async def test_oversized_task_is_recursively_split_and_dependents_rewired(
    session: AsyncSession,
) -> None:
    big = [
        raw_task("pay-1", "payments", paths=["backend/payments"], minutes=240),
        raw_task("pay-2", "payments", paths=["backend/payments/refunds.py"], depends_on=["pay-1"]),
        raw_task("cat-1", "catalog"),
    ]
    subs = [
        raw_task("pay-1a", "payments", paths=["backend/payments/models.py"], minutes=60),
        raw_task(
            "pay-1b",
            "payments",
            paths=["backend/payments/service.py"],
            depends_on=["pay-1a"],
            minutes=60,
        ),
    ]
    launcher, _, dag = await build(session, split_handler([big], recurse=subs))
    assert launcher.modes()[2:] == ["task-split", "task-recurse", "task-verify"]
    by_id = {t.task_id: t for t in dag.tasks}
    assert "pay-1" not in by_id
    assert by_id["pay-2"].depends_on == ["pay-1b"]
    assert by_id["pay-1b"].depends_on == ["pay-1a"]
    assert all(t.estimated_minutes <= 90 for t in dag.tasks)
    recurse_packet = launcher.packets_for("task-recurse")[0]
    assert {n.path for n in recurse_packet.authorized_notes} == {"charter", "oversized_task"}


async def test_invalid_subtasks_leave_the_task_for_the_fix_loop(session: AsyncSession) -> None:
    big = [raw_task("cat-1", "catalog", minutes=240), raw_task("pay-1", "payments")]
    fixed = [raw_task("cat-1", "catalog", minutes=60)]
    bad_subs = [raw_task("x", "catalog", paths=["backend/elsewhere"], minutes=10)]
    launcher, _, dag = await build(
        session, split_handler([big], verifies=[PASS_REPORT], fixes=[fixed], recurse=bad_subs)
    )
    assert "task-split-fix" in launcher.modes()
    assert {t.task_id for t in dag.tasks} == {"cat-1", "pay-1"}


async def test_overlap_and_missing_module_are_fixed_by_a_scoped_fresh_session(
    session: AsyncSession,
) -> None:
    bad = [
        raw_task("cat-1", "catalog", paths=["backend/shared"]),
        raw_task("cat-2", "catalog", paths=["backend/shared/util.py"]),
    ]
    fixed = [
        raw_task("cat-1", "catalog", paths=["backend/catalog/a.py"]),
        raw_task("cat-2", "catalog", paths=["backend/catalog/b.py"]),
        raw_task("pay-1", "payments"),
    ]
    launcher, _, dag = await build(session, split_handler([bad], fixes=[fixed]))
    assert launcher.modes()[2:] == ["task-split", "task-verify", "task-split-fix", "task-verify"]
    fix = launcher.packets_for("task-split-fix")[0]
    assert {n.path for n in fix.authorized_notes} == {
        "charter",
        "failed_subtree",
        "defects",
        "external_task_ids",
    }
    defects = json.loads(next(n for n in fix.authorized_notes if n.path == "defects").content)
    assert {d["code"] for d in defects} == {"FILE_CONFLICT", "UNCOVERED_MODULE"}
    assert {t.arch_version for t in dag.tasks} == {1} and len(dag.tasks) == 3
    assert dag.metrics.file_conflict_pairs == []


async def test_ai_verifier_defect_triggers_a_fix_for_its_group_only(session: AsyncSession) -> None:
    ai_fail = {
        "passed": False,
        "defects": [{"code": "WEAK_CRITERIA", "group_slug": "payments", "detail": "vague"}],
        "uncovered_domains": [],
    }
    fixed = [
        raw_task("pay-1", "payments", acceptance_criteria=["refund returns 200"]),
        raw_task("pay-2", "payments", depends_on=["pay-1"]),
    ]
    launcher, _, dag = await build(
        session, split_handler([GOOD], verifies=[ai_fail, PASS_REPORT], fixes=[fixed])
    )
    fix = launcher.packets_for("task-split-fix")[0]
    subtree = json.loads(
        next(n for n in fix.authorized_notes if n.path == "failed_subtree").content
    )
    assert {t["task_id"] for t in subtree} == {"pay-1", "pay-2"}
    ext = next(n for n in fix.authorized_notes if n.path == "external_task_ids")
    assert ext.content == "cat-1"
    assert {t.task_id for t in dag.tasks} == {"cat-1", "pay-1", "pay-2"}


async def test_fixer_outside_the_failed_scope_is_rejected(session: AsyncSession) -> None:
    from backend.orchestration import TaskSplitScopeError

    ai_fail = {
        "passed": False,
        "defects": [{"code": "WEAK", "group_slug": "payments", "detail": "vague"}],
        "uncovered_domains": [],
    }
    sneaky = [
        raw_task("pay-1", "payments"),
        raw_task("pay-2", "payments"),
        raw_task("x", "catalog"),
    ]
    with pytest.raises(TaskSplitScopeError):
        await build(session, split_handler([GOOD], verifies=[ai_fail], fixes=[sneaky]))


async def test_baseline_ownership_requires_an_approved_test_change_issue(
    session: AsyncSession,
) -> None:
    owned = [
        raw_task("cat-1", "catalog", paths=["tests/baseline/test_x.py"]),
        raw_task("pay-1", "payments"),
    ]
    fixed = [raw_task("cat-1", "catalog")]
    launcher, _, _ = await build(session, split_handler([owned], fixes=[fixed]))
    defects = json.loads(
        next(
            n
            for n in launcher.packets_for("task-split-fix")[0].authorized_notes
            if n.path == "defects"
        ).content
    )
    assert [d["code"] for d in defects] == ["BASELINE_OWNERSHIP"]


async def resolved_test_change(session: AsyncSession) -> str:
    repo = IssueHubRepository(session)
    issue = await repo.open_issue(
        MID,
        IssueCreate(issue_type=IssueType.TEST_CHANGE, title="update", description="needs update"),
        "dev",
        "run-dev",
        "IMPLEMENTATION_WORKER",
    )
    steps = [
        (IssueStatus.TRIAGED, "master", "MASTER"),
        (IssueStatus.ASSIGNED, "master", "MASTER"),
        (IssueStatus.IN_PROGRESS, "fixer", "IMPLEMENTATION_WORKER"),
        (IssueStatus.FIXED, "fixer", "IMPLEMENTATION_WORKER"),
        (IssueStatus.VERIFYING, "reviewer", "VERIFIER"),
        (IssueStatus.RESOLVED, "reviewer", "VERIFIER"),
    ]
    for status, actor, role in steps:
        await repo.transition_issue(
            MID,
            issue.issue_id,
            IssueTransitionRequest(
                to_status=status,
                actor_agent_id=actor,
                actor_run_id=f"run-{actor}",
                actor_role=role,
                assigned_role="implementer" if status is IssueStatus.ASSIGNED else None,
            ),
        )
    return issue.issue_id


async def test_approved_test_change_permits_baseline_ownership(session: AsyncSession) -> None:
    await seed_research(session)
    issue_id = await resolved_test_change(session)
    tasks = [
        raw_task(
            "cat-1",
            "catalog",
            paths=["tests/baseline/test_x.py"],
            test_change_issue_id=issue_id,
        ),
        raw_task("pay-1", "payments"),
    ]
    launcher = ScriptedLauncher(split_handler([tasks]))
    lock = await lock_v1(session, launcher)
    dag = await TaskDAGBuilder(session, launcher).split_and_verify_dag(
        MID, await verified_plan(session, MID, lock)
    )
    assert any("tests/baseline" in p for t in dag.tasks for p in t.owned_paths)


async def test_exhausted_retries_escalate_and_never_emit_a_dag(session: AsyncSession) -> None:
    cyc = [
        raw_task("cat-1", "catalog", depends_on=["pay-1"]),
        raw_task("pay-1", "payments", depends_on=["cat-1"]),
    ]
    await seed_research(session)
    launcher = ScriptedLauncher(split_handler([cyc], fixes=[cyc]))
    lock = await lock_v1(session, launcher)
    plan = await verified_plan(session, MID, lock)
    with pytest.raises(TaskSplitEscalationError) as err:
        await TaskDAGBuilder(session, launcher).split_and_verify_dag(MID, plan, max_split_retries=2)
    assert len(launcher.packets_for("task-split-fix")) == 2
    issue = await IssueHubRepository(session).get_issue(MID, err.value.issue_id)
    assert issue.issue_type is IssueType.PLANNING_ESCALATION
    assert (await session.scalars(select(MissionTaskRow))).all() == []


async def test_unverified_plan_and_stale_version_are_refused(session: AsyncSession) -> None:
    from backend.contracts.architecture import StaleArchitectureVersionError

    await seed_research(session)
    launcher = ScriptedLauncher(split_handler([GOOD]))
    lock = await lock_v1(session, launcher)
    plan = await verified_plan(session, MID, lock)
    builder = TaskDAGBuilder(session, launcher)
    with pytest.raises(ValueError, match="VERIFIED"):
        await builder.split_and_verify_dag(MID, plan.model_copy(update={"status": "ESCALATED"}))
    with pytest.raises(StaleArchitectureVersionError):
        await builder.split_and_verify_dag(MID, plan.model_copy(update={"arch_version": 2}))


async def test_new_dag_supersedes_the_previous_one(session: AsyncSession) -> None:
    launcher, lock, first = await build(session, split_handler([GOOD]))
    builder = TaskDAGBuilder(session, launcher)
    second = await builder.split_and_verify_dag(MID, await verified_plan(session, MID, lock))
    statuses = {(r.dag_id, r.status) for r in (await session.scalars(select(MissionTaskRow))).all()}
    assert statuses == {(first.dag_id, "SUPERSEDED"), (second.dag_id, "PENDING")}
    assert [t.task_id for t in await builder.load_latest_dag(MID)] == [
        t.task_id for t in second.tasks
    ]


def test_task_splitter_manifest_validates() -> None:
    manifest = RoleManifest.model_validate_json((AGENTS / "task-splitter.json").read_text())
    assert manifest.role == "task-splitter" and manifest.allow_session_continuation is False
    text = manifest.system_instructions
    for field in ("task_id", "group_id", "owned_paths", "read_scopes", "depends_on"):
        assert field in text
    assert "estimated_minutes" in text and "acceptance_criteria" in text
