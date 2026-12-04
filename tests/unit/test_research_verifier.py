import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import OutputValidationError
from backend.contracts import AgentTaskPacket
from backend.contracts.issues import IssueSeverity, IssueStatus, IssueType
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import AgentLogService, KnowledgeHubRepository, SharedWatchlistService
from backend.research_engine.broad_researcher import BROAD_REPORT_PATH, BroadResearchService
from backend.research_engine.research_verifier import (
    MasterResearchReview,
    ResearchVerdict,
    ResearchVerifierService,
)
from tests.fixtures.research_seed import make_charter
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of
from tests.fixtures.static_settings import StaticSettingsReader

AGENTS = Path(__file__).resolve().parents[2] / "agents"
M = "m-verify"
BROAD = {
    "overview": "Overview",
    "major_domains": ["Catalog"],
    "sources": [{"source_uri": "https://e.org/1", "excerpt": "Fact one."}],
    "unknowns": [],
    "recommended_groups": ["catalog"],
}
READY = {"ready_for_verifier": True, "missing_areas": [], "unsupported_assumptions": []}


def build(
    session: AsyncSession,
    verdicts: list[dict[str, Any]],
    reviews: list[dict[str, Any]] | None = None,
) -> tuple[ResearchVerifierService, BroadResearchService, ScriptedLauncher]:
    queue = list(verdicts)
    review_queue = list(reviews or [])

    def handler(packet: AgentTaskPacket) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "research-master-review":
            return review_queue.pop(0) if review_queue else {**READY, "rationale": "ok"}
        if mode == "broad-verify":
            return queue.pop(0)
        return BROAD

    launcher = ScriptedLauncher(handler)
    researcher = BroadResearchService(session, launcher)
    return ResearchVerifierService(session, launcher, researcher), researcher, launcher


async def seed(researcher: BroadResearchService) -> str:
    report = await researcher.run_broad_research(M, make_charter(M))
    return report.hub_note_path


def test_verdict_values() -> None:
    assert {v.value for v in ResearchVerdict} == {"PASS", "PASS_WITH_WARNINGS", "RESEARCH_REQUIRED"}


async def test_master_review_reads_only_charter_and_report_and_does_not_mutate(
    session: AsyncSession,
) -> None:
    service, researcher, launcher = build(
        session,
        [],
        [
            {
                "ready_for_verifier": False,
                "missing_areas": ["Tax"],
                "unsupported_assumptions": ["A"],
                "rationale": "gaps",
            }
        ],
    )
    path = await seed(researcher)
    before = await KnowledgeHubRepository(session).read_artifact(M, "RESEARCH_LIBRARY", path)
    review = await service.run_master_review(M, make_charter(M), path)
    assert isinstance(review, MasterResearchReview)
    assert review.missing_areas == ["Tax"] and review.unsupported_assumptions == ["A"]
    packet = launcher.packets_for("research-master-review")[0]
    assert packet.agent_role == "master"
    assert [n.path for n in packet.authorized_notes] == [path]
    assert packet.charter_constraints == make_charter(M).constraints
    assert packet.untrusted_sources == []
    after = await KnowledgeHubRepository(session).read_artifact(M, "RESEARCH_LIBRARY", path)
    assert before is not None and after is not None and after.version == before.version


async def test_pass_on_round_one_uses_separate_fresh_sessions(session: AsyncSession) -> None:
    service, researcher, launcher = build(
        session, [{"verdict": "PASS", "warnings": [], "unresolved_topics": []}]
    )
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path)
    assert result.verdict is ResearchVerdict.PASS
    assert result.rounds_used == 1 and result.escalated_issue_id is None
    assert launcher.modes() == ["broad-research", "research-master-review", "broad-verify"]
    assert len(set(launcher.run_ids)) == 3
    verify = launcher.packets_for("broad-verify")[0]
    assert verify.agent_role == "research-verifier"
    assert [n.path for n in verify.authorized_notes] == [BROAD_REPORT_PATH]
    assert verify.charter_constraints == []
    assert "Checkout completes" in verify.objective
    stored = await KnowledgeHubRepository(session).read_artifact(
        M, "RESEARCH_LIBRARY", result.verified_report_path
    )
    assert stored is not None and json.loads(stored.content)["verdict"] == "PASS"


