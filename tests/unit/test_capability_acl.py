import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession

from backend.contracts.permissions import (
    AccessAction,
    AccessCheckRequest,
    AgentRole,
    CapabilityGrantCreate,
    HubZone,
    normalize_branch_path,
    path_within,
)
from backend.knowledge_hub import CapabilityACLEngine, PermissionDeniedError

M = "m1"


def req(
    role: AgentRole,
    action: AccessAction,
    zone: HubZone,
    path: str,
    assigned: str | None = None,
    agent: str = "a1",
    run: str = "RUN-01",
    task: str | None = "T1",
) -> AccessCheckRequest:
    return AccessCheckRequest(
        mission_id=M,
        agent_id=agent,
        agent_run_id=run,
        role=role,
        action=action,
        zone=zone,
        branch_path=path,
        assigned_branch=assigned,
        task_id=task,
    )


async def test_master_reads_everything_and_only_master_writes_charter(
    session: AsyncSession,
) -> None:
    acl = CapabilityACLEngine(session)
    for zone in HubZone:
        d = await acl.enforce_access(req(AgentRole.MASTER, AccessAction.READ, zone, "any/path"))
        assert d.allowed
    await acl.enforce_access(
        req(AgentRole.MASTER, AccessAction.WRITE, HubZone.MISSION_CHARTER, "c")
    )
    for role in AgentRole:
        if role is AgentRole.MASTER:
            continue
        with pytest.raises(PermissionDeniedError):
            await acl.enforce_access(
                req(role, AccessAction.WRITE, HubZone.MISSION_CHARTER, "c", "Research/Auth")
            )


