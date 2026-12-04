"""Milestone M1 checkpoint gate. Runs gates M1-G01..M1-G08 and stops at the first failure."""

import ast
import importlib
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENTS = ROOT / "agents"
RUNTIME = BACKEND / "agent_runtime"

PIN = re.compile(r"^[A-Za-z0-9_.\-\[\]]+==[0-9][A-Za-z0-9_.+!]*$")
APP_KEYS = ("name", "version", "displayName", "description", "agents", "backend", "permissions")
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")

CONTRACT_SYMBOLS: dict[str, list[str]] = {
    "backend.config": ["Settings", "get_settings"],
    "backend.contracts.mission": [
        "MissionStage",
        "ClarificationQuestion",
        "ClarificationAnswer",
        "MissionCharter",
        "MissionCreateRequest",
        "MissionRecordResponse",
    ],
    "backend.contracts.agent_packet": [
        "AuthorizedNoteSlice",
        "UntrustedContentItem",
        "SpawnRunFlags",
        "AgentTaskPacket",
        "AgentRunStatus",
        "AgentExecutionResult",
    ],
    "backend.db.engine": [
        "create_db_engine",
        "create_session_factory",
        "init_db",
        "get_db_session",
    ],
    "backend.db.models": [
        "Base",
        "MissionRow",
        "MissionCharterVersionRow",
        "ClarificationTurnRow",
        "AgentRunAuditRow",
    ],
    "backend.mission_engine.state_machine": [
        "ALLOWED_STAGE_TRANSITIONS",
        "validate_stage_transition",
        "InvalidStageTransitionError",
    ],
    "backend.mission_engine.clarification": [
        "ClarificationDraftResult",
        "ClarificationCoordinator",
    ],
    "backend.mission_engine.controller": ["MissionController", "AgentLauncherProtocol"],
    "backend.agent_runtime.context_firewall": [
        "ContextFirewall",
        "SanitizedPromptEnvelope",
        "ContextViolationError",
    ],
    "backend.agent_runtime.output_validator": ["OutputValidator", "OutputValidationError"],
    "backend.agent_runtime.kiro_bridge": [
        "KiroSpawnRequest",
        "KiroRawRunResponse",
        "KiroGatewayClientProtocol",
        "HttpKiroGatewayClient",
    ],
    "backend.agent_runtime.fresh_launcher": [
        "FreshAgentLauncher",
        "RoleManifest",
        "SessionIsolationViolationError",
    ],
    "backend.api.missions": ["router"],
    "backend.main": ["create_app", "app"],
}
ROUTES: set[tuple[str, str]] = {
    ("GET", "/api/v1/health"),
    ("POST", "/api/v1/missions"),
    ("GET", "/api/v1/missions"),
    ("GET", "/api/v1/missions/{mission_id}"),
    ("POST", "/api/v1/missions/{mission_id}/clarify"),
    ("POST", "/api/v1/missions/{mission_id}/approve-charter"),
}


class GateError(Exception):
    pass


