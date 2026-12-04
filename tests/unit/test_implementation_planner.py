import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import load_role_manifest
from backend.architect import ArchitectAuthorityService, ReplanDirective
from backend.contracts.architecture import (
    ArchitectureLockRecord,
    ArchitectureNotLockedError,
    StaleArchitectureVersionError,
)
from backend.contracts.issues import IssueType
from backend.issue_hub import IssueHubRepository
from backend.orchestration import ImplementationPlannerLoop, PlanFixScopeError
from backend.orchestration.implementation_planner import ImplementationPlanRow
from tests.fixtures.m4_seed import (
    MID,
    NO_IMPROVEMENT,
    PASS_REPORT,
    architect_handler,
    lock_v1,
    plan_payload,
    section_payload,
    seed_research,
)
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of
from tests.fixtures.static_settings import StaticSettingsReader

AGENTS = Path(__file__).resolve().parents[2] / "agents"


def make_handler(
    drafts: list[dict[str, Any]],
    verifies: list[dict[str, Any]],
    challenge: dict[str, Any] = NO_IMPROVEMENT,
    fixes: list[dict[str, Any]] | None = None,
    improved: dict[str, Any] | None = None,
) -> Any:
    state = {"draft": 0, "verify": 0, "fix": 0}
    base = architect_handler()

    def handle(packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "plan-draft":
            out = drafts[min(state["draft"], len(drafts) - 1)]
            state["draft"] += 1
            return out
        if mode == "plan-verify":
            out = verifies[min(state["verify"], len(verifies) - 1)]
            state["verify"] += 1
            return out
        if mode == "plan-challenge":
            return challenge
        if mode == "plan-fix":
            assert fixes is not None
            out = fixes[min(state["fix"], len(fixes) - 1)]
            state["fix"] += 1
            return out
        if mode == "plan-improve":
            assert improved is not None
            return improved
        return base(packet)

    return handle


async def setup(
    session: AsyncSession, handler: Any
) -> tuple[ScriptedLauncher, ArchitectureLockRecord]:
    await seed_research(session)
    launcher = ScriptedLauncher(handler)
    lock = await lock_v1(session, launcher)
    return launcher, lock


async def test_non_locked_record_is_refused_before_any_launch(session: AsyncSession) -> None:
    launcher, lock = await setup(session, make_handler([plan_payload()], [PASS_REPORT]))
    launched = len(launcher.packets)
    draft = lock.model_copy(update={"status": "SUPERSEDED"})
    with pytest.raises(ArchitectureNotLockedError):
        await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, draft)
    assert len(launcher.packets) == launched


async def test_stale_lock_is_refused(session: AsyncSession) -> None:
    launcher, lock = await setup(session, make_handler([plan_payload()], [PASS_REPORT]))
    stale = lock.model_copy(update={"arch_version": 7})
    with pytest.raises(StaleArchitectureVersionError):
        await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, stale)


async def test_happy_path_uses_three_fresh_roles_and_persists(session: AsyncSession) -> None:
    launcher, lock = await setup(session, make_handler([plan_payload()], [PASS_REPORT]))
    plan = await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)
    assert plan.status == "VERIFIED" and plan.attempt_count == 1 and plan.arch_version == 1
    assert launcher.modes()[2:] == ["plan-draft", "plan-verify", "plan-challenge"]
    roles = [p.agent_role for p in launcher.packets[2:]]
    assert roles == ["implementation-planner", "split-verifier", "challenger"]
    assert len({p.packet_id for p in launcher.packets}) == len(launcher.packets)
    row = (await session.scalars(select(ImplementationPlanRow))).one()
    assert (row.status, row.arch_version) == ("VERIFIED", 1)


async def test_missing_module_is_repaired_with_only_the_failed_section(
    session: AsyncSession,
) -> None:
    handler = make_handler(
        drafts=[plan_payload(("catalog",))],
        verifies=[PASS_REPORT],
        fixes=[{"sections": [section_payload("payments")]}],
    )
    launcher, lock = await setup(session, handler)
    plan = await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)

    assert plan.status == "VERIFIED" and plan.attempt_count == 2
    assert [s.module for s in plan.sections] == ["catalog", "payments"]
    fix = launcher.packets_for("plan-fix")[0]
    paths = sorted(n.path for n in fix.authorized_notes)
    assert paths == ["charter", "defects", "module_spec"]
    spec_note = next(n for n in fix.authorized_notes if n.path == "module_spec")
    assert json.loads(spec_note.content)["name"] == "payments"
    assert fix.allowed_write_scopes == []


