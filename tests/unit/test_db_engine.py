from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.db import engine as db_engine
from backend.db.engine import (
    configure_session_factory,
    create_db_engine,
    create_session_factory,
    get_db_session,
    init_db,
)
from backend.db.models import (
    AgentRunAuditRow,
    Base,
    ClarificationTurnRow,
    MissionCharterVersionRow,
    MissionRow,
)

TABLES = {"missions", "mission_charter_versions", "clarification_turns", "agent_run_audits"}


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_db_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    yield eng
    await eng.dispose()


def mission(mid: str = "m1") -> MissionRow:
    return MissionRow(
        mission_id=mid,
        title="t",
        raw_request="r",
        constraints_json=[],
        stage="DRAFT",
        clarification_round=0,
    )


async def test_tables_created_and_idempotent(engine: AsyncEngine) -> None:
    await init_db(engine)
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    assert TABLES <= names


async def test_foreign_keys_enforced(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with factory() as s:
        s.add(MissionCharterVersionRow(mission_id="ghost", version=1, charter_json={}))
        with pytest.raises(IntegrityError):
            await s.flush()
    async with factory() as s:
        row = ClarificationTurnRow(
            mission_id="ghost", round_number=1, question_id="q", question="?"
        )
        s.add(row)
        with pytest.raises(IntegrityError):
            await s.flush()


async def test_charter_version_unique(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with factory() as s:
        s.add(mission())
        await s.flush()
        s.add(MissionCharterVersionRow(mission_id="m1", version=1, charter_json={}))
        await s.commit()
        s.add(MissionCharterVersionRow(mission_id="m1", version=1, charter_json={"x": 1}))
        with pytest.raises(IntegrityError):
            await s.flush()


async def test_cascade_delete_and_tz_aware(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    async with factory() as s:
        s.add(mission())
        await s.flush()
        s.add(MissionCharterVersionRow(mission_id="m1", version=1, charter_json={}))
        await s.commit()
    async with factory() as s:
        row = (await s.execute(select(MissionRow))).scalar_one()
        assert row.created_at.tzinfo is not None
        assert row.created_at.utcoffset() == UTC.utcoffset(datetime.now(UTC))
        await s.delete(row)
        await s.commit()
        left = (await s.execute(select(MissionCharterVersionRow))).scalars().all()
        assert left == []


async def test_audit_row_has_no_transcript_columns(engine: AsyncEngine) -> None:
    cols = {c.name for c in AgentRunAuditRow.__table__.columns}
    assert {"spawn_flags_json", "session_terminated", "session_id"} <= cols
    forbidden = {"messages", "transcript", "conversation_history", "chain_of_thought"}
    for table in Base.metadata.tables.values():
        assert not (forbidden & {c.name for c in table.columns})


async def test_get_db_session_rolls_back_on_error(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    configure_session_factory(factory)
    gen = get_db_session()
    session = await gen.__anext__()
    session.add(mission("rolled"))
    await session.flush()
    with pytest.raises(RuntimeError):
        await gen.athrow(RuntimeError("boom"))
    async with factory() as s:
        assert (await s.execute(select(MissionRow))).scalars().all() == []


async def test_get_db_session_commits_on_success(engine: AsyncEngine) -> None:
    factory = create_session_factory(engine)
    configure_session_factory(factory)
    gen = get_db_session()
    session = await gen.__anext__()
    session.add(mission("kept"))
    with pytest.raises(StopAsyncIteration):
        await gen.__anext__()
    async with factory() as s:
        assert len((await s.execute(select(MissionRow))).scalars().all()) == 1


async def test_get_db_session_requires_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db_engine, "_session_factory", None)
    with pytest.raises(RuntimeError):
        await get_db_session().__anext__()


async def test_postgres_engine_is_lazy() -> None:
    eng = create_db_engine("postgresql+asyncpg://user:pass@localhost:5432/kc")
    assert isinstance(eng, AsyncEngine)
    assert eng.dialect.name == "postgresql"
    await eng.dispose()


async def test_file_sqlite_creates_parent_and_wal(tmp_path: Path) -> None:
    db = tmp_path / "nested" / "dir" / "a.db"
    eng = create_db_engine(f"sqlite+aiosqlite:///{db}")
    await init_db(eng)
    async with eng.connect() as conn:
        mode = (await conn.execute(text("PRAGMA journal_mode"))).scalar_one()
        fk = (await conn.execute(text("PRAGMA foreign_keys"))).scalar_one()
    await eng.dispose()
    assert db.exists()
    assert mode == "wal"
    assert fk == 1
