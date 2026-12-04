import ast
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.agent_runtime import FreshAgentLauncher, KiroSpawnRequest
from backend.config import Settings
from backend.contracts.issues import (
    IssueCreate,
    IssueSeverity,
    IssueStatus,
    IssueTransitionRequest,
    IssueType,
)
from backend.db.models import MissionRow
from backend.issue_hub import IssueHubRepository
from backend.monitoring import ModelRateCard, PassportService
from mcp_server import AgentForgeMCPTools, create_mcp_server
from tests.fixtures.fake_gateway import RecordingGateway

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ROOT / "agents"
TOOLS = {"list_missions", "start_mission", "get_mission_trace", "list_open_issues"}


def responder(request: KiroSpawnRequest) -> dict[str, Any]:
    return {
        "summary": "clarified",
        "structured_output": {
            "questions": [{"question_id": "q1", "question": "Which stack?", "rationale": "needed"}],
            "ready_for_charter": False,
        },
    }


@pytest.fixture
async def server(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> AsyncIterator[tuple[FastMCP, RecordingGateway]]:
    gateway = RecordingGateway(responder)
    launcher = FreshAgentLauncher(gateway, AGENTS)
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'm.db'}", budget_ceiling_usd=Decimal("5")
    )
    yield create_mcp_server(AgentForgeMCPTools(session_factory, launcher, settings)), gateway


async def call(server: FastMCP, name: str, args: dict[str, Any]) -> Any:
    result = await server.call_tool(name, args)
    if isinstance(result, tuple):
        return result[1].get("result", result[1])
    if isinstance(result, dict):
        return result.get("result", result)
    return json.loads(result[0].text)  # type: ignore[union-attr]


async def seed_mission(
    factory: async_sessionmaker[AsyncSession], mission_id: str, stage: str = "EXECUTION"
) -> None:
    async with factory() as s:
        s.add(
            MissionRow(
                mission_id=mission_id,
                title=mission_id,
                raw_request="r",
                constraints_json=[],
                stage=stage,
            )
        )
        await s.commit()


async def test_exactly_four_tools_with_strict_schemas(
    server: tuple[FastMCP, RecordingGateway],
) -> None:
    mcp, _ = server
    assert mcp.name == "agentforge-mission-intelligence"
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == TOOLS
    assert tools["list_missions"].inputSchema["properties"]["limit"]["maximum"] == 100
    assert tools["start_mission"].inputSchema["required"] == ["objective"]
    assert tools["get_mission_trace"].inputSchema["required"] == ["mission_id"]
    assert "mandatory_only" in tools["list_open_issues"].inputSchema["properties"]


async def test_start_mission_delegates_to_the_controller(
    server: tuple[FastMCP, RecordingGateway],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mcp, gateway = server
    started = await call(
        mcp, "start_mission", {"objective": "Build a shop", "constraints": ["Use Python"]}
    )
    assert started["stage"] == "CLARIFYING"
    assert started["charter_status"] == "NONE"
    assert [r.role for r in gateway.requests] == ["clarifier"]
    listed = await call(mcp, "list_missions", {})
    assert [m["mission_id"] for m in listed] == [started["mission_id"]]
    with pytest.raises(ToolError):
        await mcp.call_tool("start_mission", {"objective": "   "})
    with pytest.raises(ToolError):
        await mcp.call_tool("start_mission", {"objective": "x" * 4001})
    assert len(gateway.requests) == 1


async def test_list_missions_filters_and_bounds_limit(
    server: tuple[FastMCP, RecordingGateway],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mcp, _ = server
    for n in range(3):
        await seed_mission(session_factory, f"m{n}", "EXECUTION")
    await seed_mission(session_factory, "done", "COMPLETED")
    assert len(await call(mcp, "list_missions", {"status_filter": "EXECUTION"})) == 3
    assert len(await call(mcp, "list_missions", {"limit": 2})) == 2
    assert [
        m["mission_id"] for m in await call(mcp, "list_missions", {"status_filter": "COMPLETED"})
    ] == ["done"]
    for bad in (0, -1, 101):
        with pytest.raises(ToolError):
            await mcp.call_tool("list_missions", {"limit": bad})


async def test_open_issues_filter_matches_the_issue_hub(
    server: tuple[FastMCP, RecordingGateway],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mcp, _ = server
    await seed_mission(session_factory, "m1")
    async with session_factory() as s:
        repo = IssueHubRepository(s)
        for sev in (IssueSeverity.MANDATORY, IssueSeverity.OPTIONAL, IssueSeverity.INFORMATIONAL):
            await repo.open_issue(
                "m1",
                IssueCreate(
                    issue_type=IssueType.RESEARCH_GAP,
                    severity=sev,
                    title=f"{sev.value} issue",
                    description="d",
                ),
                "a",
                "r",
                "QA_SECURITY",
            )
        waived = await repo.open_issue(
            "m1",
            IssueCreate(issue_type=IssueType.RESEARCH_GAP, title="closed", description="d"),
            "a",
            "r",
            "QA_SECURITY",
        )
        await repo.transition_issue(
            "m1",
            waived.issue_id,
            IssueTransitionRequest(
                to_status=IssueStatus.WAIVED,
                actor_agent_id="master",
                actor_run_id="m",
                actor_role="MASTER",
                waiver_reason="out of scope",
                user_approved=True,
            ),
        )
        await s.commit()
    everything = await call(mcp, "list_open_issues", {"mission_id": "m1"})
    mandatory = await call(mcp, "list_open_issues", {"mission_id": "m1", "mandatory_only": True})
    assert len(everything) == 3
    assert [i["severity"] for i in mandatory] == ["MANDATORY"]
    with pytest.raises(ToolError):
        await mcp.call_tool("list_open_issues", {"mission_id": "ghost"})


async def test_trace_reports_passports_issues_and_decimal_cost(
    server: tuple[FastMCP, RecordingGateway],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    mcp, _ = server
    await seed_mission(session_factory, "m1")
    async with session_factory() as s:
        service = PassportService(
            s,
            ModelRateCard(
                prompt_usd_per_1k=Decimal("0.003"), completion_usd_per_1k=Decimal("0.015")
            ),
        )
        for n in (1, 2):
            await service.record_passport(
                "m1",
                f"sess-{n}",
                "researcher",
                f"t{n}",
                "b" * 64,
                [],
                [],
                ["token=supersecretvalue"],
                datetime(2026, 1, 1, tzinfo=UTC),
                datetime(2026, 1, 1, 0, 1, tzinfo=UTC),
                "COMPLETED",
                [],
                1000,
                500,
            )
        await s.commit()
    trace = await call(mcp, "get_mission_trace", {"mission_id": "m1"})
    assert trace["stage"] == "EXECUTION"
    assert [p["session_id"] for p in trace["passports"]] == ["sess-1", "sess-2"]
    assert trace["cost_summary"]["total_cost_usd"] == "0.021000"
    assert trace["issues_summary"]["total"] == 0
    assert "supersecretvalue" not in json.dumps(trace)
    with pytest.raises(ToolError):
        await mcp.call_tool("get_mission_trace", {"mission_id": "ghost"})


def test_mcp_server_has_no_direct_database_access() -> None:
    for path in (ROOT / "mcp_server").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                if root == "sqlalchemy":
                    assert {a.name for a in node.names} <= {"AsyncSession", "async_sessionmaker"}
                assert not node.module.startswith("backend.db.models")
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"execute", "add", "delete", "merge", "scalar", "scalars"}