def _policy_problems(role: str, label: str) -> list[str]:
    """Check the agent file and the backend-owned role policy through the real loader."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from backend.agent_runtime import load_role_manifest

    try:
        manifest = load_role_manifest(AGENTS, role)
    except Exception as exc:  # noqa: BLE001 - any load failure is a gate failure
        return [f"{label} is not a valid one-shot fresh role manifest: {exc}"]
    problems: list[str] = []
    if manifest.execution_mode != "one_shot_fresh":
        problems.append(f"{label} is not a one-shot fresh role manifest")
    if manifest.context_policy.model_dump() != dict.fromkeys(FLAGS, False):
        problems.append(f"{label} context policy must set all flags to false")
    if manifest.allow_session_continuation is not False:
        problems.append(f"{label} must forbid session continuation")
    return problems


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def gate_manifests_and_pins() -> None:
    errors: list[str] = []
    try:
        app = json.loads((ROOT / "app.json").read_text(encoding="utf-8"))
        errors += [f"app.json missing key {k!r}" for k in APP_KEYS if k not in app]
        for role in ("master", "clarifier"):
            json.loads((AGENTS / f"{role}.json").read_text(encoding="utf-8"))
            errors += _policy_problems(role, f"agents/{role}.json")
    except (OSError, ValueError) as exc:
        errors.append(f"manifest unreadable: {exc}")
    lines = [
        ln.strip()
        for ln in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lines += pyproject["project"]["dependencies"] + pyproject["build-system"]["requires"]
    errors += [f"not exactly pinned with ==: {ln}" for ln in lines if not PIN.match(ln)]
    if errors:
        raise GateError("\n".join(errors))


def _py_files() -> list[Path]:
    return sorted(BACKEND.rglob("*.py"))


def gate_boundaries() -> None:
    errors: list[str] = []
    for path in _py_files():
        in_runtime = RUNTIME in path.parents
        text = path.read_text(encoding="utf-8")
        if "CANARY-" in text:
            errors.append(f"{_rel(path)}: CANARY- token in production code")
        for node in ast.walk(ast.parse(text, filename=str(path))):
            where = f"{_rel(path)}:{getattr(node, 'lineno', 0)}"
            names = {getattr(node, a, None) for a in ("attr", "id", "arg", "name")}
            if "spawn_continue" in names:
                errors.append(f"{where}: spawn_continue is forbidden")
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or "", *(a.name for a in node.names)]
            for mod in mods:
                if mod.split(".")[0] in {"pytest", "mock", "hypothesis"} or mod.startswith(
                    "unittest.mock"
                ):
                    errors.append(f"{where}: test import {mod!r} in production code")
                if "kiro_bridge" in mod and not in_runtime:
                    errors.append(f"{where}: kiro_bridge imported outside agent_runtime")
            if isinstance(node, ast.ClassDef) and re.match(r"(Mock|Fake|Stub)", node.name):
                errors.append(f"{where}: mock-like class {node.name}")
            if not in_runtime:
                if isinstance(node, ast.Attribute) and node.attr == "spawn_run":
                    errors.append(f"{where}: spawn_run used outside agent_runtime")
                if isinstance(node, ast.Name) and node.id == "KiroGatewayClientProtocol":
                    errors.append(f"{where}: gateway protocol used outside agent_runtime")
    for path in sorted(AGENTS.glob("*")):
        if "CANARY-" in path.read_text(encoding="utf-8"):
            errors.append(f"{_rel(path)}: CANARY- token in agents")
    if errors:
        raise GateError("\n".join(errors))


def _run(*args: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise GateError((proc.stdout + proc.stderr).strip()[-4000:])


def gate_ruff() -> None:
    _run("ruff", "check", "backend", "scripts", "tests")


def gate_mypy() -> None:
    _run("mypy", "--strict", "backend", "scripts/verify_m1.py")


def gate_unit() -> None:
    _run("pytest", "tests/unit", "-q")


def gate_canary() -> None:
    _run("pytest", "tests/integration/test_canary_context_isolation.py", "-q")


def gate_baseline() -> None:
    _run("pytest", "tests/baseline/test_m1_isolation_invariants.py", "-q")


def gate_contracts() -> None:
    sys.path.insert(0, str(ROOT))
    errors: list[str] = []
    for module, symbols in CONTRACT_SYMBOLS.items():
        try:
            mod = importlib.import_module(module)
        except Exception as exc:
            errors.append(f"{module}: import failed: {exc}")
            continue
        errors += [f"{module}.{s} missing" for s in symbols if not hasattr(mod, s)]
    if not errors:
        app = importlib.import_module("backend.main").app
        paths = app.openapi()["paths"]
        found = {(m.upper(), path) for path, ops in paths.items() for m in ops}
        errors += [f"route missing: {m} {p}" for m, p in sorted(ROUTES - found)]
    if errors:
        raise GateError("\n".join(errors))


GATES: list[tuple[str, str, Callable[[], None]]] = [
    ("M1-G01", "manifests and == pins", gate_manifests_and_pins),
    ("M1-G02", "boundary and hygiene scan", gate_boundaries),
    ("M1-G03", "ruff check", gate_ruff),
    ("M1-G04", "mypy --strict", gate_mypy),
    ("M1-G05", "unit tests", gate_unit),
    ("M1-G06", "canary context isolation", gate_canary),
    ("M1-G07", "protected baseline", gate_baseline),
    ("M1-G08", "contract symbols and routes", gate_contracts),
]


def main() -> int:
    results: list[tuple[str, str, str]] = []
    code = 0
    for gate_id, label, fn in GATES:
        try:
            fn()
            results.append((gate_id, label, "PASS"))
        except GateError as exc:
            results.append((gate_id, label, "FAIL"))
            print(f"\n{gate_id} failed:\n{exc}\n", file=sys.stderr)
            code = 1
            break
    print("\nM1 checkpoint")
    for gate_id, label, status in results:
        print(f"  {gate_id}  {status:<4}  {label}")
    print("RESULT:", "PASS" if code == 0 else "FAIL")
    return code


if __name__ == "__main__":
    sys.exit(main())
