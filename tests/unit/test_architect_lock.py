import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.agent_runtime import load_role_manifest
from backend.architect import (
    ArchitectAuthorityService,
    ArchitectureLockRow,
    ArchitectureReviewFailedError,
)
from backend.contracts.architecture import (
    ArchitectureAlreadyLockedError,
    ArchitectureNotLockedError,
    ArchitectureReviewVerdict,
    ArchitectureSpec,
    StaleArchitectureVersionError,
)
from backend.contracts.issues import IssueType
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import KnowledgeHubRepository, SummaryNoteService
from tests.fixtures.m4_seed import MID, architect_handler, seed_research, spec_payload
from tests.fixtures.manifest_view import manifest_view
from tests.fixtures.scripted_launcher import ScriptedLauncher

AGENTS = Path(__file__).resolve().parents[2] / "agents"


async def lock(session: AsyncSession, launcher: ScriptedLauncher) -> Any:
    return await ArchitectAuthorityService(session, launcher).create_and_lock_initial_architecture(
        MID, "charter-1", "package-1", "master-run-1"
    )


async def test_active_lock_required_before_implementation(session: AsyncSession) -> None:
    service = ArchitectAuthorityService(session, ScriptedLauncher(architect_handler()))
    with pytest.raises(ArchitectureNotLockedError):
        await service.get_active_lock(MID)
    with pytest.raises(ArchitectureNotLockedError):
        await service.assert_version_current(MID, 1)


async def test_design_and_review_are_two_distinct_fresh_runs(session: AsyncSession) -> None:
    await seed_research(session)
    launcher = ScriptedLauncher(architect_handler())
    record = await lock(session, launcher)
    assert launcher.modes() == ["architecture-design", "architecture-review"]
    assert len(set(launcher.run_ids)) == 2
    assert len({p.packet_id for p in launcher.packets}) == 2
    assert all(p.agent_role == "architect" for p in launcher.packets)
    assert all(p.allowed_write_scopes == [] for p in launcher.packets)
    review = launcher.packets_for("architecture-review")[0]
    assert "candidate_architecture" in {n.path for n in review.authorized_notes}
    assert record.arch_version == 1 and record.status == "LOCKED"


async def test_valid_lock_is_persisted_in_table_and_hub(session: AsyncSession) -> None:
    await seed_research(session)
    record = await lock(session, ScriptedLauncher(architect_handler()))
    rows = (await session.scalars(select(ArchitectureLockRow))).all()
    assert [(r.arch_version, r.status) for r in rows] == [(1, "LOCKED")]
    assert record.spec.module_names() == ["catalog", "payments"]
    with pytest.raises(Exception, match="frozen"):
        record.spec.modules[0].name = "other"
    hub = await KnowledgeHubRepository(session).read_artifact(
        MID, "ACCESS_CONTROL_DECISIONS", "architecture/lock_v1.json"
    )
    assert hub is not None and json.loads(hub.content)["lock_id"] == record.lock_id
    summaries = await SummaryNoteService(session).get_summaries(MID)
    assert any(s.branch_path == "Architecture" for s in summaries)


async def test_failed_or_inconsistent_review_blocks_lock_and_opens_issue(
    session: AsyncSession,
) -> None:
    await seed_research(session)
    verdicts: list[dict[str, Any]] = [
        {"verdict": "FAIL", "defects": ["payments lacks a refund contract"]},
        {"verdict": "PASS", "defects": ["contradiction"]},
        {"defects": []},
    ]
    for verdict in verdicts:
        service = ArchitectAuthorityService(
            session, ScriptedLauncher(architect_handler(verdict=verdict))
        )
        with pytest.raises(ArchitectureReviewFailedError) as err:
            await service.create_and_lock_initial_architecture(MID, "c", "p", "run-1")
        issue = await IssueHubRepository(session).get_issue(MID, err.value.issue_id)
        assert issue.issue_type is IssueType.ARCHITECTURE_CHANGE
        with pytest.raises(ArchitectureNotLockedError):
            await service.get_active_lock(MID)


async def test_second_initial_lock_is_refused(session: AsyncSession) -> None:
    await seed_research(session)
    await lock(session, ScriptedLauncher(architect_handler()))
    with pytest.raises(ArchitectureAlreadyLockedError):
        await lock(session, ScriptedLauncher(architect_handler()))


async def test_missing_master_run_or_research_is_rejected(session: AsyncSession) -> None:
    service = ArchitectAuthorityService(session, ScriptedLauncher(architect_handler()))
    with pytest.raises(ValueError, match="Master"):
        await service.create_and_lock_initial_architecture(MID, "c", "p", " ")
    with pytest.raises(LookupError):
        await service.create_and_lock_initial_architecture(MID, "c", "p", "run-1")


async def test_assert_version_current(session: AsyncSession) -> None:
    await seed_research(session)
    service = ArchitectAuthorityService(session, ScriptedLauncher(architect_handler()))
    record = await service.create_and_lock_initial_architecture(MID, "c", "p", "run-1")
    assert (await service.assert_version_current(MID, 1)).lock_id == record.lock_id
    with pytest.raises(StaleArchitectureVersionError):
        await service.assert_version_current(MID, 2)


async def test_lock_version_refuses_failed_review_and_supersedes_atomically(
    session: AsyncSession,
) -> None:
    await seed_research(session)
    service = ArchitectAuthorityService(session, ScriptedLauncher(architect_handler()))
    await service.create_and_lock_initial_architecture(MID, "c", "p", "run-1")
    spec = ArchitectureSpec.model_validate(spec_payload(("catalog", "payments", "refunds")))
    with pytest.raises(ValueError, match="PASS"):
        await service.lock_version(
            MID, spec, ArchitectureReviewVerdict(verdict="FAIL", defects=["x"]), "run-2"
        )
    v2 = await service.lock_version(MID, spec, ArchitectureReviewVerdict(verdict="PASS"), "run-2")
    assert v2.arch_version == 2
    history = await service.list_locks(MID)
    assert [(r.arch_version, r.status) for r in history] == [(1, "SUPERSEDED"), (2, "LOCKED")]


def test_architect_manifest_is_a_fresh_one_shot_role() -> None:
    manifest = load_role_manifest(AGENTS, "architect")
    assert manifest.role == "architect"
    assert manifest.execution_mode == "one_shot_fresh"
    assert manifest.allow_session_continuation is False
    assert not any(manifest.context_policy.model_dump().values())
    data: dict[str, Any] = manifest_view(AGENTS, "architect")
    assert data["contextPolicy"]["keep"] is False
