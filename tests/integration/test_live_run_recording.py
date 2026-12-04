"""Every real run is recorded by the production launcher path and enforces role ceilings."""

from decimal import Decimal
from pathlib import Path

import httpx
from sqlalchemy import select

from backend.db import get_session_factory
from backend.db.models import AgentRunAuditRow
from backend.monitoring.agent_passport import PassportRow
from tests.fixtures.network_app import HUMAN, WORKER, NetworkHarness, network_app
from tests.integration.test_network_graph_api import build_mission, permission_body

IMPL = {**WORKER, "X-Task-Id": "task-9"}


async def request_permission(h: NetworkHarness, mission: str, request_id: str) -> httpx.Response:
    return await h.client.post(
        f"/api/v1/permissions/{mission}/requests",
        json=permission_body(request_id),
        headers=IMPL,
    )


async def set_ceiling(h: NetworkHarness, role: str, ceiling: str) -> None:
    saved = await h.client.put(
        f"/api/v1/settings/roles/{role}",
        json={
            "expected_version": 0,
            "budget_ceiling_usd": ceiling,
            "timeout_seconds": 60,
            "max_retries": 2,
            "max_challenge_rounds": 2,
            "model": None,
            "reason": "limit spend",
        },
        headers=HUMAN,
    )
    assert saved.status_code == 200, saved.text


async def test_credits_become_decimal_cost_and_enforce_the_role_ceiling(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        h.fake.credits = 20.0  # 20 credits at the default 0.04 USD each is 0.80 USD per run
        mission = await build_mission(h)
        await set_ceiling(h, "permission-agent", "1.00")
        with h.app.state.broadcaster.subscribe(mission) as queue:
            assert (await request_permission(h, mission, "req-1")).status_code == 201
            assert (await request_permission(h, mission, "req-2")).status_code == 201
            events = []
            while not queue.empty():
                events.append(queue.get_nowait())
        # 0.80 spent after the first run is below 1.00, 1.60 after the second is above it
        refused = await request_permission(h, mission, "req-3")
        assert refused.status_code == 409
        assert refused.json()["code"] == "ROLE_BUDGET_EXCEEDED"
        async with get_session_factory()() as s:
            passports = list(
                await s.scalars(
                    select(PassportRow).where(
                        PassportRow.mission_id == mission,
                        PassportRow.agent_role == "permission-agent",
                    )
                )
            )
            audits = list(
                await s.scalars(
                    select(AgentRunAuditRow.run_id).where(AgentRunAuditRow.mission_id == mission)
                )
            )
        assert [Decimal(p.cost_usd) for p in passports] == [Decimal("0.800000")] * 2
        assert all(p.policy_decisions == ["cost:gateway_credits"] for p in passports)
        assert {p.session_id for p in passports} <= set(audits)
        node_events = [e.payload for e in events if str(e.event_type) == "graph.node_updated"]
        assert any(p.get("cost_usd") == "0.800000" for p in node_events)


async def test_without_credits_the_cost_is_estimated_and_recorded(tmp_path: Path) -> None:
    async with network_app(tmp_path) as h:
        mission = await build_mission(h)
        assert (await request_permission(h, mission, "req-1")).status_code == 201
        async with get_session_factory()() as s:
            rows = list(
                await s.scalars(select(PassportRow).where(PassportRow.mission_id == mission))
            )
        assert {r.agent_role for r in rows} >= {"clarifier", "permission-agent"}
        assert all(r.policy_decisions == ["cost:estimated_from_characters"] for r in rows)
        assert all(Decimal(r.cost_usd) > 0 and r.prompt_tokens > 0 for r in rows)
