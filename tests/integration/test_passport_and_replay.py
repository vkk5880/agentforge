import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.missions import get_gateway_client
from backend.api.stream import MissionEventBroadcaster
from backend.config import Settings
from backend.db import create_db_engine, create_session_factory, get_session_factory, init_db
from backend.db.models import MissionRow
from backend.main import create_app
from backend.monitoring import (
    BudgetExceededError,
    CostTracker,
    ExternalCallBlockedError,
    ModelRateCard,
    PassportAlreadyRecordedError,
    PassportImmutableError,
    PassportService,
    RecordedRunFixture,
    ReplayEngine,
    ReplayFixtureNotFoundError,
)
from backend.monitoring.agent_passport import PassportRow
from backend.monitoring.replay_engine import compute_trace_digest
from backend.orchestration.backend_scheduler import ExecutionScheduleRow
from backend.orchestration.worker_allocator import WorktreeLeaseRow
from tests.fixtures.fake_gateway import RecordingGateway

MID = "mission-1"
AGENTS = Path(__file__).resolve().parents[2] / "agents"
RATE = ModelRateCard(prompt_usd_per_1k=Decimal("0.003"), completion_usd_per_1k=Decimal("0.015"))
T0 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 1, 1, 10, 1, tzinfo=UTC)


def _record_args(session_id: str, **over: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "mission_id": MID,
        "session_id": session_id,
        "agent_role": "researcher",
        "task_id": "t1",
        "packet_sha256": "a" * 64,
        "grant_ids": ["GRANT-1"],
        "tools_invoked": ["hub.read"],
        "evidence_refs": ["doc:1"],
        "started_at": T0,
        "completed_at": T1,
        "status": "COMPLETED",
        "policy_decisions": ["ALLOW research/auth"],
        "prompt_tokens": 1000,
        "completion_tokens": 500,
    }
    args.update(over)
    return args


async def _mission(session: AsyncSession) -> None:
    session.add(
        MissionRow(
            mission_id=MID, title="t", raw_request="r", constraints_json=[], stage="EXECUTION"
        )
    )
    await session.flush()


def _fixture_dict(fixture_id: str = "demo", digest: str | None = None) -> dict[str, Any]:
    def step(n: int, role: str) -> dict[str, Any]:
        return {
            "step_id": f"s{n}",
            "agent_role": role,
            "task_id": f"task-{n}",
            "session_id": f"sess-{n}",
            "objective": f"Do step {n}",
            "expected_output_schema": {"verdict": "string"},
            "allowed_write_scopes": ["notes"],
            "recorded_output": {
                "summary": f"step {n} done",
                "structured_output": {"verdict": "ok"},
                "artifacts_written": ["notes/a.md"],
                "outstanding_items": [],
            },
            "hub_writes": [
                {
                    "zone": "SUMMARY_NOTES",
                    "branch_path": f"research/topic-{n}",
                    "content": f"note {n}",
                    "author_agent_id": f"agent-{n}",
                    "author_role": "RESEARCH_WORKER",
                }
            ],
            "events": [{"event_type": "agent_completed", "payload": {"step": n}}],
            "passport": {
                "packet_sha256": f"{n}" * 64,
                "grant_ids": [f"GRANT-{n}"],
                "tools_invoked": ["hub.read"],
                "evidence_refs": [f"doc:{n}"],
                "started_at": T0.isoformat(),
                "completed_at": T1.isoformat(),
                "status": "COMPLETED",
                "policy_decisions": ["ALLOW"],
                "prompt_tokens": 1000 * n,
                "completion_tokens": 100 * n,
            },
        }

    data: dict[str, Any] = {
        "fixture_id": fixture_id,
        "title": "Demo mission",
        "rate_card": {"prompt_usd_per_1k": "0.003", "completion_usd_per_1k": "0.015"},
        "budget_ceiling_usd": "5.00",
        "expected_trace_digest": digest or "",
        "steps": [step(1, "researcher"), step(2, "verifier")],
    }
    if digest is None:
        data["expected_trace_digest"] = compute_trace_digest(
            RecordedRunFixture.model_validate(data)
        )
    return data


def _write_store(tmp_path: Path, fixture: dict[str, Any]) -> Path:
    path = tmp_path / "fixtures.json"
    path.write_text(json.dumps({"fixtures": [fixture]}), encoding="utf-8")
    return path


async def test_passports_are_ordered_hashed_and_scrubbed(session: AsyncSession) -> None:
    await _mission(session)
    broadcaster = MissionEventBroadcaster()
    service = PassportService(session, RATE, Decimal("5"), broadcaster)
    with broadcaster.subscribe(MID) as queue:
        first = await service.record_passport(**_record_args("s-1"))
        await service.record_passport(
            **_record_args(
                "s-2",
                evidence_refs=["Authorization: Bearer abcdef123456789", "sk-live1234567890"],
                tools_invoked=["api_key=hunter2hunter2"],
            )
        )
        events = [queue.get_nowait().event_type for _ in range(queue.qsize())]
    assert events == ["passport_recorded", "graph.node_updated"] * 2
    listed = await service.list_passports(MID)
    assert [p.session_id for p in listed] == ["s-1", "s-2"]
    assert first.packet_sha256 == "a" * 64
    assert first.token_usage == 1500
    assert first.cost_usd == Decimal("0.010500")
    assert first.grant_ids == ["GRANT-1"]
    blob = json.dumps([p.model_dump(mode="json") for p in listed])
    assert "abcdef123456789" not in blob
    assert "sk-live" not in blob
    assert "hunter2" not in blob
    assert "[REDACTED]" in blob
    assert await service.verify_integrity(MID) == []


