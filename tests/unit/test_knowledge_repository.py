import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import HubZone
from backend.knowledge_hub import (
    AgentCompletionLog,
    AgentLogService,
    HubArtifactWrite,
    HubAuthorityError,
    KnowledgeHubRepository,
    SummaryNoteService,
    SummaryNoteWrite,
)

M = "m1"


def body(text: str) -> HubArtifactWrite:
    return HubArtifactWrite(content=text, title="t")


async def test_zones_are_segregated_by_mission_and_zone(session: AsyncSession) -> None:
    repo = KnowledgeHubRepository(session)
    await repo.write_artifact(M, "MISSION_CHARTER", "charter", body("c"), "a", "MASTER")
    await repo.write_artifact(M, "RESEARCH_LIBRARY", "Research/Auth", body("r"), "a", "SUBMASTER")
    await repo.write_artifact(M, "ACCESS_CONTROL_DECISIONS", "d/1", body("d"), "a", "MASTER")
    await repo.write_artifact("m2", "RESEARCH_LIBRARY", "Research/Auth", body("other"), "a", "X")
    found = await repo.read_artifact(M, "RESEARCH_LIBRARY", "Research/Auth")
    assert found is not None and found.content == "r"
    assert await repo.read_artifact(M, "MISSION_CHARTER", "Research/Auth") is None
    assert [a.content for a in await repo.list_zone_artifacts(M, "RESEARCH_LIBRARY")] == ["r"]
    assert [a.content for a in await repo.list_zone_artifacts("m2", "RESEARCH_LIBRARY")] == [
        "other"
    ]
    for zone in HubZone:
        assert isinstance(await repo.list_zone_artifacts(M, zone), list)


async def test_charter_versions_increment_and_history_is_preserved(session: AsyncSession) -> None:
    repo = KnowledgeHubRepository(session)
    one = await repo.write_artifact(M, "MISSION_CHARTER", "charter", body("v1"), "m", "MASTER")
    two = await repo.write_artifact(M, "MISSION_CHARTER", "charter", body("v2"), "m", "MASTER")
    assert (one.version, two.version) == (1, 2)
    first = await repo.read_artifact(M, "MISSION_CHARTER", "charter", version=1)
    assert first == one and first.sha256_digest == one.sha256_digest
    latest = await repo.read_artifact(M, "MISSION_CHARTER", "charter")
    assert latest is not None and latest.content == "v2"
    assert one.sha256_digest != two.sha256_digest and len(one.sha256_digest) == 64


async def test_charter_requires_master(session: AsyncSession) -> None:
    repo = KnowledgeHubRepository(session)
    with pytest.raises(HubAuthorityError):
        await repo.write_artifact(M, "MISSION_CHARTER", "charter", body("x"), "w", "SUBMASTER")


@pytest.mark.parametrize("bad", ["Research/../Secrets", "", "  ", "/", "a/./b", "a\x00b"])
async def test_bad_paths_rejected(session: AsyncSession, bad: str) -> None:
    repo = KnowledgeHubRepository(session)
    with pytest.raises(ValueError):
        await repo.write_artifact(M, "RESEARCH_LIBRARY", bad, body("x"), "a", "SUBMASTER")


async def test_unknown_zone_rejected_and_paths_normalized(session: AsyncSession) -> None:
    repo = KnowledgeHubRepository(session)
    with pytest.raises(ValueError):
        await repo.write_artifact(M, "NOPE", "a", body("x"), "a", "MASTER")
    rec = await repo.write_artifact(M, "RESEARCH_LIBRARY", "/Research//Auth/", body("x"), "a", "S")
    assert rec.branch_path == "Research/Auth"
    prefix = await repo.list_zone_artifacts(M, "RESEARCH_LIBRARY", "Research")
    assert len(prefix) == 1
    assert await repo.list_zone_artifacts(M, "RESEARCH_LIBRARY", "Resear") == []


async def test_summary_notes_bounds_and_prefix_filter(session: AsyncSession) -> None:
    svc = SummaryNoteService(session)
    with pytest.raises(ValidationError):
        SummaryNoteWrite(summary="x" * 5000, evidence_refs=["e"])
    with pytest.raises(ValidationError):
        SummaryNoteWrite(summary="ok", evidence_refs=[])
    with pytest.raises(ValidationError):
        SummaryNoteWrite(summary="ok", evidence_refs=[" "])
    a = await svc.upsert_summary(
        M, "Research/Auth", SummaryNoteWrite(summary="s", evidence_refs=["e"]), "a1"
    )
    await svc.upsert_summary(
        M, "Research/Payments", SummaryNoteWrite(summary="p", evidence_refs=["e"]), "a2"
    )
    again = await svc.upsert_summary(
        M, "Research/Auth", SummaryNoteWrite(summary="s2", evidence_refs=["e2"]), "a1"
    )
    assert again.note_id == a.note_id and again.revision == 2 and again.summary == "s2"
    assert [n.branch_path for n in await svc.get_summaries(M, "Research/Auth")] == ["Research/Auth"]
    assert len(await svc.get_summaries(M)) == 2


async def test_agent_logs_append_in_order_and_reject_transcripts(session: AsyncSession) -> None:
    svc = AgentLogService(session)
    for i in range(3):
        await svc.append_completion_log(
            AgentCompletionLog(
                mission_id=M,
                agent_id="a",
                task_id=f"t{i}",
                role="RESEARCH_WORKER",
                status="COMPLETED",
                completed_summary="done",
                output_paths=["Research/x.md"],
                outstanding_items=[],
                next_step="verify",
            )
        )
    logs = await svc.list_logs(M)
    assert [entry.task_id for entry in logs] == ["t0", "t1", "t2"]
    assert logs[0].created_at is not None
    base = {
        "mission_id": M,
        "agent_id": "a",
        "task_id": "t",
        "role": "R",
        "status": "COMPLETED",
        "completed_summary": "done",
    }
    for key in ("messages", "transcript", "chain_of_thought"):
        with pytest.raises(ValidationError):
            AgentCompletionLog.model_validate({**base, key: "raw"})
    with pytest.raises(ValidationError):
        AgentCompletionLog.model_validate({**base, "completed_summary": "x" * 5000})
