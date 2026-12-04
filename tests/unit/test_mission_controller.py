from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from backend.agent_runtime import KiroGatewayError
from backend.contracts import ClarificationAnswer, MissionCreateRequest, MissionStage
from backend.db import AgentRunAuditRow, create_db_engine, create_session_factory, init_db
from backend.mission_engine import (
    ALLOWED_STAGE_TRANSITIONS,
    InvalidStageTransitionError,
    MissionController,
    MissionNotFoundError,
    validate_stage_transition,
)
from tests.fixtures.fake_launcher import FakeFreshLauncher


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_db_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with create_session_factory(engine)() as s:
        yield s


REQUEST = MissionCreateRequest(
    title="Shop", raw_request="Build an e-commerce app", constraints=["EU"]
)


def test_state_machine_edges() -> None:
    target = validate_stage_transition(MissionStage.DRAFT, MissionStage.CLARIFYING)
    assert target is MissionStage.CLARIFYING
    for stage in MissionStage:
        assert stage in ALLOWED_STAGE_TRANSITIONS
    with pytest.raises(InvalidStageTransitionError):
        validate_stage_transition(
            MissionStage.AWAITING_CHARTER_APPROVAL, MissionStage.BROAD_RESEARCH
        )
    with pytest.raises(InvalidStageTransitionError):
        validate_stage_transition(MissionStage.COMPLETED, MissionStage.DRAFT)


async def test_create_mission_asks_questions_and_audits(session: AsyncSession) -> None:
    launcher = FakeFreshLauncher()
    ctl = MissionController(session, launcher, max_clarification_rounds=3)
    rec = await ctl.create_mission(REQUEST)
    assert rec.stage is MissionStage.CLARIFYING
    assert [q.question for q in rec.pending_questions] == ["Which stack?"]
    assert rec.charter is None
    audits = (await session.execute(select(AgentRunAuditRow))).scalars().all()
    assert len(audits) == 1
    assert audits[0].session_terminated is True
    assert audits[0].spawn_flags_json == {
        "include_memory": False,
        "include_lessons": False,
        "include_project": False,
        "keep": False,
    }


async def test_create_without_questions_goes_to_charter(session: AsyncSession) -> None:
    ctl = MissionController(session, FakeFreshLauncher([[]]), max_clarification_rounds=3)
    rec = await ctl.create_mission(REQUEST)
    assert rec.stage is MissionStage.AWAITING_CHARTER_APPROVAL
    assert rec.charter is not None and rec.charter.version == 1
    assert "Assumption: Single currency" in rec.charter.constraints
    assert "EU" in rec.charter.constraints


async def test_answer_uses_new_controller_and_fresh_packet(
    session: AsyncSession,
) -> None:
    first = FakeFreshLauncher([["Which stack?"], []])
    rec = await MissionController(session, first, 3).create_mission(REQUEST)
    qid = rec.pending_questions[0].question_id

    second = FakeFreshLauncher([[]])
    rec2 = await MissionController(session, second, 3).submit_clarification_answer(
        rec.mission_id, [ClarificationAnswer(question_id=qid, answer="FastAPI")]
    )
    assert rec2.stage is MissionStage.AWAITING_CHARTER_APPROVAL
    assert rec2.charter is not None and rec2.charter.version == 1
    packet = second.packets[0]
    notes = "\n".join(n.content for n in packet.authorized_notes)
    assert "Which stack?" in notes and "FastAPI" in notes
    assert "Build an e-commerce app" in packet.objective
    dumped = packet.model_dump_json()
    assert "conversation_history" not in dumped and "messages" not in dumped
    audits = (await session.execute(select(AgentRunAuditRow))).scalars().all()
    assert len(audits) == 1 + 2  # create clarifier + answer clarifier + master
    assert all(a.session_terminated for a in audits)


async def test_unknown_answer_rejected(session: AsyncSession) -> None:
    ctl = MissionController(session, FakeFreshLauncher(), 3)
    rec = await ctl.create_mission(REQUEST)
    with pytest.raises(ValueError, match="question"):
        await ctl.submit_clarification_answer(
            rec.mission_id, [ClarificationAnswer(question_id="nope", answer="x")]
        )


async def test_round_ceiling_forces_charter(session: AsyncSession) -> None:
    launcher = FakeFreshLauncher([["Q1?"], ["never asked"]])
    ctl = MissionController(session, launcher, max_clarification_rounds=1)
    rec = await ctl.create_mission(REQUEST)
    rec = await ctl.submit_clarification_answer(
        rec.mission_id,
        [ClarificationAnswer(question_id=rec.pending_questions[0].question_id, answer="a")],
    )
    assert rec.stage is MissionStage.AWAITING_CHARTER_APPROVAL
    roles = [p.agent_role for p in launcher.packets]
    assert roles == ["clarifier", "master"]
    assert "assumption" in launcher.packets[-1].objective.lower()


async def test_approval_and_reversioning(session: AsyncSession) -> None:
    ctl = MissionController(session, FakeFreshLauncher([[]]), 3)
    rec = await ctl.create_mission(REQUEST)
    mid = rec.mission_id
    with pytest.raises(InvalidStageTransitionError):
        await ctl.transition_stage(mid, MissionStage.BROAD_RESEARCH)
    approved = await ctl.approve_charter(mid, "alice")
    assert approved.stage is MissionStage.CHARTER_APPROVED
    assert approved.charter is not None
    assert approved.charter.approved_by == "alice" and approved.charter.approved_at is not None
    assert approved.charter.version == 1
    with pytest.raises(InvalidStageTransitionError):
        await ctl.approve_charter(mid, "alice")
    reopened = await ctl.transition_stage(mid, MissionStage.AWAITING_CHARTER_APPROVAL)
    assert reopened.charter is not None and reopened.charter.version == 2
    assert reopened.charter.approved_at is None
    again = await ctl.approve_charter(mid, "bob")
    assert again.charter is not None and again.charter.version == 2
    nxt = await ctl.transition_stage(mid, MissionStage.BROAD_RESEARCH)
    assert nxt.stage is MissionStage.BROAD_RESEARCH


async def test_cannot_approve_via_transition_or_wrong_version(session: AsyncSession) -> None:
    ctl = MissionController(session, FakeFreshLauncher([[]]), 3)
    rec = await ctl.create_mission(REQUEST)
    with pytest.raises(InvalidStageTransitionError):
        await ctl.transition_stage(rec.mission_id, MissionStage.CHARTER_APPROVED)
    with pytest.raises(ValueError, match="version"):
        await ctl.approve_charter(rec.mission_id, "a", version=9)


async def test_get_and_list(session: AsyncSession) -> None:
    ctl = MissionController(session, FakeFreshLauncher([[], []]), 3)
    a = await ctl.create_mission(REQUEST)
    b = await ctl.create_mission(REQUEST)
    assert {m.mission_id for m in await ctl.list_missions()} == {a.mission_id, b.mission_id}
    assert (await ctl.get_mission(a.mission_id)).mission_id == a.mission_id
    with pytest.raises(MissionNotFoundError):
        await ctl.get_mission("missing")


class _FailingLauncher:
    async def launch_fresh_agent(self, packet: object, output_model: object = None) -> object:
        raise KiroGatewayError("spawn_run failed: gateway down")


async def test_failed_clarifier_spawn_persists_no_mission(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with factory() as s:
        with pytest.raises(KiroGatewayError):
            await MissionController(s, _FailingLauncher(), 3).create_mission(REQUEST)  # type: ignore[arg-type]
    async with factory() as s:
        assert await MissionController(s, FakeFreshLauncher(), 3).list_missions() == []