async def test_repair_outside_failed_scope_is_rejected(session: AsyncSession) -> None:
    handler = make_handler(
        drafts=[plan_payload(("catalog",))],
        verifies=[PASS_REPORT],
        fixes=[{"sections": [section_payload("payments"), section_payload("catalog")]}],
    )
    launcher, lock = await setup(session, handler)
    with pytest.raises(PlanFixScopeError):
        await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)


async def test_ai_defect_and_boundary_breach_are_reported(session: AsyncSession) -> None:
    bad_draft = {
        "sections": [
            section_payload("catalog"),
            section_payload("payments", owned_directories=["backend/catalog"]),
        ]
    }
    ai_defect = {
        "passed": False,
        "defects": [{"code": "NO_SEAM", "group_slug": "payments", "detail": "no seam"}],
        "uncovered_domains": [],
    }
    handler = make_handler(
        [bad_draft], [ai_defect, PASS_REPORT], fixes=[{"sections": [section_payload("payments")]}]
    )
    launcher, lock = await setup(session, handler)
    plan = await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)
    assert plan.status == "VERIFIED" and plan.attempt_count == 2
    first = launcher.packets_for("plan-fix")[0]
    defects = json.loads(next(n for n in first.authorized_notes if n.path == "defects").content)
    codes = {d["code"] for d in defects["defects"]}
    assert codes == {"OUT_OF_BOUNDARY", "NO_SEAM"}


async def test_challenger_improvements_are_applied_and_recorded(session: AsyncSession) -> None:
    challenge = {
        "disposition": "IMPROVEMENT_REQUIRED",
        "better_alternatives": ["add idempotency keys to payments"],
        "overlooked_risks": ["no migration rollback step"],
        "justification": "payments writes are not idempotent",
    }
    improved = {
        "sections": [
            section_payload("catalog"),
            section_payload(
                "payments", milestones=["payments api", "idempotency keys", "migration rollback"]
            ),
        ]
    }
    handler = make_handler([plan_payload()], [PASS_REPORT], challenge, improved=improved)
    launcher, lock = await setup(session, handler)
    plan = await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)
    assert plan.challenger_improvements_applied == [
        "add idempotency keys to payments",
        "no migration rollback step",
    ]
    assert "migration rollback" in plan.sections[1].milestones
    assert launcher.modes()[2:] == [
        "plan-draft",
        "plan-verify",
        "plan-challenge",
        "plan-improve",
        "plan-verify",
    ]
    assert len(launcher.packets_for("plan-challenge")) == 1


async def test_improvement_cannot_add_modules(session: AsyncSession) -> None:
    challenge = {
        "disposition": "IMPROVEMENT_REQUIRED",
        "better_alternatives": ["add a loyalty program"],
        "overlooked_risks": [],
        "justification": "growth",
    }
    improved = {"sections": [*plan_payload()["sections"], section_payload("loyalty")]}
    launcher, lock = await setup(
        session, make_handler([plan_payload()], [PASS_REPORT], challenge, improved=improved)
    )
    with pytest.raises(PlanFixScopeError):
        await ImplementationPlannerLoop(session, launcher).generate_verified_plan(MID, lock)


