"""Milestone M2 checkpoint gate. Runs gates M2-G01..M2-G07 and stops at the first failure."""

import ast
import importlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
AGENTS = ROOT / "agents"
SCANNED = ("knowledge_hub", "permissions", "issue_hub", "api", "contracts")
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
SCHEMA_FIELDS = (
    "outcome",
    "rationale",
    "alternative_summary_path",
    "approved_read_prefixes",
    "approved_write_prefixes",
)
REQUIRED_FILES = (
    "backend/contracts/permissions.py",
    "backend/contracts/issues.py",
    "backend/knowledge_hub/__init__.py",
    "backend/knowledge_hub/repository.py",
    "backend/knowledge_hub/summary_notes.py",
    "backend/knowledge_hub/agent_logs.py",
    "backend/knowledge_hub/shared_watchlist.py",
    "backend/knowledge_hub/research_requests.py",
    "backend/knowledge_hub/access_control.py",
    "backend/permissions/__init__.py",
    "backend/permissions/permission_reviewer.py",
    "backend/permissions/policy_enforcer.py",
    "backend/issue_hub/__init__.py",
    "backend/issue_hub/repository.py",
    "backend/issue_hub/router.py",
    "backend/issue_hub/stage_gate.py",
    "backend/api/hub.py",
    "backend/api/issues.py",
    "backend/api/permissions.py",
    "agents/permission-agent.json",
    "agents/verifier.json",
    "tests/baseline/test_m2_governance_invariants.py",
)
UNIT_TESTS = (
    "tests/unit/test_knowledge_repository.py",
    "tests/unit/test_watchlist_and_requests.py",
    "tests/unit/test_capability_acl.py",
    "tests/unit/test_issue_lifecycle.py",
)
INTEGRATION_TESTS = (
    "tests/integration/test_permission_workflow.py",
    "tests/integration/test_master_issue_gate.py",
    "tests/integration/test_hub_issue_permission_api.py",
)
CONTRACT_SYMBOLS: dict[str, list[str]] = {
    "backend.knowledge_hub": [
        "KnowledgeHubRepository",
        "SummaryNoteService",
        "AgentLogService",
        "SharedWatchlistService",
        "CrossAgentRequestQueue",
        "CapabilityACLEngine",
        "PermissionDeniedError",
        "RequestAlreadyClaimedError",
    ],
    "backend.contracts.permissions": [
        "HubZone",
        "AgentRole",
        "AccessAction",
        "CapabilityGrant",
        "CapabilityGrantCreate",
        "AccessCheckRequest",
        "AccessCheckDecision",
        "PermissionOutcome",
        "PermissionRequest",
        "PermissionDecisionRecord",
    ],
    "backend.permissions": [
        "PermissionReviewService",
        "BackendPolicyEnforcer",
        "SensitivePolicyViolationError",
    ],
    "backend.contracts.issues": [
        "IssueStatus",
        "IssueSeverity",
        "IssueType",
        "IssueCreate",
        "IssueRecord",
        "IssueTransitionRequest",
        "IssueRouteDecision",
    ],
    "backend.issue_hub": [
        "IssueHubRepository",
        "SpecialistIssueRouter",
        "IllegalIssueTransitionError",
        "SelfResolutionForbiddenError",
        "MasterStageIssueGate",
        "StageGateEvaluation",
        "IssueVerificationResult",
        "StageGateBlockedError",
    ],
    "backend.api.hub": ["router"],
    "backend.api.issues": ["router"],
    "backend.api.permissions": ["router"],
}
ROUTES: set[tuple[str, str]] = {
    ("POST", "/api/v1/hub/{mission_id}/artifacts"),
    ("GET", "/api/v1/hub/{mission_id}/artifacts"),
    ("POST", "/api/v1/hub/{mission_id}/summaries"),
    ("GET", "/api/v1/hub/{mission_id}/summaries"),
    ("POST", "/api/v1/hub/{mission_id}/watchlist"),
    ("GET", "/api/v1/hub/{mission_id}/watchlist"),
    ("POST", "/api/v1/hub/{mission_id}/requests"),
    ("POST", "/api/v1/hub/{mission_id}/requests/{request_id}/claim"),
    ("GET", "/api/v1/hub/{mission_id}/requests"),
    ("POST", "/api/v1/hub/{mission_id}/logs"),
    ("GET", "/api/v1/hub/{mission_id}/logs"),
    ("POST", "/api/v1/issues/{mission_id}"),
    ("GET", "/api/v1/issues/{mission_id}"),
    ("POST", "/api/v1/issues/{mission_id}/{issue_id}/triage"),
    ("POST", "/api/v1/issues/{mission_id}/{issue_id}/transition"),
    ("POST", "/api/v1/issues/{mission_id}/{issue_id}/verify"),
    ("POST", "/api/v1/issues/{mission_id}/gates/{target_stage}"),
    ("POST", "/api/v1/permissions/{mission_id}/requests"),
    ("GET", "/api/v1/permissions/{mission_id}/decisions"),
    ("POST", "/api/v1/permissions/{mission_id}/grants/expire"),
}
BAD_WORDS = re.compile(r"\b(mock|magicmock|dummy|stub|bypass|backdoor|fake[_-]?grant)\w*", re.I)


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


