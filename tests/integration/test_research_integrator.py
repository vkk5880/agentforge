import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AgentTaskPacket, MissionStage
from backend.contracts.issues import (
    IssueCreate,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.db.models import MissionRow
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import (
    CrossAgentRequestQueue,
    HubArtifactWrite,
    KnowledgeHubRepository,
    ResearchRequestCreate,
    SummaryNoteService,
)
from backend.mission_engine import MissionController
from backend.research_engine.integrator import (
    IntegrationOutputError,
    ResearchIntegrator,
)
from backend.research_engine.point_challenger_loop import FinalizedResearchPoint
from tests.fixtures.manifest_view import manifest_view
from tests.fixtures.research_seed import make_charter, seed_charter
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"
M = "m-integrate"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")


def finalized(pid: str, group: str, **over: Any) -> FinalizedResearchPoint:
    data: dict[str, Any] = {
        "point_id": pid,
        "group_slug": group,
        "status": "FINALIZED",
        "hub_artifact_path": f"Research/{group}/{pid}.json",
        "verifier_passed": True,
        "challenger_disposition": "NO_MATERIAL_IMPROVEMENT",
        "final_verifier_passed": True,
        "repair_rounds_used": 0,
        "escalated_issue_id": None,
    }
    data.update(over)
    return FinalizedResearchPoint.model_validate(data)


POINTS = [finalized("AUTH-001", "auth"), finalized("PAY-001", "payments")]


def integration_output(**over: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "library_index": [
            {
                "point_id": "AUTH-001",
                "hub_path": "Research/auth/AUTH-001.json",
                "evidence_pointers": ["https://e.org/a"],
            },
            {
                "point_id": "PAY-001",
                "hub_path": "Research/payments/PAY-001.json",
                "evidence_pointers": [],
            },
        ],
        "summary_notes": [
            {
                "group_slug": "auth",
                "summary": "Argon2id is preferred.",
                "evidence_point_ids": ["AUTH-001"],
            },
            {
                "group_slug": "payments",
                "summary": "Use hosted checkout.",
                "evidence_point_ids": ["PAY-001"],
            },
        ],
        "technical_decisions": "Prefer Argon2id. Open: tax handling.",
        "unresolved_limitations": ["Tax handling"],
    }
    out.update(over)
    return out


APPROVED = {"approved": True, "rework_groups": [], "rationale": "covered"}


async def setup(
    session: AsyncSession,
    integ: list[dict[str, Any]] | None = None,
    approvals: list[dict[str, Any]] | None = None,
    stage: str = "BROAD_RESEARCH",
) -> tuple[ResearchIntegrator, ScriptedLauncher, MissionController]:
    session.add(
        MissionRow(mission_id=M, title="t", raw_request="r", constraints_json=[], stage=stage)
    )
    await session.commit()
    await seed_charter(session, M)
    hub = KnowledgeHubRepository(session)
    for p in POINTS:
        await hub.write_artifact(
            M,
            "RESEARCH_LIBRARY",
            p.hub_artifact_path,
            HubArtifactWrite(content=json.dumps({"point": p.point_id})),
            "w",
            "RESEARCH_WORKER",
        )
    integ_q = list(integ if integ is not None else [integration_output()])
    approve_q = list(approvals if approvals is not None else [APPROVED])

    def handler(packet: AgentTaskPacket) -> dict[str, Any]:
        mode = mode_of(packet)
        return integ_q.pop(0) if mode == "research-integrate" else approve_q.pop(0)

    launcher = ScriptedLauncher(handler)
    controller = MissionController(session, launcher, 3)
    return ResearchIntegrator(session, launcher, controller), launcher, controller


def test_integrator_manifest_requires_three_outputs() -> None:
    data = manifest_view(AGENTS, "research-integrator")
    assert data["role"] == "research-integrator" and data["executionMode"] == "one_shot_fresh"
    assert data["contextPolicy"] == dict.fromkeys(FLAGS, False)
    assert data["allowSessionContinuation"] is False
    text = data["systemInstructions"]
    for field in ("library_index", "summary_notes", "technical_decisions"):
        assert field in text
    assert "never author the system architecture" in text


async def test_unfinalized_points_and_open_requests_reject_before_any_run(
    session: AsyncSession,
) -> None:
    integrator, launcher, controller = await setup(session)
    escalated = finalized("AUTH-001", "auth", status="ESCALATED", final_verifier_passed=False)
    result = await integrator.integrate_and_approve(M, make_charter(M), [escalated, POINTS[1]])
    assert result.status == "REWORK_REQUIRED" and result.rework_groups == ["auth"]
    assert result.package is None and launcher.packets == []

    await CrossAgentRequestQueue(session).enqueue_request(
        M, ResearchRequestCreate(finding="f", suggested_destination="Research/auth"), "a"
    )
    blocked = await integrator.integrate_and_approve(M, make_charter(M), POINTS)
    assert blocked.status == "BLOCKED_BY_ISSUES" and blocked.package is None
    assert blocked.blocking_issue_ids[0].startswith("request:") and launcher.packets == []
    assert (await controller.get_mission(M)).stage is MissionStage.BROAD_RESEARCH
    with pytest.raises(ValueError):
        await integrator.integrate_and_approve(M, make_charter(M), [])


async def test_approval_writes_three_artifacts_and_advances_stage(session: AsyncSession) -> None:
    integrator, launcher, controller = await setup(session)
    result = await integrator.integrate_and_approve(M, make_charter(M), POINTS)
    assert result.status == "APPROVED" and result.package is not None
    package = result.package
    assert package.charter_version == 2 and package.package_version == 1
    assert package.finalized_point_ids == ["AUTH-001", "PAY-001"]
    assert package.summary_notes_paths == ["Research/auth", "Research/payments"]
    assert launcher.modes() == ["research-integrate", "research-stage-review"]
    assert launcher.packets[0].agent_role == "research-integrator"
    assert launcher.packets[1].agent_role == "master"
    assert len(set(launcher.run_ids)) == 2

    hub = KnowledgeHubRepository(session)
    index = await hub.read_artifact(M, "RESEARCH_LIBRARY", package.library_index_path)
    assert index is not None and "AUTH-001" in index.content
    decisions = await hub.read_artifact(
        M, "ACCESS_CONTROL_DECISIONS", package.technical_decisions_path
    )
    assert decisions is not None and "Argon2id" in decisions.content
    notes = {n.branch_path: n for n in await SummaryNoteService(session).get_summaries(M)}
    assert "AUTH-001" in notes["Research/auth"].summary
    assert notes["Research/auth"].evidence_refs == ["Research/auth/AUTH-001.json"]
    assert (await controller.get_mission(M)).stage is MissionStage.ARCHITECTURE
    locked = await hub.read_artifact(
        M, "ACCESS_CONTROL_DECISIONS", "research/approved_package.json"
    )
    assert locked is not None and json.loads(locked.content)["package_version"] == 1


async def test_open_mandatory_issue_blocks_and_package_version_is_monotonic(
    session: AsyncSession,
) -> None:
    integrator, launcher, controller = await setup(
        session, [integration_output()] * 2, [APPROVED] * 2
    )
    issues = IssueHubRepository(session)
    issue = await issues.open_issue(
        M,
        IssueCreate(
            issue_type=IssueType.RESEARCH_GAP,
            severity=IssueSeverity.MANDATORY,
            title="gap",
            description="d",
        ),
        "a",
        "r",
        "VERIFIER",
    )
    blocked = await integrator.integrate_and_approve(M, make_charter(M), POINTS)
    assert blocked.status == "BLOCKED_BY_ISSUES" and blocked.blocking_issue_ids == [issue.issue_id]
    assert blocked.package is None and launcher.packets == []
    assert (await controller.get_mission(M)).stage is MissionStage.BROAD_RESEARCH

    await issues.transition_issue(
        M,
        issue.issue_id,
        IssueTransitionRequest(
            to_status=IssueStatus.WAIVED,
            actor_agent_id="master",
            actor_run_id="r",
            actor_role="MASTER",
            waiver_reason="out of scope",
            user_approved=True,
        ),
    )
    done = await integrator.integrate_and_approve(M, make_charter(M), POINTS)
    assert done.status == "APPROVED" and done.package is not None
    assert done.package.package_version == 1


async def test_gate_catches_issue_opened_during_integration(session: AsyncSession) -> None:
    session.add(
        MissionRow(
            mission_id=M, title="t", raw_request="r", constraints_json=[], stage="BROAD_RESEARCH"
        )
    )
    await session.commit()
    await seed_charter(session, M)
    hub = KnowledgeHubRepository(session)
    for p in POINTS:
        await hub.write_artifact(
            M,
            "RESEARCH_LIBRARY",
            p.hub_artifact_path,
            HubArtifactWrite(content="{}"),
            "w",
            "SUBMASTER",
        )
    issues = IssueHubRepository(session)

    async def handler(packet: AgentTaskPacket) -> dict[str, Any]:
        if mode_of(packet) == "research-integrate":
            return integration_output()
        await issues.open_issue(
            M,
            IssueCreate(
                issue_type=IssueType.RESEARCH_GAP,
                severity=IssueSeverity.MANDATORY,
                title="late",
                description="d",
            ),
            "a",
            "r",
            "VERIFIER",
        )
        return APPROVED

    launcher = ScriptedLauncher(handler)
    controller = MissionController(session, launcher, 3)
    result = await ResearchIntegrator(session, launcher, controller).integrate_and_approve(
        M, make_charter(M), POINTS
    )
    assert result.status == "BLOCKED_BY_ISSUES" and len(result.blocking_issue_ids) == 1
    assert (await controller.get_mission(M)).stage is MissionStage.BROAD_RESEARCH
    assert (
        await hub.read_artifact(M, "ACCESS_CONTROL_DECISIONS", "research/approved_package.json")
        is None
    )


async def test_master_gap_routes_rework_and_opens_issues(session: AsyncSession) -> None:
    rejection = {
        "approved": False,
        "rework_groups": ["payments"],
        "rationale": "no refund research",
    }
    integrator, _, controller = await setup(session, approvals=[rejection])
    result = await integrator.integrate_and_approve(M, make_charter(M), POINTS)
    assert result.status == "REWORK_REQUIRED" and result.rework_groups == ["payments"]
    assert result.package is None
    open_issues = await IssueHubRepository(session).list_issues(M)
    assert len(open_issues) == 1 and open_issues[0].severity is IssueSeverity.MANDATORY
    assert "payments" in open_issues[0].title
    assert (await controller.get_mission(M)).stage is MissionStage.BROAD_RESEARCH


async def test_malformed_integration_output_is_rejected(session: AsyncSession) -> None:
    bad = integration_output(
        summary_notes=[{"group_slug": "auth", "summary": "x", "evidence_point_ids": ["AUTH-001"]}]
    )
    integrator, _, _ = await setup(session, [bad])
    with pytest.raises(IntegrationOutputError):
        await integrator.integrate_and_approve(M, make_charter(M), POINTS)


async def test_integration_output_citing_unknown_point_is_rejected(session: AsyncSession) -> None:
    unknown = integration_output(
        summary_notes=[
            {"group_slug": "auth", "summary": "x", "evidence_point_ids": ["ZZZ-001"]},
            {"group_slug": "payments", "summary": "x", "evidence_point_ids": ["PAY-001"]},
        ]
    )
    integrator, _, _ = await setup(session, [unknown])
    with pytest.raises(IntegrationOutputError):
        await integrator.integrate_and_approve(M, make_charter(M), POINTS)
