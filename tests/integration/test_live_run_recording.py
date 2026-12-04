"""Every real run is recorded by the production launcher path and enforces role ceilings."""

from decimal import Decimal
from pathlib import Path

import httpx
import pytest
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
            "max_retries": 3,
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


async def test_spend_from_earlier_runs_in_the_same_uncommitted_request_counts(
    tmp_path: Path,
) -> None:
    """Three runs in one transaction: the ceiling sees the first two before anything commits."""
    from backend.agent_runtime import FreshAgentLauncher
    from backend.agent_runtime.kiro_bridge import KiroRawRunResponse, KiroSpawnRequest
    from backend.config import Settings
    from backend.db import create_db_engine, create_session_factory, init_db
    from backend.monitoring.cost_tracker import ModelRateCard
    from backend.monitoring.run_recorder import RecordingLauncher, RunRecorder
    from backend.settings_engine.provider import RoleBudgetExceededError, RoleDefaults
    from backend.settings_engine.reader import DbRoleSettingsReader
    from backend.settings_engine.service import RoleSettingsService
    from tests.fixtures.fake_gateway import RecordingGateway
    from tests.unit.test_settings_engine import AGENTS, Catalog, packet, update

    class CreditGateway(RecordingGateway):
        async def spawn_run(self, request: KiroSpawnRequest) -> KiroRawRunResponse:
            raw = await super().spawn_run(request)
            return raw.model_copy(update={"credits": Decimal("20")})

    engine = create_db_engine(f"sqlite+aiosqlite:///{tmp_path / 'spend.db'}")
    await init_db(engine)
    factory = create_session_factory(engine)
    defaults = RoleDefaults.from_settings(Settings())
    async with factory() as s:
        await RoleSettingsService(s, defaults, Catalog([])).update_role(
            "clarifier", update(budget_ceiling_usd=Decimal("1.00")), "alice", "human-owner"
        )
        await s.commit()
    reader = DbRoleSettingsReader(lambda: factory, defaults)
    gateway = CreditGateway()
    fresh = FreshAgentLauncher(gateway, AGENTS, settings_reader=reader)
    async with factory() as request_session:
        recorder = RunRecorder(
            request_session,
            ModelRateCard(prompt_usd_per_1k=Decimal(0), completion_usd_per_1k=Decimal(0)),
            Decimal("0.04"),
        )
        launcher = RecordingLauncher(fresh, recorder)
        await launcher.launch_fresh_agent(packet("clarifier"))
        await launcher.launch_fresh_agent(packet("clarifier"))
        with pytest.raises(RoleBudgetExceededError):
            await launcher.launch_fresh_agent(packet("clarifier"))
        assert len(gateway.requests) == 2
        assert await recorder.role_spend_usd("m1", "clarifier") == Decimal("1.600000")
        # nothing was committed, so a separate session still sees no spend: this is what the
        # old reader used and why it could not stop the third run
        assert await reader.role_spend_usd("m1", "clarifier") == Decimal(0)
    await engine.dispose()


async def test_credits_are_not_priced_until_the_operator_sets_a_rate(tmp_path: Path) -> None:
    async with network_app(tmp_path, usd_per_credit=None) as h:
        h.fake.credits = 20.0
        mission = await build_mission(h)
        assert (await request_permission(h, mission, "req-1")).status_code == 201
        async with get_session_factory()() as s:
            rows = list(
                await s.scalars(select(PassportRow).where(PassportRow.mission_id == mission))
            )
        assert rows
        assert all(r.policy_decisions == ["cost:estimated_from_characters"] for r in rows)
        assert all(Decimal(r.cost_usd) != Decimal("0.800000") for r in rows)


def test_credit_rate_has_no_default() -> None:
    from backend.config import Settings

    assert Settings().usd_per_credit is None
