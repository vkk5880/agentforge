"""Protected M1 baseline. Changes require an approved TEST_CHANGE issue."""

import ast
import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from backend.agent_runtime import FreshAgentLauncher, OutputValidationError, load_role_manifest
from backend.agent_runtime.role_policy import ROLES
from backend.contracts import (
    AgentExecutionResult,
    AgentRunStatus,
    AgentTaskPacket,
    MissionCreateRequest,
    MissionStage,
    SpawnRunFlags,
)
from backend.db import create_db_engine, create_session_factory, init_db
from backend.mission_engine import MissionController
from tests.fixtures.fake_gateway import RecordingGateway
from tests.fixtures.fake_launcher import FakeFreshLauncher

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
AGENTS = ROOT / "agents"
RUNTIME = BACKEND / "agent_runtime"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")


def _py_files() -> list[Path]:
    return sorted(p for p in BACKEND.rglob("*.py"))


def _parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _fail(path: Path, node: ast.AST, msg: str) -> str:
    return f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', 0)}: {msg}"


# ----- flag and result invariants -----


@pytest.mark.parametrize("flag", FLAGS)
def test_spawn_flags_reject_true(flag: str) -> None:
    assert getattr(SpawnRunFlags(), flag) is False
    with pytest.raises(ValidationError):
        SpawnRunFlags(**{flag: True})


def test_result_rejects_unterminated_session() -> None:
    base: dict[str, Any] = {
        "run_id": "r",
        "packet_id": "p",
        "mission_id": "m",
        "task_id": "t",
        "agent_role": "master",
        "status": AgentRunStatus.COMPLETED,
        "summary": "s",
        "structured_output": {},
        "artifacts_written": [],
        "outstanding_items": [],
        "spawn_flags": SpawnRunFlags(),
    }
    assert AgentExecutionResult(**base, session_terminated=True).session_terminated is True
    with pytest.raises(ValidationError):
        AgentExecutionResult(**base, session_terminated=False)


# ----- AST boundary scan -----


def test_no_spawn_continue_in_backend() -> None:
    problems: list[str] = []
    for path in _py_files():
        for node in ast.walk(_parse(path)):
            names = {
                getattr(node, "attr", None),
                getattr(node, "id", None),
                getattr(node, "arg", None),
                getattr(node, "name", None),
            }
            if "spawn_continue" in names:
                problems.append(_fail(path, node, "spawn_continue is forbidden"))
    assert not problems, "\n".join(problems)


def test_no_test_or_mock_imports_in_backend() -> None:
    problems: list[str] = []
    for path in _py_files():
        for node in ast.walk(_parse(path)):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for mod in mods:
                root = mod.split(".")[0]
                if root in {"pytest", "mock", "hypothesis"} or mod.startswith("unittest.mock"):
                    problems.append(_fail(path, node, f"test import {mod!r} in production code"))
            if isinstance(node, ast.ClassDef) and re.match(r"(Mock|Fake|Stub)", node.name):
                problems.append(_fail(path, node, f"mock-like class {node.name}"))
    assert not problems, "\n".join(problems)


def test_kiro_bridge_and_spawn_run_confined_to_agent_runtime() -> None:
    problems: list[str] = []
    for path in _py_files():
        if RUNTIME in path.parents:
            continue
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.ImportFrom) and node.module and "kiro_bridge" in node.module:
                problems.append(_fail(path, node, "imports kiro_bridge outside agent_runtime"))
            if isinstance(node, ast.Import) and any("kiro_bridge" in a.name for a in node.names):
                problems.append(_fail(path, node, "imports kiro_bridge outside agent_runtime"))
            if isinstance(node, ast.ImportFrom) and any(
                a.name == "kiro_bridge" for a in node.names
            ):
                problems.append(_fail(path, node, "imports kiro_bridge outside agent_runtime"))
            if isinstance(node, ast.Attribute) and node.attr == "spawn_run":
                problems.append(_fail(path, node, "spawn_run used outside agent_runtime"))
            if isinstance(node, ast.Name) and node.id == "KiroGatewayClientProtocol":
                problems.append(_fail(path, node, "gateway protocol used outside agent_runtime"))
    assert not problems, "\n".join(problems)


def test_no_canary_tokens_in_production_dirs() -> None:
    problems = [
        f"{p.relative_to(ROOT)}: CANARY- token"
        for p in [*_py_files(), *sorted(AGENTS.glob("*.json")), ROOT / "app.json"]
        if "CANARY-" in p.read_text(encoding="utf-8")
    ]
    assert not problems, "\n".join(problems)


