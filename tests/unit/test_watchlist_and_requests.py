import asyncio

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.knowledge_hub import (
    CrossAgentRequestQueue,
    RequestAlreadyClaimedError,
    RequestNotFoundError,
    RequestOwnershipError,
    RequestStatus,
    ResearchRequestCreate,
    ResearchRequestRecord,
    SharedWatchlistService,
    WatchlistEntryCreate,
)

M = "m1"


async def test_watchlist_submit_filter_and_immutability(session: AsyncSession) -> None:
    svc = SharedWatchlistService(session)
    a = await svc.submit_entry(
        M, WatchlistEntryCreate(domain_tag="auth", warning_text="rotate keys"), "w1"
    )
    await svc.submit_entry(M, WatchlistEntryCreate(domain_tag="pay", warning_text="pci"), "w2")
    await svc.submit_entry(
        M, WatchlistEntryCreate(domain_tag="auth", warning_text="draft", requires_review=True), "w3"
    )
    assert a.status == "APPROVED" and a.author_agent_id == "w1" and a.created_at
    assert len(await svc.list_active_entries(M)) == 2
    assert [e.domain_tag for e in await svc.list_active_entries(M, "auth")] == ["auth"]
    assert await svc.list_active_entries("other") == []
    with pytest.raises(ValidationError):
        a.warning_text = "tampered"  # type: ignore[misc]
    forbidden = ("update", "delete", "remove", "edit", "overwrite", "patch")
    assert not [n for n in dir(svc) if n.lstrip("_").startswith(forbidden)]


async def test_watchlist_supersession_adds_entry_without_mutating_old(
    session: AsyncSession,
) -> None:
    svc = SharedWatchlistService(session)
    old = await svc.submit_entry(
        M, WatchlistEntryCreate(domain_tag="auth", warning_text="old"), "w1"
    )
    new = await svc.submit_entry(
        M,
        WatchlistEntryCreate(
            domain_tag="auth", warning_text="new", supersedes_entry_id=old.entry_id
        ),
        "w2",
    )
    assert [e.entry_id for e in await svc.list_active_entries(M)] == [new.entry_id]
    assert old.warning_text == "old"


async def test_enqueue_claim_and_audit_trail(session: AsyncSession) -> None:
    q = CrossAgentRequestQueue(session)
    req = await q.enqueue_request(
        M,
        ResearchRequestCreate(finding="refund edge", suggested_destination="Payments/Refunds"),
        "w1",
    )
    assert req.status is RequestStatus.OPEN
    assert [r.request_id for r in await q.list_open_requests(M, "Payments")] == [req.request_id]
    assert await q.list_open_requests(M, "Auth") == []
    claimed = await q.claim_request(M, req.request_id, "w2", "T-9")
    assert claimed.status is RequestStatus.CLAIMED
    assert (claimed.claiming_agent_id, claimed.target_task_id) == ("w2", "T-9")
    assert await q.list_open_requests(M) == []
    audit = await q.list_all_requests(M)
    assert audit[0].finding == "refund edge" and audit[0].claiming_agent_id == "w2"
    with pytest.raises(RequestAlreadyClaimedError):
        await q.claim_request(M, req.request_id, "w3", "T-10")
    with pytest.raises(RequestNotFoundError):
        await q.claim_request(M, "missing", "w3", "T-10")


async def test_ten_concurrent_claims_have_one_winner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as s:
        req = await CrossAgentRequestQueue(s).enqueue_request(
            M, ResearchRequestCreate(finding="f", suggested_destination="A/B"), "src"
        )
        await s.commit()

    async def attempt(i: int) -> ResearchRequestRecord | RequestAlreadyClaimedError:
        async with session_factory() as s:
            try:
                result = await CrossAgentRequestQueue(s).claim_request(
                    M, req.request_id, f"agent-{i}", f"task-{i}"
                )
                await s.commit()
                return result
            except RequestAlreadyClaimedError as exc:
                await s.rollback()
                return exc

    results = await asyncio.gather(*(attempt(i) for i in range(10)))
    winners = [r for r in results if isinstance(r, ResearchRequestRecord)]
    losers = [r for r in results if isinstance(r, RequestAlreadyClaimedError)]
    assert len(winners) == 1 and len(losers) == 9
    async with session_factory() as s:
        rows = await CrossAgentRequestQueue(s).list_all_requests(M)
    assert len(rows) == 1 and rows[0].status is RequestStatus.CLAIMED
    assert rows[0].claiming_agent_id == winners[0].claiming_agent_id


async def test_complete_requires_owner(session: AsyncSession) -> None:
    q = CrossAgentRequestQueue(session)
    req = await q.enqueue_request(
        M, ResearchRequestCreate(finding="f", suggested_destination="A/B"), "src"
    )
    with pytest.raises(RequestOwnershipError):
        await q.complete_request(M, req.request_id, "w2", "A/B/answer.md")
    await q.claim_request(M, req.request_id, "w2", "T")
    with pytest.raises(RequestOwnershipError):
        await q.complete_request(M, req.request_id, "w3", "A/B/answer.md")
    done = await q.complete_request(M, req.request_id, "w2", "A/B/answer.md")
    assert done.status is RequestStatus.COMPLETED
    assert done.resolution_artifact_path == "A/B/answer.md" and done.completed_at
    assert await q.list_open_requests(M) == []
    assert len(await q.list_all_requests(M)) == 1
    with pytest.raises(RequestOwnershipError):
        await q.complete_request(M, req.request_id, "w2", "A/B/again.md")


def test_request_schema_forbids_extra_and_oversize() -> None:
    with pytest.raises(ValidationError):
        ResearchRequestCreate.model_validate(
            {"finding": "f", "suggested_destination": "a", "extra": 1}
        )
    with pytest.raises(ValidationError):
        ResearchRequestCreate(finding="x" * 5000, suggested_destination="a")