def _load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"{_rel(path)} unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError(f"{_rel(path)} must be a JSON object")
    return data


def gate_files_and_manifest() -> None:
    errors = [f"missing file: {f}" for f in REQUIRED_FILES if not (ROOT / f).is_file()]
    if errors:
        raise GateError("\n".join(errors))
    for role in ("permission-agent", "verifier"):
        _load_manifest(AGENTS / f"{role}.json")
        errors += _policy_problems(role, f"agents/{role}.json")
    text = str(_load_manifest(AGENTS / "permission-agent.json").get("prompt", ""))
    errors += [
        f"permission-agent.json does not describe {f!r}" for f in SCHEMA_FIELDS if f not in text
    ]
    if errors:
        raise GateError("\n".join(errors))


def gate_hygiene() -> None:
    errors: list[str] = []
    files = [p for d in SCANNED for p in sorted((BACKEND / d).rglob("*.py"))]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text, filename=str(path))):
            where = f"{_rel(path)}:{getattr(node, 'lineno', 0)}"
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or "", *(a.name for a in node.names)]
            errors += [
                f"{where}: test import {m!r} in production code"
                for m in mods
                if m.split(".")[0] in {"pytest", "mock", "hypothesis"}
                or m.startswith("unittest.mock")
            ]
            if isinstance(node, ast.ClassDef) and re.match(r"(Mock|Fake|Stub)", node.name):
                errors.append(f"{where}: mock-like class {node.name}")
        for lineno, line in enumerate(text.splitlines(), 1):
            if BAD_WORDS.search(line):
                errors.append(f"{_rel(path)}:{lineno}: mock/bypass wording: {line.strip()[:80]}")
    for path in sorted(AGENTS.glob("*.json")):
        text = path.read_text(encoding="utf-8")
        if "CANARY-" in text or BAD_WORDS.search(text):
            errors.append(f"{_rel(path)}: mock, bypass or canary content in manifest")
    if errors:
        raise GateError("\n".join(errors))


def _run(*args: str, label: str | None = None) -> None:
    command = [sys.executable, "-m", *args]
    print(f"    $ {label or ' '.join(('python', '-m', *args))}", flush=True)
    started = time.monotonic()
    proc = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
    print(f"      ({time.monotonic() - started:.1f}s, exit {proc.returncode})", flush=True)
    if proc.returncode != 0:
        raise GateError((proc.stdout + proc.stderr).strip()[-4000:])


def gate_static() -> None:
    _run(
        "ruff",
        "check",
        "backend",
        "scripts/verify_m2.py",
        "tests/unit",
        "tests/integration",
        "tests/baseline",
    )
    _run("mypy", "--strict", "backend", "scripts/verify_m2.py")


def gate_unit() -> None:
    _run("pytest", *UNIT_TESTS, "-q")


def gate_integration() -> None:
    _run("pytest", *INTEGRATION_TESTS, "-q")


def gate_baseline() -> None:
    _run("pytest", "tests/baseline/", "-q")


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
        paths = importlib.import_module("backend.main").app.openapi()["paths"]
        found = {(m.upper(), path) for path, ops in paths.items() for m in ops}
        errors += [f"route missing: {m} {p}" for m, p in sorted(ROUTES - found)]
    if errors:
        raise GateError("\n".join(errors))


GATES: list[tuple[str, str, Callable[[], None]]] = [
    ("M2-G01", "required files and manifests", gate_files_and_manifest),
    ("M2-G02", "zero-mock production hygiene", gate_hygiene),
    ("M2-G03", "ruff and mypy --strict", gate_static),
    ("M2-G04", "contract symbols and routes", gate_contracts),
    ("M2-G05", "M2 unit tests", gate_unit),
    ("M2-G06", "M2 integration tests", gate_integration),
    ("M2-G07", "M1 + M2 protected baseline", gate_baseline),
]


def run_m2_gate(emit_json: bool = False) -> int:
    results: list[dict[str, str]] = []
    code = 0
    for gate_id, label, fn in GATES:
        print(f"{gate_id} {label}", flush=True)
        try:
            fn()
            results.append({"id": gate_id, "label": label, "status": "PASS"})
        except GateError as exc:
            results.append({"id": gate_id, "label": label, "status": "FAIL"})
            print(f"\n{gate_id} failed:\n{exc}\n", file=sys.stderr)
            code = 1
            break
    if emit_json:
        print(json.dumps({"results": results, "passed": code == 0}, indent=2))
    else:
        print("\nM2 checkpoint")
        for r in results:
            print(f"  {r['id']}  {r['status']:<4}  {r['label']}")
        print("RESULT:", "PASS" if code == 0 else "FAIL")
    return code


def main() -> int:
    return run_m2_gate("--json" in sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
