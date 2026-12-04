"""A saved retry or challenge-round limit changes how the real loops behave when they are built
with a settings reader. No production code builds them, so no role may change either limit."""

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.config import Settings
from backend.contracts.settings import RoleSettingsUpdate
from backend.orchestration import ImplementationPlannerLoop
from backend.research_engine import ResearchVerifierService
from backend.settings_engine import service as service_module
from backend.settings_engine.provider import RoleDefaults
from backend.settings_engine.reader import DbRoleSettingsReader
from backend.settings_engine.service import RoleSettingsService, SettingNotConsumedError
from tests.fixtures.m4_seed import MID, plan_payload, section_payload
from tests.fixtures.research_seed import make_charter
from tests.unit.test_implementation_planner import make_handler, setup
from tests.unit.test_research_verifier import M, build, seed
from tests.unit.test_settings_engine import DEFAULTS, Catalog, update

FAILING = {
    "passed": False,
    "defects": [{"code": "WEAK_GATE", "group_slug": "payments", "detail": "gate unmeasurable"}],
    "uncovered_domains": [],
}


async def save(
    session_factory: async_sessionmaker[AsyncSession], role: str, **patch: object
) -> None:
    async with session_factory() as s:
        service = RoleSettingsService(s, DEFAULTS, Catalog([]))
        await service.update_role(role, update(**patch), "alice", "human-owner")
        await s.commit()


async def test_saved_max_retries_changes_the_planner_loop(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "RETRY_LIMIT_ROLES", frozenset({"implementation-planner"}))
    reader = DbRoleSettingsReader(lambda: session_factory, DEFAULTS)
    handler = make_handler(
        [plan_payload()], [FAILING], fixes=[{"sections": [section_payload("payments")]}]
    )
    launcher, lock = await setup(session, handler)
    default_run = await ImplementationPlannerLoop(
        session, launcher, settings_reader=reader
    ).generate_verified_plan(MID, lock)
    assert default_run.status == "ESCALATED" and default_run.attempt_count == 3

    await session.commit()  # release the write lock before another connection saves
    await save(session_factory, "implementation-planner", max_retries=2)
    saved_run = await ImplementationPlannerLoop(
        session, launcher, settings_reader=reader
    ).generate_verified_plan(MID, lock)
    assert saved_run.attempt_count == 2


async def test_saved_max_challenge_rounds_changes_the_verifier_loop(
    session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service_module, "CHALLENGE_ROUND_ROLES", frozenset({"research-verifier"}))
    reader = DbRoleSettingsReader(lambda: session_factory, DEFAULTS)
    gap = {"verdict": "RESEARCH_REQUIRED", "warnings": [], "unresolved_topics": ["Tax"]}
    service, researcher, _ = build(session, [gap] * 5)
    service._settings = reader
    path = await seed(researcher)
    default_run = await service.verify_broad_research(M, make_charter(M), path)
    assert default_run.rounds_used == 2  # the configured default

    await session.commit()
    await save(session_factory, "research-verifier", max_challenge_rounds=4)
    service2, researcher2, _ = build(session, [gap] * 5)
    service2._settings = reader
    path2 = await seed(researcher2)
    assert isinstance(service2, ResearchVerifierService)
    saved_run = await service2.verify_broad_research(M, make_charter(M), path2)
    assert saved_run.rounds_used == 4


async def test_limits_without_a_consumer_are_refused(session: AsyncSession) -> None:
    service = RoleSettingsService(session, DEFAULTS, Catalog([]))
    view = await service.get_role("architect")
    assert view.max_retries_editable is False and view.max_challenge_rounds_editable is False
    for role in ("implementation-planner", "research-verifier"):
        v = await service.get_role(role)
        assert v.max_retries_editable is False and v.max_challenge_rounds_editable is False
    for role, patch in [
        ("architect", {"max_retries": 5}),
        ("architect", {"max_challenge_rounds": 5}),
        ("implementation-planner", {"max_retries": 5}),
        ("implementation-planner", {"max_challenge_rounds": 5}),
        ("research-verifier", {"max_retries": 5}),
        ("research-verifier", {"max_challenge_rounds": 5}),
    ]:
        with pytest.raises(SettingNotConsumedError):
            await service.update_role(role, update(**patch), "a", "human-owner")
    # an unchanged value is not a change, so other fields still save
    saved, _ = await service.update_role(
        "architect", update(budget_ceiling_usd=Decimal("9")), "a", "human-owner"
    )
    assert saved.version == 1


def test_defaults_match_the_update_helper() -> None:
    defaults = RoleDefaults.from_settings(Settings())
    body: RoleSettingsUpdate = update()
    assert (body.max_retries, body.max_challenge_rounds) == (
        defaults.max_retries,
        defaults.max_challenge_rounds,
    )