async def test_passports_are_append_only(session: AsyncSession) -> None:
    await _mission(session)
    service = PassportService(session, RATE)
    await service.record_passport(**_record_args("s-1"))
    with pytest.raises(PassportAlreadyRecordedError):
        await service.record_passport(**_record_args("s-1", status="FAILED"))
    row = (await session.scalars(select(PassportRow))).first()
    assert row is not None
    row.status = "FAILED"
    with pytest.raises(PassportImmutableError):
        await session.flush()
    session.expire_all()
    with pytest.raises(PassportImmutableError):
        await session.execute(update(PassportRow).values(status="X"))
    with pytest.raises(PassportImmutableError):
        await session.execute(delete(PassportRow))


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    steps=st.lists(
        st.tuples(st.integers(0, 2_000_000), st.integers(0, 2_000_000)), min_size=1, max_size=6
    ),
    prompt_rate=st.decimals(min_value=0, max_value=100, places=6),
    completion_rate=st.decimals(min_value=0, max_value=100, places=6),
)
def test_cost_totals_are_exact_decimal_sums(
    steps: list[tuple[int, int]], prompt_rate: Decimal, completion_rate: Decimal
) -> None:
    rate = ModelRateCard(prompt_usd_per_1k=prompt_rate, completion_usd_per_1k=completion_rate)
    individual = [CostTracker.price(p, c, rate) for p, c in steps]
    assert all(cost == cost.quantize(Decimal("0.000001")) for cost in individual)

    async def run() -> Any:
        engine = create_db_engine("sqlite+aiosqlite:///:memory:")
        await init_db(engine)
        async with create_session_factory(engine)() as session:
            tracker = CostTracker(session)
            summary = None
            for index, (p, c) in enumerate(steps):
                summary = await tracker.record_usage(MID, f"p{index}", p, c, rate)
            assert summary is not None
            ceiling = summary.total_cost_usd
            again = await tracker.summarize(MID, ceiling)
            assert not again.over_budget
            if ceiling > 0:
                assert (await tracker.summarize(MID, ceiling - Decimal("0.000001"))).over_budget
        await engine.dispose()
        return summary

    summary = asyncio.run(run())
    assert summary.total_cost_usd == sum(individual, Decimal(0))
    assert summary.total_prompt_tokens == sum(p for p, _ in steps)


async def test_budget_ceiling_is_enforced_with_an_alert(session: AsyncSession) -> None:
    await _mission(session)
    broadcaster = MissionEventBroadcaster()
    service = PassportService(session, RATE, Decimal("0.02"), broadcaster)
    await service.record_passport(**_record_args("s-1"))  # 0.010500
    with broadcaster.subscribe(MID) as queue:
        with pytest.raises(BudgetExceededError) as caught:
            await service.record_passport(**_record_args("s-2"))  # cumulative 0.021000
        types = [queue.get_nowait().event_type for _ in range(queue.qsize())]
    assert caught.value.summary.total_cost_usd == Decimal("0.021000")
    assert "guardian_alert" in types
    assert (await CostTracker(session).summarize(MID, Decimal("0.02"))).over_budget


async def test_replay_reproduces_trace_with_zero_external_calls(
    session: AsyncSession, tmp_path: Path
) -> None:
    store = _write_store(tmp_path, _fixture_dict())
    broadcaster = MissionEventBroadcaster()
    engine = ReplayEngine(session, broadcaster)
    result = await engine.replay_mission("demo", store)
    assert result.trace_digest_match is True
    assert result.external_calls_made == 0
    assert result.step_count == 2
    assert result.total_cost_usd == Decimal("0.013500")
    passports = await PassportService(session, RATE).list_passports(result.replayed_mission_id)
    assert [p.session_id for p in passports] == ["sess-1", "sess-2"]
    assert sum((p.cost_usd for p in passports), Decimal(0)) == result.total_cost_usd
    assert broadcaster.history_after(result.replayed_mission_id, "none") != []
    second = await engine.replay_mission("demo", store)
    assert second.replayed_mission_id != result.replayed_mission_id
    assert second.trace_digest_match is True


