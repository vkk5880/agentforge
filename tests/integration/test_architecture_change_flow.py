from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architect import (
    ArchitectAuthorityService,
    ArchitectureChangeController,
    ArchitectureChangeRejectedError,
    ArchitectureChangeRequest,
)
from backend.contracts.architecture import StaleArchitectureVersionError
from backend.contracts.issues import (
    IssueCreate,
    IssueRecord,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.db.models import MissionTaskRow
from backend.issue_hub import IssueHubRepository
from tests.fixtures.m4_seed import MID, lock_v1, seed_research, spec_payload
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

V2_MODULES = ("catalog", "payments", "refunds")


def handler(
    decision: str = "APPROVE", review: str = "PASS", research_request: str = ""
) -> Callable[[Any], dict[str, Any]]:
    def handle(packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "architecture-design":
            return spec_payload()
        if mode == "architecture-review":
            return {"verdict": "PASS", "defects": [], "notes": ""}
        if mode == "architecture-change-review":
            defects = [] if review == "PASS" else ["refund contract is incomplete"]
            return {"verdict": review, "defects": defects, "notes": ""}
        assert mode == "architecture-change"
        approved = decision == "APPROVE"
        return {
            "decision": decision,
            "rationale": "payments needs a dedicated refund endpoint",
            "updated_spec": spec_payload(V2_MODULES) if approved else {},
            "affected_modules": ["payments", "refunds"] if approved else [],
            "research_request": research_request,
        }

    return handle


async def open_issue(
    session: AsyncSession,
    issue_type: IssueType = IssueType.ARCHITECTURE_CHANGE,
    triage: bool = True,
) -> IssueRecord:
    repo = IssueHubRepository(session)
    issue = await repo.open_issue(
        MID,
        IssueCreate(
            issue_type=issue_type, title="ARCH-022 refund endpoint", description="needs refunds"
        ),
        "payments-implementer",
        "run-impl",
        "IMPLEMENTATION_WORKER",
    )
    if triage:
        issue = await repo.transition_issue(
            MID,
            issue.issue_id,
            IssueTransitionRequest(
                to_status=IssueStatus.TRIAGED,
                actor_agent_id="master",
                actor_run_id="run-master",
                actor_role="MASTER",
            ),
        )
    return issue


async def seed_task(session: AsyncSession, task_id: str, module: str, status: str) -> None:
    session.add(
        MissionTaskRow(
            mission_id=MID,
            dag_id="dag-1",
            task_id=task_id,
            group_id=module,
            module=module,
            arch_version=1,
            status=status,
            node_json={},
        )
    )
    await session.flush()


REQUEST = ArchitectureChangeRequest(
    summary="dedicated refund endpoint", affected_modules=["payments"], evidence="ARCH-022"
)


async def test_ineligible_issues_are_rejected_before_any_agent_launch(
    session: AsyncSession,
) -> None:
    await seed_research(session)
    launcher = ScriptedLauncher(handler())
    await lock_v1(session, launcher)
    launched = len(launcher.packets)
    controller = ArchitectureChangeController(session, launcher)
    wrong_type = await open_issue(session, IssueType.IMPLEMENTATION_DEFECT)
    untriaged = await open_issue(session, triage=False)
    for issue in (wrong_type, untriaged):
        with pytest.raises(ArchitectureChangeRejectedError):
            await controller.evaluate_change_issue(MID, issue.issue_id, REQUEST, "run-master")
    triaged = await open_issue(session)
    with pytest.raises(ArchitectureChangeRejectedError):
        await controller.evaluate_change_issue(MID, triaged.issue_id, REQUEST, "  ")
    assert len(launcher.packets) == launched


async def test_approved_change_bumps_version_and_fences_stale_work(session: AsyncSession) -> None:
    await seed_research(session)
    launcher = ScriptedLauncher(handler())
    await lock_v1(session, launcher)
    await seed_task(session, "pay-1", "payments", "PENDING")
    await seed_task(session, "cat-1", "catalog", "PENDING")
    await seed_task(session, "pay-done", "payments", "MERGED")
    issue = await open_issue(session)

    decision = await ArchitectureChangeController(session, launcher).evaluate_change_issue(
        MID, issue.issue_id, REQUEST, "run-master"
    )

    assert launcher.modes()[-2:] == ["architecture-change", "architecture-change-review"]
    assert decision.decision == "APPROVE"
    assert (decision.previous_arch_version, decision.new_arch_version) == (1, 2)
    directive = decision.replan_directive
    assert directive is not None
    assert (directive.from_version, directive.to_version) == (1, 2)
    assert directive.invalidated_task_ids == ["pay-1"]
    assert directive.requires_master_reapproval is True

    authority = ArchitectAuthorityService(session, launcher)
    assert [(r.arch_version, r.status) for r in await authority.list_locks(MID)] == [
        (1, "SUPERSEDED"),
        (2, "LOCKED"),
    ]
    with pytest.raises(StaleArchitectureVersionError):
        await authority.assert_version_current(MID, 1)
    statuses = {r.task_id: r.status for r in (await session.scalars(select(MissionTaskRow))).all()}
    assert statuses == {"pay-1": "INVALIDATED", "cat-1": "PENDING", "pay-done": "MERGED"}

    updated = await IssueHubRepository(session).get_issue(MID, issue.issue_id)
    assert updated.status is IssueStatus.FIXED
    assert updated.fix_artifact_refs and updated.fix_artifact_refs[0].startswith(
        "architecture_lock:"
    )


@pytest.mark.parametrize(
    ("decision", "request_text"),
    [("REJECT", ""), ("NEEDS_INVESTIGATION", "research refund provider limits")],
)
async def test_declined_change_keeps_version_one(
    session: AsyncSession, decision: str, request_text: str
) -> None:
    await seed_research(session)
    launcher = ScriptedLauncher(handler(decision, research_request=request_text))
    await lock_v1(session, launcher)
    issue = await open_issue(session)

    result = await ArchitectureChangeController(session, launcher).evaluate_change_issue(
        MID, issue.issue_id, REQUEST, "run-master"
    )

    assert result.decision == decision
    assert result.new_arch_version is None and result.replan_directive is None
    active = await ArchitectAuthorityService(session, launcher).get_active_lock(MID)
    assert active.arch_version == 1
    updated = await IssueHubRepository(session).get_issue(MID, issue.issue_id)
    assert updated.status is IssueStatus.BLOCKED
    history = await IssueHubRepository(session).list_history(MID, issue.issue_id)
    assert "refund endpoint" in history[-1].note
    assert request_text in history[-1].note


async def test_failed_independent_review_rejects_the_change(session: AsyncSession) -> None:
    await seed_research(session)
    launcher = ScriptedLauncher(handler(review="FAIL"))
    await lock_v1(session, launcher)
    issue = await open_issue(session)

    result = await ArchitectureChangeController(session, launcher).evaluate_change_issue(
        MID, issue.issue_id, REQUEST, "run-master"
    )

    assert result.decision == "REJECT" and result.new_arch_version is None
    assert "refund contract is incomplete" in result.rationale
    active = await ArchitectAuthorityService(session, launcher).get_active_lock(MID)
    assert active.arch_version == 1


async def test_unknown_affected_modules_are_rejected(session: AsyncSession) -> None:
    await seed_research(session)

    def bad(packet: Any) -> dict[str, Any]:
        if mode_of(packet) == "architecture-change":
            return {
                "decision": "APPROVE",
                "rationale": "r",
                "updated_spec": spec_payload(V2_MODULES),
                "affected_modules": ["ghost"],
                "research_request": "",
            }
        return handler()(packet)

    launcher = ScriptedLauncher(bad)
    await lock_v1(session, launcher)
    issue = await open_issue(session)
    result = await ArchitectureChangeController(session, launcher).evaluate_change_issue(
        MID, issue.issue_id, REQUEST, "run-master"
    )
    assert result.decision == "REJECT" and "ghost" in result.rationale
