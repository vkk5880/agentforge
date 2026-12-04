import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts import AgentTaskPacket
from backend.contracts.issues import IssueSeverity, IssueType
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import AgentLogService, HubArtifactWrite, KnowledgeHubRepository
from backend.research_engine.research_splitter import (
    ResearchGroupNode,
    ResearchTree,
    SplitBudget,
)
from backend.research_engine.split_quality_loop import (
    ResearchSplitQualityLoop,
    SplitFixScopeError,
    VerifiedResearchTree,
)
from tests.fixtures.manifest_view import manifest_view
from tests.fixtures.research_seed import seed_charter
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

AGENTS = Path(__file__).resolve().parents[2] / "agents"
M = "m-loop"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
REPORT = "Research/Broad/verified_report.json"
PASS = {"passed": True, "defects": [], "uncovered_domains": []}


def grp(slug: str, pid: str, title: str | None = None, q: str | None = None) -> dict[str, Any]:
    return {
        "group_slug": slug,
        "title": f"Group {slug}",
        "summary": "s",
        "topics": [
            {
                "topic_slug": "main",
                "title": "Main",
                "points": [
                    {
                        "point_id": pid,
                        "group_slug": slug,
                        "topic_slug": "main",
                        "title": title or f"Investigate {slug}",
                        "question": q or f"What is the best approach for {slug}?",
                        "success_criteria": ["Cited sources"],
                    }
                ],
            }
        ],
    }


def _tree(raw: dict[str, Any]) -> Any:
    return ResearchTree.build(M, [ResearchGroupNode.model_validate(g) for g in raw["groups"]])


async def prepare(session: AsyncSession) -> None:
    await seed_charter(session, M)
    await KnowledgeHubRepository(session).write_artifact(
        M, "RESEARCH_LIBRARY", REPORT, HubArtifactWrite(content="{}"), "seed", "MASTER"
    )


def make_loop(
    session: AsyncSession, scripts: dict[str, list[dict[str, Any]]]
) -> tuple[ResearchSplitQualityLoop, ScriptedLauncher]:
    queues = {k: list(v) for k, v in scripts.items()}

    def handler(packet: AgentTaskPacket) -> dict[str, Any]:
        return queues[mode_of(packet)].pop(0)

    launcher = ScriptedLauncher(handler)
    return ResearchSplitQualityLoop(session, launcher), launcher


def test_split_verifier_manifest_is_read_only() -> None:
    data = manifest_view(AGENTS, "split-verifier")
    assert data["role"] == "split-verifier" and data["executionMode"] == "one_shot_fresh"
    assert data["contextPolicy"] == dict.fromkeys(FLAGS, False)
    assert data["allowSessionContinuation"] is False
    text = data["systemInstructions"]
    assert "strictly read-only" in text and "never edit, repair or rewrite" in text
    for field in ("passed", "defects", "uncovered_domains"):
        assert field in text


async def test_clean_tree_passes_round_zero_with_distinct_sessions(session: AsyncSession) -> None:
    await prepare(session)
    loop, launcher = make_loop(
        session, {"split": [{"groups": [grp("catalog", "CAT-001")]}], "split-verify": [PASS]}
    )
    result = await loop.run_verified_split(M, REPORT, SplitBudget())
    assert isinstance(result, VerifiedResearchTree)
    assert result.passed and result.fix_rounds_used == 0 and result.escalated_issue_id is None
    assert launcher.modes() == ["split", "split-verify"]
    assert len(set(launcher.run_ids)) == 2
    assert launcher.packets[1].agent_role == "split-verifier"
    stored = await KnowledgeHubRepository(session).read_artifact(
        M, "RESEARCH_LIBRARY", "Research/Plan/verified_tree.json"
    )
    assert stored is not None and json.loads(stored.content)["tree_id"] == result.tree.tree_id