async def test_pass_with_warnings_persists_and_does_not_rerun_research(
    session: AsyncSession,
) -> None:
    service, researcher, launcher = build(
        session,
        [
            {
                "verdict": "PASS_WITH_WARNINGS",
                "warnings": ["Tax rules unconfirmed"],
                "unresolved_topics": [],
            }
        ],
    )
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path)
    assert result.verdict is ResearchVerdict.PASS_WITH_WARNINGS
    assert result.warnings == ["Tax rules unconfirmed"]
    assert launcher.packets_for("targeted-research") == []
    stored = await KnowledgeHubRepository(session).read_artifact(
        M, "RESEARCH_LIBRARY", result.verified_report_path
    )
    assert stored is not None and json.loads(stored.content)["warnings"] == [
        "Tax rules unconfirmed"
    ]
    watch = await SharedWatchlistService(session).list_active_entries(M)
    assert [w.warning_text for w in watch] == ["Tax rules unconfirmed"]
    logs = await AgentLogService(session).list_logs(M)
    assert any(log.output_paths == [result.verified_report_path] for log in logs)


async def test_research_required_recovers_on_round_two(session: AsyncSession) -> None:
    service, researcher, launcher = build(
        session,
        [
            {"verdict": "RESEARCH_REQUIRED", "warnings": [], "unresolved_topics": ["Tax"]},
            {"verdict": "PASS", "warnings": [], "unresolved_topics": []},
        ],
    )
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path)
    assert result.verdict is ResearchVerdict.PASS and result.rounds_used == 2
    assert launcher.modes().count("targeted-research") == 1
    assert launcher.modes().count("broad-verify") == 2
    assert "Tax" in launcher.packets_for("targeted-research")[0].objective
    latest = await KnowledgeHubRepository(session).read_artifact(M, "RESEARCH_LIBRARY", path)
    assert latest is not None and latest.version == 2


async def test_exhausted_rounds_open_mandatory_issue(session: AsyncSession) -> None:
    service, researcher, _ = build(
        session,
        [{"verdict": "RESEARCH_REQUIRED", "warnings": [], "unresolved_topics": ["Tax"]}] * 2,
    )
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path, max_rounds=2)
    assert result.verdict is ResearchVerdict.RESEARCH_REQUIRED
    assert result.rounds_used == 2 and result.escalated_issue_id
    assert result.unresolved_topics == ["Tax"]
    issue = await IssueHubRepository(session).get_issue(M, result.escalated_issue_id)
    assert issue.severity is IssueSeverity.MANDATORY and issue.issue_type is IssueType.RESEARCH_GAP
    assert issue.status is IssueStatus.OPEN


async def test_saved_role_settings_set_the_challenge_rounds(session: AsyncSession) -> None:
    service, researcher, _ = build(
        session,
        [{"verdict": "RESEARCH_REQUIRED", "warnings": [], "unresolved_topics": ["Tax"]}] * 3,
    )
    service._settings = StaticSettingsReader(max_challenge_rounds=3)
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path)
    assert result.rounds_used == 3 and result.escalated_issue_id


async def test_master_gap_triggers_research_without_verifier_run(session: AsyncSession) -> None:
    service, researcher, launcher = build(
        session,
        [{"verdict": "PASS", "warnings": [], "unresolved_topics": []}],
        [
            {
                "ready_for_verifier": False,
                "missing_areas": ["Shipping"],
                "unsupported_assumptions": [],
                "rationale": "x",
            }
        ],
    )
    path = await seed(researcher)
    result = await service.verify_broad_research(M, make_charter(M), path)
    assert result.rounds_used == 2 and result.verdict is ResearchVerdict.PASS
    assert launcher.modes().count("broad-verify") == 1
    assert "Shipping" in launcher.packets_for("targeted-research")[0].objective


async def test_invalid_inputs_and_inconsistent_verdicts(session: AsyncSession) -> None:
    service, researcher, _ = build(
        session, [{"verdict": "RESEARCH_REQUIRED", "warnings": [], "unresolved_topics": []}]
    )
    path = await seed(researcher)
    with pytest.raises(ValueError):
        await service.verify_broad_research(M, make_charter(M), path, max_rounds=0)
    with pytest.raises(OutputValidationError):
        await service.verify_broad_research(M, make_charter(M), path)
    with pytest.raises(LookupError):
        await service.run_master_review(M, make_charter(M), "Research/Broad/missing.json")
