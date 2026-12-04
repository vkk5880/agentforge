from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.agent_runtime import FreshAgentLauncher
from backend.config import Settings
from backend.contracts import AgentTaskPacket
from backend.contracts.settings import EffectiveRoleSettings, GatewayModel, RoleSettingsUpdate
from backend.monitoring.agent_passport import PassportService
from backend.monitoring.cost_tracker import ModelRateCard
from backend.settings_engine.models import RoleSettingRow
from backend.settings_engine.provider import RoleBudgetExceededError, RoleDefaults
from backend.settings_engine.reader import DbRoleSettingsReader
from backend.settings_engine.service import (
    InvalidModelError,
    RoleSettingsService,
    SettingsVersionConflictError,
    UnknownRoleError,
)
from tests.fixtures.fake_gateway import RecordingGateway

AGENTS = Path(__file__).resolve().parents[2] / "agents"
DEFAULTS = RoleDefaults.from_settings(Settings())


class Catalog:
    def __init__(self, names: list[str]) -> None:
        self._models = [GatewayModel(name=n) for n in names]

    async def list_models(self) -> list[GatewayModel]:
        return self._models


def update(**patch: object) -> RoleSettingsUpdate:
    base: dict[str, object] = {
        "expected_version": 0,
        "budget_ceiling_usd": Decimal("5"),
        "timeout_seconds": 60,
        "max_retries": 3,
        "max_challenge_rounds": 2,
        "model": None,
        "reason": "test",
    }
    return RoleSettingsUpdate.model_validate({**base, **patch})


def packet(role: str, mission: str = "m1") -> AgentTaskPacket:
    return AgentTaskPacket(
        packet_id="p1",
        mission_id=mission,
        task_id="t1",
        agent_role=role,
        role_instructions="x",
        objective="y",
        authorized_notes=[],
        evidence_refs=[],
        charter_constraints=[],
        expected_output_schema={},
        allowed_write_scopes=[],
        untrusted_sources=[],
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"budget_ceiling_usd": Decimal("0.001")},
        {"budget_ceiling_usd": Decimal("NaN")},
        {"budget_ceiling_usd": Decimal("0.0000001")},
        {"timeout_seconds": 4},
        {"timeout_seconds": 3601},
        {"max_retries": 11},
        {"max_challenge_rounds": 0},
        {"expected_version": -1},
        {"model": "a b"},
    ],
)
def test_validators_reject(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        update(**patch)


def test_budget_never_goes_through_float() -> None:
    parsed = RoleSettingsUpdate.model_validate_json(
        '{"expected_version":0,"budget_ceiling_usd":"0.10","timeout_seconds":60,'
        '"max_retries":2,"max_challenge_rounds":2,"model":null,"reason":"r"}'
    )
    assert parsed.budget_ceiling_usd == Decimal("0.10")


async def test_service_versions_and_conflicts(session: AsyncSession) -> None:
    service = RoleSettingsService(session, DEFAULTS, Catalog(["auto", "m-1"]))
    first, changes = await service.update_role("architect", update(model="m-1"), "alice", "human")
    assert first.version == 1 and first.model == "m-1" and "model" in changes
    with pytest.raises(SettingsVersionConflictError) as conflict:
        await service.update_role("architect", update(expected_version=0), "alice", "human")
    assert conflict.value.current == 1
    second, _ = await service.update_role(
        "architect", update(expected_version=1, budget_ceiling_usd=Decimal("7")), "bob", "human"
    )
    assert second.version == 2 and second.budget_ceiling_usd == Decimal("7")
    assert [v.version for v in await service.history("architect")] == [2, 1]


async def test_service_rejects_unknown_role_and_model(session: AsyncSession) -> None:
    service = RoleSettingsService(session, DEFAULTS, Catalog(["auto"]))
    with pytest.raises(UnknownRoleError):
        await service.update_role("root", update(), "a", "human")
    with pytest.raises(InvalidModelError):
        await service.update_role("architect", update(model="other"), "a", "human")
    assert (await service.get_role("architect")).version == 0


async def test_launcher_uses_saved_settings(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as s:
        service = RoleSettingsService(s, DEFAULTS, Catalog(["m-1"]))
        await service.update_role(
            "clarifier", update(model="m-1", timeout_seconds=77), "a", "human"
        )
        await s.commit()
    reader = DbRoleSettingsReader(lambda: session_factory, DEFAULTS)
    gateway = RecordingGateway()
    launcher = FreshAgentLauncher(gateway, AGENTS, settings_reader=reader)
    await launcher.launch_fresh_agent(packet("clarifier"))
    await launcher.launch_fresh_agent(packet("master"))
    assert (gateway.requests[0].model, gateway.requests[0].timeout_seconds) == ("m-1", 77.0)
    assert gateway.requests[1].model is None
    assert gateway.requests[1].timeout_seconds == DEFAULTS.timeout_seconds


async def test_launcher_refuses_role_over_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as s:
        service = RoleSettingsService(s, DEFAULTS, Catalog([]))
        await service.update_role(
            "clarifier", update(budget_ceiling_usd=Decimal("0.01")), "a", "human"
        )
        now = datetime.now(UTC)
        await PassportService(
            s, ModelRateCard(prompt_usd_per_1k=Decimal("1"), completion_usd_per_1k=Decimal("1"))
        ).record_passport(
            "m1",
            "sess-1",
            "clarifier",
            "t1",
            "0" * 64,
            [],
            [],
            [],
            now,
            now,
            "COMPLETED",
            [],
            10_000,
            0,
        )
        await s.commit()
    reader = DbRoleSettingsReader(lambda: session_factory, DEFAULTS)
    gateway = RecordingGateway()
    launcher = FreshAgentLauncher(gateway, AGENTS, settings_reader=reader)
    with pytest.raises(RoleBudgetExceededError):
        await launcher.launch_fresh_agent(packet("clarifier"))
    assert gateway.requests == []
    await launcher.launch_fresh_agent(packet("clarifier", mission="other-mission"))
    await launcher.launch_fresh_agent(packet("master"))


async def test_effective_defaults_without_row(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    reader = DbRoleSettingsReader(lambda: session_factory, DEFAULTS)
    eff = await reader.effective("verifier")
    assert isinstance(eff, EffectiveRoleSettings) and eff.source == "default"
    async with session_factory() as s:
        assert await s.get(RoleSettingRow, "verifier") is None