async def test_replay_repeats_even_when_mission_ids_have_gaps(
    session: AsyncSession, tmp_path: Path
) -> None:
    store = _write_store(tmp_path, _fixture_dict())
    for mid in ("replay-demo", "replay-demo-3"):
        session.add(
            MissionRow(
                mission_id=mid, title="t", raw_request="r", constraints_json=[], stage="COMPLETED"
            )
        )
    await session.flush()
    engine = ReplayEngine(session)
    ids = []
    for _ in range(3):
        result = await engine.replay_mission("demo", store)
        assert result.trace_digest_match is True
        assert result.total_cost_usd == Decimal("0.013500")
        ids.append(result.replayed_mission_id)
    assert len(set(ids)) == 3
    assert not {"replay-demo", "replay-demo-3"} & set(ids)


async def test_replay_detects_digest_divergence(session: AsyncSession, tmp_path: Path) -> None:
    store = _write_store(tmp_path, _fixture_dict(digest="0" * 64))
    result = await ReplayEngine(session).replay_mission("demo", store)
    assert result.trace_digest_match is False
    assert result.external_calls_made == 0


async def test_replay_rejects_schema_violations_and_unknown_fixtures(
    session: AsyncSession, tmp_path: Path
) -> None:
    bad = _fixture_dict()
    bad["steps"][0]["recorded_output"]["structured_output"] = {"verdict": 3}
    with pytest.raises(Exception, match="verdict"):
        await ReplayEngine(session).replay_mission("demo", _write_store(tmp_path, bad))
    with pytest.raises(ReplayFixtureNotFoundError):
        await ReplayEngine(session).replay_mission("nope", _write_store(tmp_path, _fixture_dict()))


async def test_offline_guard_refuses_live_transports(session: AsyncSession) -> None:
    engine = ReplayEngine(session)
    for call in (engine.guard.launch_fresh_agent, engine.guard.spawn_run, engine.guard.fetch):
        with pytest.raises(ExternalCallBlockedError):
            await call()
    assert engine.guard.external_calls_made == 0
    assert engine.guard.blocked_attempts == 3


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    db_path = tmp_path / "api.db"
    store = _write_store(tmp_path, _fixture_dict())
    app_settings = Settings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        agents_dir=AGENTS,
        replay_fixture_path=store,
        budget_ceiling_usd=Decimal("5"),
    )
    app = create_app(app_settings)
    app.dependency_overrides[get_gateway_client] = lambda: RecordingGateway(lambda _: {})
    async with app.router.lifespan_context(app):
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "INSERT INTO missions (mission_id, title, raw_request, constraints_json, stage,"
                " clarification_round, created_at, updated_at)"
                " VALUES (?, 't', 'r', '[]', 'EXECUTION', 0, '2026-01-01', '2026-01-01')",
                (MID,),
            )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c


async def test_api_replay_passports_guardian_and_workforce(client: httpx.AsyncClient) -> None:
    replay = await client.post(f"/api/v1/missions/{MID}/replay", json={"fixture_id": "demo"})
    assert replay.status_code == 200
    body = replay.json()
    assert body["trace_digest_match"] is True
    assert body["external_calls_made"] == 0
    replayed = body["replayed_mission_id"]
    passports = await client.get(f"/api/v1/missions/{replayed}/passports")
    assert [p["session_id"] for p in passports.json()] == ["sess-1", "sess-2"]
    assert isinstance(passports.json()[0]["cost_usd"], str)
    guardian = await client.get(f"/api/v1/missions/{replayed}/guardian")
    assert guardian.status_code == 200
    assert guardian.json()["authority"] == "MONITOR-ONLY (NO WRITE ACCESS)"
    assert guardian.json()["cost"]["total_cost_usd"] == body["total_cost_usd"]
    assert (await client.get(f"/api/v1/missions/{MID}/workforce")).json() == []
    missing = await client.post(f"/api/v1/missions/{MID}/replay", json={"fixture_id": "nope"})
    assert missing.status_code == 404
    assert (await client.get("/api/v1/missions/ghost/passports")).status_code == 404


async def test_api_execution_view_reports_c_max_and_worktrees(client: httpx.AsyncClient) -> None:
    empty = (await client.get(f"/api/v1/missions/{MID}/execution")).json()
    assert empty["c_max"] is None
    assert empty["worktrees"] == []
    async with get_session_factory()() as s:
        s.add(
            ExecutionScheduleRow(
                schedule_id="sch-1",
                mission_id=MID,
                arch_version=1,
                c_max=3,
                schedule_json={"waves": [{"wave_index": 0, "task_ids": ["t1"]}]},
            )
        )
        s.add(
            WorktreeLeaseRow(
                lease_id="l1",
                mission_id=MID,
                task_id="t1",
                arch_version=1,
                worktree_path="/data/worktrees/t1",
                branch_name="task/t1",
                base_commit="abc",
                owned_paths=["backend/x"],
                status="ACTIVE",
            )
        )
        await s.commit()
    view = (await client.get(f"/api/v1/missions/{MID}/execution")).json()
    assert view["c_max"] == 3
    assert view["active_workers"] == 1
    assert view["waves"][0]["task_ids"] == ["t1"]
    assert view["worktrees"][0]["branch_name"] == "task/t1"