async def test_missing_domain_triggers_scoped_fix_then_passes(session: AsyncSession) -> None:
    await prepare(session)
    first = {"groups": [grp("catalog", "CAT-001"), grp("checkout", "CHK-001")]}
    fixed = {
        "groups": [
            grp("checkout", "CHK-001", "Investigate checkout flow"),
            grp("payments", "PAY-001"),
        ]
    }
    fail = {
        "passed": False,
        "defects": [
            {"code": "MISSING_DOMAIN", "group_slug": "checkout", "detail": "Payments absent"}
        ],
        "uncovered_domains": ["Payments"],
    }
    loop, launcher = make_loop(
        session, {"split": [first], "split-verify": [fail, PASS], "split-fix": [fixed]}
    )
    result = await loop.run_verified_split(M, REPORT, SplitBudget())
    assert result.passed and result.fix_rounds_used == 1 and result.escalated_issue_id is None
    assert launcher.modes() == ["split", "split-verify", "split-fix", "split-verify"]
    assert len(set(launcher.run_ids)) == 4

    fix_packet = launcher.packets_for("split-fix")[0]
    assert fix_packet.agent_role == "research-splitter"
    assert {n.path for n in fix_packet.authorized_notes} == {"charter", "failed_section", "defects"}
    blob = " ".join(n.content for n in fix_packet.authorized_notes)
    assert "checkout" in blob and "Payments absent" in blob
    assert "CAT-001" not in blob  # unaffected verified branch is not shared
    assert [g.group_slug for g in result.tree.groups] == ["catalog", "checkout", "payments"]
    assert result.tree.groups[0].topics[0].points[0].point_id == "CAT-001"
    logs = await AgentLogService(session).list_logs(M)
    assert len(logs) >= 5


async def test_duplicate_scopes_are_caught_deterministically(session: AsyncSession) -> None:
    await prepare(session)
    q = "How should tokens be rotated safely?"
    dup = {"groups": [grp("auth", "AUTH-001", q=q), grp("session", "SES-001", q=q)]}
    fixed = {"groups": [grp("session", "SES-001", q="How are sessions invalidated on logout?")]}
    loop, launcher = make_loop(
        session, {"split": [dup], "split-verify": [PASS, PASS, PASS], "split-fix": [fixed]}
    )
    report = await loop.verify_tree_once(M, "charter", _tree(dup), SplitBudget())
    assert report.passed is False
    assert any(
        d.code == "DUPLICATE_POINT_SCOPE" and d.source == "DETERMINISTIC" for d in report.defects
    )
    result = await loop.run_verified_split(M, REPORT, SplitBudget())
    assert result.passed and result.fix_rounds_used == 1


async def test_persistent_failure_escalates_without_marking_verified(
    session: AsyncSession,
) -> None:
    await prepare(session)
    bad = {"groups": [grp("catalog", "CAT-001")]}
    fail = {
        "passed": False,
        "defects": [{"code": "DRIFT", "group_slug": "catalog", "detail": "off mission"}],
        "uncovered_domains": [],
    }
    loop, launcher = make_loop(
        session, {"split": [bad], "split-verify": [fail] * 3, "split-fix": [bad] * 2}
    )
    result = await loop.run_verified_split(M, REPORT, SplitBudget(), max_fix_rounds=2)
    assert result.passed is False and result.fix_rounds_used == 2
    assert result.escalated_issue_id
    assert launcher.modes().count("split-fix") == 2 and launcher.modes().count("split-verify") == 3
    issue = await IssueHubRepository(session).get_issue(M, result.escalated_issue_id)
    assert issue.severity is IssueSeverity.MANDATORY
    assert issue.issue_type is IssueType.PLAN_DECOMPOSITION and "off mission" in issue.description
    assert (
        await KnowledgeHubRepository(session).read_artifact(
            M, "RESEARCH_LIBRARY", "Research/Plan/verified_tree.json"
        )
        is None
    )


async def test_over_budget_candidate_is_repaired_not_crashed(session: AsyncSession) -> None:
    await prepare(session)
    big = {"groups": [grp("a", "AAA-001"), grp("b", "BBB-001"), grp("c", "CCC-001")]}
    repair = {"groups": [grp("a", "AAA-001")], "removed_group_slugs": ["b", "c"]}
    loop, launcher = make_loop(
        session, {"split": [big], "split-verify": [PASS, PASS], "split-fix": [repair]}
    )
    result = await loop.run_verified_split(M, REPORT, SplitBudget(max_groups=2))
    assert result.passed and result.fix_rounds_used == 1
    assert [g.group_slug for g in result.tree.groups] == ["a"]


async def test_fixer_cannot_touch_unaffected_groups(session: AsyncSession) -> None:
    await prepare(session)
    first = {"groups": [grp("catalog", "CAT-001"), grp("checkout", "CHK-001")]}
    fail = {
        "passed": False,
        "defects": [{"code": "X", "group_slug": "checkout", "detail": "bad"}],
        "uncovered_domains": [],
    }
    clobber = {"groups": [grp("catalog", "CAT-009")]}
    loop, _ = make_loop(session, {"split": [first], "split-verify": [fail], "split-fix": [clobber]})
    with pytest.raises(SplitFixScopeError):
        await loop.run_verified_split(M, REPORT, SplitBudget())
    with pytest.raises(ValueError):
        await loop.run_verified_split(M, REPORT, SplitBudget(), max_fix_rounds=-1)