async def test_submaster_branch_isolation_and_lookalikes(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    sub = AgentRole.SUBMASTER
    for action in AccessAction:
        d = await acl.enforce_access(
            req(sub, action, HubZone.RESEARCH_LIBRARY, "Research/Auth/Tokens.md", "Research/Auth")
        )
        assert d.allowed
    await acl.enforce_access(
        req(sub, AccessAction.READ, HubZone.SHARED_WATCHLIST, "watchlist", "Research/Auth")
    )
    for bad in (
        "Research/Payments/Refunds.md",
        "Research/AuthExtra/Note.md",
        "Research/AuthBilling/S.md",
    ):
        with pytest.raises(PermissionDeniedError):
            await acl.enforce_access(
                req(sub, AccessAction.READ, HubZone.RESEARCH_LIBRARY, bad, "Research/Auth")
            )
    with pytest.raises(PermissionDeniedError):
        await acl.enforce_access(
            req(
                sub,
                AccessAction.READ,
                HubZone.RESEARCH_LIBRARY,
                "Research/Auth/../Payments/Card.md",
                "Research/Auth",
            )
        )


async def test_default_deny_without_assigned_branch(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    for role in (AgentRole.RESEARCH_WORKER, AgentRole.SUBMASTER, AgentRole.VERIFIER):
        d = await acl.check_access(req(role, AccessAction.READ, HubZone.RESEARCH_LIBRARY, "R/a"))
        assert not d.allowed and d.denial_reason and d.matched_rule == "default_deny"


async def test_guardian_is_read_only(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    g = AgentRole.MISSION_GUARDIAN
    for zone in (HubZone.MISSION_CHARTER, HubZone.SUMMARY_NOTES, HubZone.AGENT_LOGS):
        assert (await acl.check_access(req(g, AccessAction.READ, zone, "x"))).allowed
    for zone in HubZone:
        d = await acl.check_access(req(g, AccessAction.WRITE, zone, "x", "x"))
        assert not d.allowed
    await acl.issue_grant(
        CapabilityGrantCreate(
            mission_id=M,
            agent_id="a1",
            agent_run_id="RUN-01",
            task_id="T1",
            read_prefixes=["x"],
            write_prefixes=["x"],
        ),
        "master",
    )
    assert not (
        await acl.check_access(req(g, AccessAction.WRITE, HubZone.RESEARCH_LIBRARY, "x"))
    ).allowed


async def test_worker_and_verifier_scopes(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    w = req(
        AgentRole.RESEARCH_WORKER,
        AccessAction.WRITE,
        HubZone.RESEARCH_LIBRARY,
        "R/p1/out.md",
        "R/p1",
    )
    assert (await acl.check_access(w)).allowed
    v_read = req(
        AgentRole.VERIFIER,
        AccessAction.READ,
        HubZone.RESEARCH_LIBRARY,
        "R/p1/out.md",
        "R/p1/out.md",
    )
    assert (await acl.check_access(v_read)).allowed
    v_overwrite = req(
        AgentRole.VERIFIER,
        AccessAction.WRITE,
        HubZone.RESEARCH_LIBRARY,
        "R/p1/out.md",
        "R/p1/out.md",
    )
    assert not (await acl.check_access(v_overwrite)).allowed
    v_report = req(
        AgentRole.VERIFIER,
        AccessAction.WRITE,
        HubZone.RESEARCH_LIBRARY,
        "R/p1/out.md/reports/v.md",
        "R/p1/out.md",
    )
    assert (await acl.check_access(v_report)).allowed
    assert (
        await acl.check_access(
            req(AgentRole.VERIFIER, AccessAction.WRITE, HubZone.AGENT_LOGS, "logs")
        )
    ).allowed


async def test_run_scoped_grant_and_expiry(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    target = "Research/Inventory/Database/schema.md"
    mine = req(
        AgentRole.RESEARCH_WORKER,
        AccessAction.READ,
        HubZone.RESEARCH_LIBRARY,
        target,
        "Research/Pay/p1",
    )
    assert not (await acl.check_access(mine)).allowed
    grant = await acl.issue_grant(
        CapabilityGrantCreate(
            mission_id=M,
            agent_id="a1",
            agent_run_id="RUN-01",
            task_id="T1",
            read_prefixes=["Research/Inventory/Database"],
            expires_after_task=True,
        ),
        "permission-agent",
    )
    assert grant.expires_after_task and not grant.revoked
    allowed = await acl.enforce_access(mine)
    assert allowed.grant_id == grant.grant_id and allowed.matched_rule == "grant"
    other_run = mine.model_copy(update={"agent_run_id": "RUN-02"})
    other_task = mine.model_copy(update={"task_id": "T2"})
    no_task = mine.model_copy(update={"task_id": None})
    other_agent = mine.model_copy(update={"agent_id": "a2"})
    for denied in (other_run, other_task, no_task, other_agent):
        assert not (await acl.check_access(denied)).allowed
    assert not (
        await acl.check_access(mine.model_copy(update={"action": AccessAction.WRITE}))
    ).allowed
    sibling = mine.model_copy(update={"branch_path": "Research/Inventory/DatabaseX/s.md"})
    assert not (await acl.check_access(sibling)).allowed
    assert await acl.expire_task_grants(M, "T2") == 0
    assert await acl.expire_task_grants(M, "T1", "RUN-99") == 0
    assert await acl.expire_task_grants(M, "T1", "RUN-01") == 1
    with pytest.raises(PermissionDeniedError):
        await acl.enforce_access(mine)
    assert await acl.expire_task_grants(M, "T1") == 0


async def test_grants_never_reach_non_branch_zones(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    await acl.issue_grant(
        CapabilityGrantCreate(
            mission_id=M,
            agent_id="a1",
            agent_run_id="RUN-01",
            task_id="T1",
            read_prefixes=["charter"],
            write_prefixes=["charter"],
        ),
        "x",
    )
    r = req(AgentRole.RESEARCH_WORKER, AccessAction.WRITE, HubZone.MISSION_CHARTER, "charter")
    assert not (await acl.check_access(r)).allowed


@pytest.mark.parametrize(
    "bad", ["", "   ", "/", "../x", "a/../b", "a\x00b", "\x00a", "a/./b", "a\\b"]
)
async def test_malformed_paths_denied(session: AsyncSession, bad: str) -> None:
    acl = CapabilityACLEngine(session)
    d = await acl.check_access(
        req(AgentRole.MASTER, AccessAction.READ, HubZone.MISSION_CHARTER, bad)
    )
    assert not d.allowed and d.matched_rule == "invalid_path"
    with pytest.raises(PermissionDeniedError):
        await acl.enforce_access(
            req(AgentRole.MASTER, AccessAction.READ, HubZone.MISSION_CHARTER, "ok", assigned=bad)
        )


async def test_grant_requires_valid_prefixes(session: AsyncSession) -> None:
    acl = CapabilityACLEngine(session)
    with pytest.raises(ValueError):
        CapabilityGrantCreate(
            mission_id=M, agent_id="a", agent_run_id="r", task_id="t", read_prefixes=["../x"]
        )
    with pytest.raises(ValueError):
        await acl.issue_grant(
            CapabilityGrantCreate(mission_id=M, agent_id="a", agent_run_id="r", task_id="t"), "x"
        )


seg = st.text(alphabet="abcXYZ019_-", min_size=1, max_size=6)


@given(prefix=st.lists(seg, min_size=1, max_size=3), extra=seg)
def test_prefix_containment_is_segment_exact(prefix: list[str], extra: str) -> None:
    base = "/".join(prefix)
    assert path_within(f"{base}/{extra}", base)
    assert path_within(base, base)
    assert not path_within(f"{base}{extra}", base)
    assert normalize_branch_path(f"/{base}//") == base
