"""Protected baseline: settings, grants and the graph must never weaken the governance model."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.contracts.permissions import (
    AccessAction,
    AccessCheckRequest,
    AgentRole,
    HubZone,
)
from backend.knowledge_hub import CapabilityACLEngine
from backend.knowledge_hub.access_control import RoleZoneGrantRow
from tests.fixtures.network_app import GUARDIAN, HUMAN, WORKER, network_app

GRANTS = "/api/v1/settings/acl/grants"


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async with network_app(tmp_path) as harness:
        yield harness.client


def test_the_seven_hub_zones_are_unchanged() -> None:
    assert {z.value for z in HubZone} == {
        "MISSION_CHARTER",
        "RESEARCH_LIBRARY",
        "SUMMARY_NOTES",
        "SHARED_WATCHLIST",
        "CROSS_AGENT_REQUESTS",
        "AGENT_LOGS",
        "ACCESS_CONTROL_DECISIONS",
    }


async def test_guardian_never_gains_write_even_from_a_stored_grant(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(
            RoleZoneGrantRow(
                role="MISSION_GUARDIAN",
                zone="SUMMARY_NOTES",
                path="notes",
                mode="write",
                reason="tampered row",
                granted_by="attacker",
            )
        )
        await session.flush()
        decision = await CapabilityACLEngine(session).check_access(
            AccessCheckRequest(
                mission_id="m",
                agent_id="g",
                agent_run_id="r",
                role=AgentRole.MISSION_GUARDIAN,
                action=AccessAction.WRITE,
                zone=HubZone.SUMMARY_NOTES,
                branch_path="notes/x",
            )
        )
    assert decision.allowed is False


async def test_protected_paths_are_never_matched_by_a_stored_grant(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(
            RoleZoneGrantRow(
                role="VERIFIER",
                zone="RESEARCH_LIBRARY",
                path="tests",
                mode="read",
                reason="tampered row",
                granted_by="attacker",
            )
        )
        await session.flush()
        decision = await CapabilityACLEngine(session).check_access(
            AccessCheckRequest(
                mission_id="m",
                agent_id="v",
                agent_run_id="r",
                role=AgentRole.VERIFIER,
                action=AccessAction.READ,
                zone=HubZone.RESEARCH_LIBRARY,
                branch_path="tests/baseline/test_x.py",
            )
        )
    assert decision.allowed is False


@pytest.mark.parametrize("headers", [{}, GUARDIAN, WORKER])
async def test_only_master_or_human_owner_change_grants_and_settings(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> None:
    grant = {
        "role": "VERIFIER",
        "zone": "SUMMARY_NOTES",
        "path": "n",
        "mode": "read",
        "reason": "r",
    }
    assert (await client.post(GRANTS, json=grant, headers=headers)).status_code == 403
    settings = {
        "expected_version": 0,
        "budget_ceiling_usd": "5",
        "timeout_seconds": 60,
        "max_retries": 2,
        "max_challenge_rounds": 2,
        "model": None,
        "reason": "r",
    }
    url = "/api/v1/settings/roles/master"
    assert (await client.put(url, json=settings, headers=headers)).status_code == 403


async def test_every_change_leaves_an_audit_row(client: httpx.AsyncClient) -> None:
    grant = {
        "role": "VERIFIER",
        "zone": "SUMMARY_NOTES",
        "path": "n",
        "mode": "read",
        "reason": "r",
    }
    created = await client.post(GRANTS, json=grant, headers=HUMAN)
    await client.delete(f"{GRANTS}/{created.json()['id']}", headers=HUMAN)
    audit = (await client.get("/api/v1/settings/audit")).json()
    assert [a["action"] for a in audit] == ["acl.revoke", "acl.grant"]
    assert all(a["actor"] == "alice" for a in audit)
