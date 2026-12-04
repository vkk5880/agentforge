from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import RoleManifest
from backend.contracts.architecture import StaleArchitectureVersionError
from backend.contracts.issues import IssueType
from backend.issue_hub import IssueHubRepository
from backend.orchestration import (
    AdaptiveSchedulerCoordinator,
    ApprovedExecutionSchedule,
    BackendCapacityValidator,
    CapacityEnvelope,
    ProposedWaveItem,
    ScheduleProposal,
    ScheduleRejectionReport,
    SchedulingEscalationError,
)
from backend.orchestration.backend_scheduler import ExecutionScheduleRow
from tests.fixtures.m4_seed import (
    MID,
    architect_handler,
    lock_v1,
    make_dag,
    raw_task,
    seed_research,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"
ENV = CapacityEnvelope(c_api=5, c_budget=8, c_runtime=4, c_project=6)
GRANTS: dict[str, set[str]] = {}


def proposal(*waves: list[str]) -> ScheduleProposal:
    return ScheduleProposal(waves=[[ProposedWaveItem(task_id=t) for t in w] for w in waves])


def wire(*waves: list[str]) -> dict[str, Any]:
    return {
        "waves": [
            [{"task_id": t, "worker_role": "implementer", "risk": "low"} for t in w] for w in waves
        ],
        "rationale": "scripted",
    }


@given(*(st.integers(min_value=0, max_value=50) for _ in range(5)))
def test_c_max_is_the_minimum_of_all_four_ceilings(
    a: int, b: int, c: int, d: int, ready: int
) -> None:
    c_max, c_active = BackendCapacityValidator.compute_c_max(
        CapacityEnvelope(c_api=a, c_budget=b, c_runtime=c, c_project=d), ready
    )
    assert c_max == min(a, b, c, d)
    assert c_active == min(c_max, ready)


@pytest.mark.parametrize(
    ("envelope", "ready", "expected"),
    [
        ((0, 9, 9, 9), 5, (0, 0)),
        ((9, 0, 9, 9), 5, (0, 0)),
        ((3, 9, 9, 9), 0, (3, 0)),
        ((5, 5, 4, 5), 12, (4, 4)),
    ],
)
def test_c_max_boundaries(
    envelope: tuple[int, int, int, int], ready: int, expected: tuple[int, int]
) -> None:
    env = CapacityEnvelope(
        c_api=envelope[0], c_budget=envelope[1], c_runtime=envelope[2], c_project=envelope[3]
    )
    assert BackendCapacityValidator.compute_c_max(env, ready) == expected


def test_negative_capacity_is_invalid() -> None:
    with pytest.raises(ValueError):
        CapacityEnvelope(c_api=-1, c_budget=1, c_runtime=1, c_project=1)


def twelve_task_dag() -> Any:
    tasks = [raw_task(f"t{i}", "catalog", paths=[f"backend/catalog/m{i}.py"]) for i in range(10)]
    tasks.append(raw_task("shared-a", "payments", paths=["backend/payments"]))
    tasks.append(raw_task("shared-b", "payments", paths=["backend/payments/refunds.py"]))
    tasks.append(
        raw_task("late", "payments", paths=["backend/payments/late.py"], depends_on=["t0"])
    )
    return make_dag(tasks)


def test_oversized_conflicting_and_premature_proposal_reports_every_category() -> None:
    dag = twelve_task_dag()
    ids = [t.task_id for t in dag.tasks]
    bad = proposal([i for i in ids if i != "late"] + ["late"])
    report = BackendCapacityValidator().validate_proposal(dag, set(), bad, ENV, GRANTS)
    assert isinstance(report, ScheduleRejectionReport)
    assert report.valid is False and report.capacity_ceiling == 4
    assert ("shared-a", "shared-b") in report.conflicting_tasks
    assert report.unmet_dependencies == {"late": ["t0"]}
    kinds = {v.split()[0] for v in report.violations}
    assert {"CAPACITY_EXCEEDED", "FILE_CONFLICT", "UNMET_DEPENDENCY"} <= kinds


def test_valid_layered_proposal_is_approved_within_c_max() -> None:
    dag = make_dag(
        [
            raw_task("a", "catalog"),
            raw_task("b", "catalog"),
            raw_task("c", "payments", depends_on=["a"]),
        ]
    )
    result = BackendCapacityValidator().validate_proposal(
        dag, set(), proposal(["a", "b"], ["c"]), ENV, GRANTS
    )
    assert isinstance(result, ApprovedExecutionSchedule)
    assert result.c_max == 4 and [w.task_ids for w in result.waves] == [["a", "b"], ["c"]]
    assert result.arch_version == 1 and result.mission_id == MID


def test_completed_dependencies_count_and_completed_tasks_are_excluded() -> None:
    dag = make_dag([raw_task("a", "catalog"), raw_task("c", "payments", depends_on=["a"])])
    validator = BackendCapacityValidator()
    ok = validator.validate_proposal(dag, {"a"}, proposal(["c"]), ENV, GRANTS)
    assert isinstance(ok, ApprovedExecutionSchedule)
    again = validator.validate_proposal(dag, {"a"}, proposal(["a"], ["c"]), ENV, GRANTS)
    assert isinstance(again, ScheduleRejectionReport)
    assert any(v.startswith("ALREADY_COMPLETED_TASK a") for v in again.violations)


def test_omitted_unknown_duplicate_and_same_wave_dependency_are_rejected() -> None:
    dag = make_dag(
        [raw_task("a", "catalog"), raw_task("b", "payments", depends_on=["a"]), raw_task("z", "x")]
    )
    result = BackendCapacityValidator().validate_proposal(
        dag, set(), proposal(["a", "b"], ["ghost", "a"]), ENV, GRANTS
    )
    assert isinstance(result, ScheduleRejectionReport)
    text = " | ".join(result.violations)
    for needle in (
        "OMITTED_TASK z",
        "UNKNOWN_TASK ghost",
        "DUPLICATE_TASK a",
        "UNMET_DEPENDENCY b",
    ):
        assert needle in text


def test_zero_capacity_rejects_everything() -> None:
    dag = make_dag([raw_task("a", "catalog")])
    zero = CapacityEnvelope(c_api=0, c_budget=3, c_runtime=3, c_project=3)
    result = BackendCapacityValidator().validate_proposal(dag, set(), proposal(["a"]), zero, GRANTS)
    assert isinstance(result, ScheduleRejectionReport) and result.capacity_ceiling == 0


def test_unauthorized_read_scopes_are_rejected() -> None:
    dag = make_dag(
        [
            raw_task("a", "catalog", read_scopes=["Research/Catalog"]),
            raw_task("b", "payments", read_scopes=["Research/Payments/Gateway"]),
        ]
    )
    grants = {"a": {"Research/Catalog"}, "b": {"Research/Payments"}}
    ok = BackendCapacityValidator().validate_proposal(dag, set(), proposal(["a", "b"]), ENV, grants)
    assert isinstance(ok, ApprovedExecutionSchedule)
    denied = BackendCapacityValidator().validate_proposal(
        dag, set(), proposal(["a", "b"]), ENV, {"a": {"Research/Catalog"}}
    )
    assert isinstance(denied, ScheduleRejectionReport)
    assert denied.violations == [
        "UNAUTHORIZED_READ_SCOPE b lacks a grant for Research/Payments/Gateway"
    ]


async def make_coordinator(
    session: AsyncSession, handler: Any
) -> tuple[ScriptedLauncher, AdaptiveSchedulerCoordinator]:
    await seed_research(session)
    launcher = ScriptedLauncher(handler)
    await lock_v1(session, launcher)
    return launcher, AdaptiveSchedulerCoordinator(session, launcher)


def scheduler_handler(*answers: dict[str, Any]) -> Any:
    base = architect_handler()
    queue = list(answers)

    def handle(packet: Any) -> dict[str, Any]:
        if mode_of(packet) == "schedule-propose":
            return queue.pop(0) if len(queue) > 1 else queue[0]
        return base(packet)

    return handle


async def test_rejection_feeds_a_brand_new_session_until_the_proposal_is_valid(
    session: AsyncSession,
) -> None:
    dag = twelve_task_dag()
    ids = [t.task_id for t in dag.tasks]
    good = wire(
        ["t0", "t1", "t2", "t3"],
        ["t4", "t5", "t6", "t7"],
        ["t8", "t9", "shared-a"],
        ["late", "shared-b"],
    )
    launcher, coordinator = await make_coordinator(session, scheduler_handler(wire(ids), good))
    schedule = await coordinator.build_approved_schedule(dag, set(), ENV, GRANTS)

    assert [w.task_ids for w in schedule.waves][-1] == ["late", "shared-b"]
    packets = launcher.packets_for("schedule-propose")
    assert len(packets) == 2
    assert packets[0].packet_id != packets[1].packet_id
    assert "rejection_report" not in {n.path for n in packets[0].authorized_notes}
    assert "rejection_report" in {n.path for n in packets[1].authorized_notes}
    assert all(p.allowed_write_scopes == [] and p.agent_role == "ai-scheduler" for p in packets)
    row = (await session.scalars(select(ExecutionScheduleRow))).one()
    assert (row.schedule_id, row.c_max, row.arch_version) == (schedule.schedule_id, 4, 1)


async def test_exhausted_attempts_escalate_without_losing_tasks(session: AsyncSession) -> None:
    dag = make_dag([raw_task("a", "catalog"), raw_task("b", "payments")])
    launcher, coordinator = await make_coordinator(session, scheduler_handler(wire(["a"])))
    with pytest.raises(SchedulingEscalationError) as err:
        await coordinator.build_approved_schedule(dag, set(), ENV, GRANTS, max_attempts=2)
    assert len(launcher.packets_for("schedule-propose")) == 2
    assert any(v.startswith("OMITTED_TASK b") for v in err.value.report.violations)
    issue = await IssueHubRepository(session).get_issue(MID, err.value.issue_id)
    assert issue.issue_type is IssueType.SCHEDULING_ESCALATION
    assert "OMITTED_TASK b" in issue.description
    assert (await session.scalars(select(ExecutionScheduleRow))).all() == []


async def test_malformed_proposals_count_as_rejections(session: AsyncSession) -> None:
    dag = make_dag([raw_task("a", "catalog")])
    launcher, coordinator = await make_coordinator(
        session, scheduler_handler({"waves": [], "rationale": "none"}, wire(["a"]))
    )
    schedule = await coordinator.build_approved_schedule(dag, set(), ENV, GRANTS)
    assert schedule.waves[0].task_ids == ["a"]
    assert len(launcher.packets_for("schedule-propose")) == 2


async def test_stale_architecture_blocks_scheduling_and_nothing_pending_needs_no_ai(
    session: AsyncSession,
) -> None:
    dag = make_dag([raw_task("a", "catalog")])
    launcher, coordinator = await make_coordinator(session, scheduler_handler(wire(["a"])))
    stale = make_dag([raw_task("a", "catalog")], arch_version=3)
    with pytest.raises(StaleArchitectureVersionError):
        await coordinator.build_approved_schedule(stale, set(), ENV, GRANTS)
    assert launcher.packets_for("schedule-propose") == []
    done = await coordinator.build_approved_schedule(dag, {"a"}, ENV, GRANTS)
    assert done.waves == [] and launcher.packets_for("schedule-propose") == []
    with pytest.raises(ValueError):
        await coordinator.build_approved_schedule(dag, set(), ENV, GRANTS, max_attempts=0)


def test_scheduler_manifest_validates() -> None:
    manifest = RoleManifest.model_validate_json((AGENTS / "ai-scheduler.json").read_text())
    assert manifest.role == "ai-scheduler" and manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