async def test_replan_regenerates_only_affected_modules_under_new_version(
    session: AsyncSession,
) -> None:
    v2_modules = ("catalog", "payments", "refunds")
    v2_spec = architect_handler(v2_modules)
    replan_draft = {
        "sections": [section_payload("payments", title="Payments v2"), section_payload("refunds")]
    }
    state = {"v2": False}

    def handler(packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "plan-draft":
            return replan_draft if state["v2"] else plan_payload()
        if mode == "plan-verify":
            return PASS_REPORT
        if mode == "plan-challenge":
            return NO_IMPROVEMENT
        return (v2_spec if state["v2"] else architect_handler())(packet)

    launcher, lock = await setup(session, handler)
    planner = ImplementationPlannerLoop(session, launcher)
    first = await planner.generate_verified_plan(MID, lock)

    authority = ArchitectAuthorityService(session, launcher)
    state["v2"] = True
    from backend.contracts.architecture import ArchitectureReviewVerdict, ArchitectureSpec
    from tests.fixtures.m4_seed import spec_payload

    new_lock = await authority.lock_version(
        MID,
        ArchitectureSpec.model_validate(spec_payload(v2_modules)),
        ArchitectureReviewVerdict(verdict="PASS"),
        "run-2",
    )
    directive = ReplanDirective(
        mission_id=MID,
        from_version=1,
        to_version=2,
        affected_modules=["payments", "refunds"],
        invalidated_task_ids=[],
        requires_master_reapproval=True,
    )
    plan = await planner.generate_verified_plan(MID, new_lock, replan_directive=directive)

    assert plan.arch_version == 2 and plan.status == "VERIFIED"
    by_module = {s.module: s for s in plan.sections}
    assert set(by_module) == set(v2_modules)
    assert by_module["catalog"] == next(s for s in first.sections if s.module == "catalog")
    assert by_module["payments"].title == "Payments v2"
    drafted = launcher.packets_for("plan-draft")[-1]
    assert "['payments', 'refunds']" in drafted.objective


async def test_replan_requires_matching_directive_and_prior_plan(session: AsyncSession) -> None:
    launcher, lock = await setup(session, make_handler([plan_payload()], [PASS_REPORT]))
    directive = ReplanDirective(
        mission_id=MID,
        from_version=0,
        to_version=1,
        affected_modules=["payments"],
        invalidated_task_ids=[],
        requires_master_reapproval=True,
    )
    planner = ImplementationPlannerLoop(session, launcher)
    with pytest.raises(LookupError):
        await planner.generate_verified_plan(MID, lock, replan_directive=directive)
    wrong = directive.model_copy(update={"to_version": 3})
    with pytest.raises(ValueError, match="does not target"):
        await planner.generate_verified_plan(MID, lock, replan_directive=wrong)


async def test_exhausted_retries_escalate_with_a_mandatory_issue(session: AsyncSession) -> None:
    failing = {
        "passed": False,
        "defects": [{"code": "WEAK_GATE", "group_slug": "payments", "detail": "gate unmeasurable"}],
        "uncovered_domains": [],
    }
    handler = make_handler(
        [plan_payload()], [failing], fixes=[{"sections": [section_payload("payments")]}]
    )
    launcher, lock = await setup(session, handler)
    plan = await ImplementationPlannerLoop(session, launcher).generate_verified_plan(
        MID, lock, max_retries=2
    )
    assert plan.status == "ESCALATED" and plan.attempt_count == 2
    assert len(launcher.packets_for("plan-fix")) == 1
    issues = await IssueHubRepository(session).list_issues(MID)
    escalations = [i for i in issues if i.issue_type is IssueType.PLANNING_ESCALATION]
    assert len(escalations) == 1 and escalations[0].severity.value == "MANDATORY"
    assert (await session.scalars(select(ImplementationPlanRow))).one().status == "ESCALATED"
    assert launcher.packets_for("plan-challenge") == []


async def test_saved_role_settings_set_the_retry_limit(session: AsyncSession) -> None:
    failing = {
        "passed": False,
        "defects": [{"code": "WEAK_GATE", "group_slug": "payments", "detail": "gate unmeasurable"}],
        "uncovered_domains": [],
    }
    handler = make_handler(
        [plan_payload()], [failing], fixes=[{"sections": [section_payload("payments")]}]
    )
    launcher, lock = await setup(session, handler)
    planner = ImplementationPlannerLoop(
        session, launcher, settings_reader=StaticSettingsReader(max_retries=2)
    )
    plan = await planner.generate_verified_plan(MID, lock)
    assert plan.status == "ESCALATED" and plan.attempt_count == 2


async def test_max_retries_must_be_positive(session: AsyncSession) -> None:
    launcher, lock = await setup(session, make_handler([plan_payload()], [PASS_REPORT]))
    with pytest.raises(ValueError):
        await ImplementationPlannerLoop(session, launcher).generate_verified_plan(
            MID, lock, max_retries=0
        )


def test_planner_manifest_validates() -> None:
    manifest = load_role_manifest(AGENTS, "implementation-planner")
    assert manifest.role == "implementation-planner"
    assert manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