# ----- manifests and pins -----


def test_manifests_parse_and_declare_fresh_policy() -> None:
    app = json.loads((ROOT / "app.json").read_text())
    for key in ("name", "version", "displayName", "description", "agents"):
        assert key in app
    for key in ("backend", "permissions"):
        assert key in app
    assert app["name"] == "agentforge"
    assert app["backend"]["healthCheck"] == "/api/v1/health"
    assert app["permissions"]["spawn"] is True
    assert sorted(app["agents"]) == [f"agents/{r}.json" for r in sorted(ROLES)]
    for role in ROLES:
        data = json.loads((AGENTS / f"{role}.json").read_text())
        assert set(data) == {"name", "model", "description", "prompt", "tools"}
        assert data["name"] == role
        # The isolation policy is backend-owned and identical for every role.
        manifest = load_role_manifest(AGENTS, role)
        assert manifest.execution_mode == "one_shot_fresh"
        assert manifest.context_policy.model_dump() == dict.fromkeys(FLAGS, False)
        assert manifest.allow_session_continuation is False


def test_agent_files_cannot_carry_isolation_overrides(tmp_path: Path) -> None:
    from backend.agent_runtime import SessionIsolationViolationError

    data = json.loads((AGENTS / "master.json").read_text())
    for extra in ("contextPolicy", "allowSessionContinuation", "executionMode"):
        (tmp_path / "master.json").write_text(json.dumps({**data, extra: True}))
        with pytest.raises(SessionIsolationViolationError):
            load_role_manifest(tmp_path, "master")


def test_all_python_dependencies_exactly_pinned() -> None:
    pin = re.compile(r"^[A-Za-z0-9_.\-\[\]]+==[0-9][A-Za-z0-9_.+!]*$")
    reqs = [
        ln.strip()
        for ln in (ROOT / "requirements.txt").read_text().splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    deps = [*pyproject["project"]["dependencies"], *pyproject["build-system"]["requires"]]
    for line in [*reqs, *deps]:
        assert pin.match(line), f"not exactly pinned: {line}"


# ----- behavior -----


def _packet(role: str, schema: dict[str, Any]) -> AgentTaskPacket:
    return AgentTaskPacket(
        packet_id="p",
        mission_id="m",
        task_id="t",
        agent_role=role,
        role_instructions="x",
        objective="y",
        authorized_notes=[],
        evidence_refs=[],
        charter_constraints=[],
        expected_output_schema=schema,
        allowed_write_scopes=[],
        untrusted_sources=[],
    )


async def test_launcher_terminates_on_success_and_on_validation_failure() -> None:
    ok = RecordingGateway()
    await FreshAgentLauncher(ok, AGENTS).launch_fresh_agent(_packet("master", {}))
    assert ok.terminated == ok.sessions and len(ok.sessions) == 1

    bad = RecordingGateway(lambda _r: {"summary": "s", "structured_output": {}})
    with pytest.raises(OutputValidationError):
        await FreshAgentLauncher(bad, AGENTS).launch_fresh_agent(_packet("master", {"k": "string"}))
    assert bad.terminated == bad.sessions and len(bad.sessions) == 1


async def test_charter_versions_are_immutable_across_reapproval() -> None:
    engine = create_db_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        async with create_session_factory(engine)() as session:
            ctl = MissionController(session, FakeFreshLauncher([[]]), 3)
            rec = await ctl.create_mission(
                MissionCreateRequest(title="T", raw_request="Build a thing")
            )
            mid = rec.mission_id
            v1 = (await ctl.approve_charter(mid, "alice")).charter
            assert v1 is not None and v1.version == 1
            await ctl.transition_stage(mid, MissionStage.AWAITING_CHARTER_APPROVAL)
            v2 = (await ctl.approve_charter(mid, "bob")).charter
            assert v2 is not None and v2.version == 2
            # version 1 remains exactly as approved by alice
            from sqlalchemy import select

            from backend.db import MissionCharterVersionRow

            rows = (
                (
                    await session.execute(
                        select(MissionCharterVersionRow).order_by(MissionCharterVersionRow.version)
                    )
                )
                .scalars()
                .all()
            )
            assert [r.version for r in rows] == [1, 2]
            assert rows[0].charter_json["approved_by"] == "alice"
            assert rows[1].charter_json["approved_by"] == "bob"
    finally:
        await engine.dispose()
