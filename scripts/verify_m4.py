"""Milestone M4 checkpoint gate. Six fail-fast stages after the prior milestone gates."""

import ast
import importlib
import inspect
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "agents"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
M4_PACKAGES = ("backend/architect", "backend/orchestration", "backend/verification")
M4_SOURCES = (*M4_PACKAGES, "backend/api/tasks.py", "backend/contracts/architecture.py")
M4_FILES = (
    "backend/contracts/architecture.py",
    "backend/architect/__init__.py",
    "backend/architect/architect_engine.py",
    "backend/architect/change_control.py",
    "backend/orchestration/__init__.py",
    "backend/orchestration/implementation_planner.py",
    "backend/orchestration/dependency_graph.py",
    "backend/orchestration/task_splitter.py",
    "backend/orchestration/ai_scheduler.py",
    "backend/orchestration/backend_scheduler.py",
    "backend/orchestration/worker_allocator.py",
    "backend/verification/__init__.py",
    "backend/verification/baseline_guard.py",
    "backend/verification/hierarchical_qa.py",
    "backend/api/tasks.py",
    "scripts/verify_m4.py",
)
# manifest role -> structured_output fields or keywords its instructions must describe
MANIFESTS: dict[str, tuple[str, ...]] = {
    "architect": ("modules", "contract_edges", "verdict", "PASS", "FAIL", "APPROVE", "REJECT"),
    "implementation-planner": ("sections", "owned_directories", "acceptance_gates", "plan-fix"),
    "task-splitter": (
        "task_id",
        "group_id",
        "owned_paths",
        "read_scopes",
        "depends_on",
        "estimated_minutes",
        "acceptance_criteria",
    ),
    "ai-scheduler": ("waves", "worker_role", "risk"),
    "implementer": ("status", "BLOCKED", "issue_type", "tests/baseline", "artifacts_written"),
    "qa-agent": ("passed", "findings", "read-only"),
    "security-agent": ("passed", "findings", "read-only"),
    "group-handler": ("passed", "findings", "read-only"),
    "integration-qa": ("passed", "findings", "read-only"),
    "final-verifier": ("passed", "findings", "read-only"),
}
UNIT_TESTS = (
    "tests/unit/test_architect_lock.py",
    "tests/unit/test_implementation_planner.py",
    "tests/unit/test_task_dag_splitter.py",
    "tests/unit/test_adaptive_scheduler.py",
)
INTEGRATION_TESTS = (
    "tests/integration/test_architecture_change_flow.py",
    "tests/integration/test_worktree_worker_allocator.py",
    "tests/integration/test_hierarchical_qa_and_baseline.py",
)
BASELINE_TEST = "tests/baseline/test_m4_execution_invariants.py"
M4_TESTS = (*UNIT_TESTS, *INTEGRATION_TESTS, BASELINE_TEST)
LINT_TARGETS = (
    "backend",
    "scripts/verify_m4.py",
    "tests/unit",
    "tests/integration",
    "tests/baseline",
    "tests/fixtures",
)
# module -> public symbols (contracts M4-C01..M4-C06 and the per-task registry)
CONTRACT_SYMBOLS: dict[str, list[str]] = {
    "backend.contracts.architecture": [
        "ArchitectureModuleSpec",
        "ArchitectureContractEdge",
        "ArchitectureSpec",
        "ArchitectureReviewVerdict",
        "ArchitectureLockRecord",
        "ArchitectureNotLockedError",
        "StaleArchitectureVersionError",
    ],
    "backend.architect": ["ArchitectAuthorityService"],
    "backend.architect.change_control": [
        "ArchitectureChangeController",
        "ArchitectureChangeRequest",
        "ArchitectureChangeDecision",
        "ReplanDirective",
    ],
    "backend.orchestration.implementation_planner": [
        "ImplementationPlannerLoop",
        "ImplementationPlanSection",
        "ImplementationPlanDraft",
        "PlanVerificationReport",
        "VerifiedImplementationPlan",
    ],
    "backend.orchestration.dependency_graph": [
        "TaskDependencyGraph",
        "CriticalPathMetrics",
        "CyclicDependencyError",
    ],
    "backend.orchestration.task_splitter": [
        "TaskDAGBuilder",
        "ImplementationTaskNode",
        "SplitVerificationVerdict",
        "VerifiedTaskDAG",
    ],
    "backend.orchestration.ai_scheduler": [
        "AISchedulerAdapter",
        "ScheduleProposal",
        "ProposedWaveItem",
    ],
    "backend.orchestration.backend_scheduler": [
        "BackendCapacityValidator",
        "AdaptiveSchedulerCoordinator",
        "CapacityEnvelope",
        "ScheduleRejectionReport",
        "ApprovedExecutionSchedule",
        "ExecutionWave",
    ],
    "backend.orchestration.worker_allocator": [
        "WorktreeWorkerAllocator",
        "WorktreeLease",
        "WorkerExecutionResult",
        "WaveExecutionSummary",
    ],
    "backend.verification.baseline_guard": [
        "BaselineRegressionGuard",
        "BaselineManifest",
        "BaselineIntegrityResult",
        "BaselineTamperError",
    ],
    "backend.verification.hierarchical_qa": [
        "HierarchicalQAEngine",
        "QALevel",
        "QALevelReport",
        "BaselineComparisonReport",
        "MissionQAPyramidSummary",
    ],
    "backend.api.tasks": ["router"],
}
# packages that must re-export their symbols in __all__
EXPORTED: dict[str, list[str]] = {
    "backend.architect": [
        "ArchitectAuthorityService",
        "ArchitectureChangeController",
        "ArchitectureChangeRequest",
        "ArchitectureChangeDecision",
        "ReplanDirective",
    ],
    "backend.orchestration": [
        "ImplementationPlannerLoop",
        "ImplementationPlanSection",
        "ImplementationPlanDraft",
        "PlanVerificationReport",
        "VerifiedImplementationPlan",
        "TaskDependencyGraph",
        "CriticalPathMetrics",
        "TaskDAGBuilder",
        "ImplementationTaskNode",
        "SplitVerificationVerdict",
        "VerifiedTaskDAG",
        "AISchedulerAdapter",
        "ScheduleProposal",
        "ProposedWaveItem",
        "BackendCapacityValidator",
        "AdaptiveSchedulerCoordinator",
        "CapacityEnvelope",
        "ScheduleRejectionReport",
        "ApprovedExecutionSchedule",
        "ExecutionWave",
        "WorktreeWorkerAllocator",
        "WorktreeLease",
        "WorkerExecutionResult",
        "WaveExecutionSummary",
    ],
    "backend.verification": [
        "BaselineRegressionGuard",
        "BaselineManifest",
        "BaselineIntegrityResult",
        "BaselineTamperError",
        "HierarchicalQAEngine",
        "QALevel",
        "QALevelReport",
        "BaselineComparisonReport",
        "MissionQAPyramidSummary",
    ],
}
# "module:Class.method" -> required parameter names
METHODS: dict[str, tuple[str, ...]] = {
    "backend.architect.architect_engine:ArchitectAuthorityService."
    "create_and_lock_initial_architecture": (
        "mission_id",
        "charter_id",
        "research_package_id",
        "approved_by_master_run_id",
    ),
    "backend.architect.architect_engine:ArchitectAuthorityService.get_active_lock": ("mission_id",),
    "backend.architect.architect_engine:ArchitectAuthorityService.assert_version_current": (
        "mission_id",
        "task_arch_version",
    ),
    "backend.architect.change_control:ArchitectureChangeController.evaluate_change_issue": (
        "mission_id",
        "issue_id",
        "request",
        "master_triage_run_id",
    ),
    "backend.architect.change_control:ArchitectureChangeController."
    "invalidate_stale_tasks_and_build_replan": (
        "mission_id",
        "superseded_version",
        "new_lock",
        "affected_modules",
    ),
    "backend.orchestration.implementation_planner:ImplementationPlannerLoop."
    "generate_verified_plan": ("mission_id", "arch_lock", "replan_directive", "max_retries"),
    "backend.orchestration.dependency_graph:TaskDependencyGraph.validate_and_compute_metrics": (
        "nodes",
    ),
    "backend.orchestration.task_splitter:TaskDAGBuilder.split_and_verify_dag": (
        "mission_id",
        "verified_plan",
        "max_split_retries",
    ),
    "backend.orchestration.backend_scheduler:BackendCapacityValidator.compute_c_max": (
        "envelope",
        "ready_task_count",
    ),
    "backend.orchestration.backend_scheduler:BackendCapacityValidator.validate_proposal": (
        "dag",
        "completed_task_ids",
        "proposal",
        "envelope",
        "granted_capabilities",
    ),
    "backend.orchestration.backend_scheduler:AdaptiveSchedulerCoordinator."
    "build_approved_schedule": (
        "dag",
        "completed_task_ids",
        "envelope",
        "granted_capabilities",
        "max_attempts",
    ),
    "backend.orchestration.worker_allocator:WorktreeWorkerAllocator.allocate_worktree": (
        "mission_id",
        "task",
        "base_ref",
    ),
    "backend.orchestration.worker_allocator:WorktreeWorkerAllocator.execute_wave": (
        "mission_id",
        "wave",
        "tasks_by_id",
        "base_ref",
    ),
    "backend.orchestration.worker_allocator:WorktreeWorkerAllocator.release_worktree": (
        "lease",
        "delete_branch",
    ),
    "backend.verification.baseline_guard:BaselineRegressionGuard.snapshot_baseline": ("repo_root",),
    "backend.verification.baseline_guard:BaselineRegressionGuard.verify_integrity": (
        "repo_root",
        "manifest",
        "approved_test_change_issue_id",
    ),
    "backend.verification.hierarchical_qa:HierarchicalQAEngine.run_full_pyramid": (
        "mission_id",
        "charter_id",
        "arch_version",
        "worker_results",
        "candidate_worktree",
        "baseline_manifest",
    ),
}
TABLES = (
    "architecture_locks",
    "implementation_plans",
    "mission_tasks",
    "execution_schedules",
    "worktree_leases",
    "qa_reports",
)
ROUTES: dict[str, set[str]] = {
    "/api/v1/missions/{mission_id}/architecture": {"get"},
    "/api/v1/missions/{mission_id}/architecture/lock": {"post"},
    "/api/v1/missions/{mission_id}/architecture/changes": {"post"},
    "/api/v1/missions/{mission_id}/tasks": {"get"},
    "/api/v1/missions/{mission_id}/schedule": {"post"},
    "/api/v1/missions/{mission_id}/qa/run": {"post"},
    "/api/v1/missions/{mission_id}/qa": {"get"},
}
FORBIDDEN_MODULES = {"pytest", "mock", "hypothesis", "httpx", "subprocess", "requests"}
FORBIDDEN_NAMES = {
    "KiroGatewayClientProtocol",
    "HttpKiroGatewayClient",
    "KiroSpawnRequest",
    "KiroRawRunResponse",
    "kiro_bridge",
}
BAD_WORDS = re.compile(
    r"\b(mock|magicmock|dummy|stub|backdoor|fake[_-]?grant)\w*|bypass[_-]\w+", re.I
)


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


def _production_files() -> list[Path]:
    files: list[Path] = []
    for entry in M4_SOURCES:
        path = ROOT / entry
        files += sorted(path.glob("*.py")) if path.is_dir() else [path]
    return files


def _load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"{_rel(path)} unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError(f"{_rel(path)} must be a JSON object")
    return data


def stage_manifests_and_hygiene() -> None:
    wanted = [*M4_FILES, *M4_TESTS, *(f"agents/{role}.json" for role in MANIFESTS)]
    errors = [f"missing file: {f}" for f in wanted if not (ROOT / f).is_file()]
    if errors:
        raise GateError("\n".join(errors))
    for role, fields in MANIFESTS.items():
        data = _load_manifest(AGENTS / f"{role}.json")
        name = f"agents/{role}.json"
        errors += _policy_problems(role, name)
        text = str(data.get("prompt", ""))
        if "untrusted" not in text.lower():
            errors.append(f"{name} does not state the untrusted-content rule")
        errors += [f"{name} does not describe {f!r}" for f in fields if f not in text]
        raw = (AGENTS / f"{role}.json").read_text(encoding="utf-8")
        if "CANARY-" in raw or BAD_WORDS.search(raw):
            errors.append(f"{name}: mock, bypass or canary content in manifest")
    for path in _production_files():
        text = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(text, filename=str(path))):
            where = f"{_rel(path)}:{getattr(node, 'lineno', 0)}"
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(a.name for a in node.names)]
            for name in names:
                parts = name.split(".")
                if parts[0] in FORBIDDEN_MODULES or name.startswith("unittest.mock"):
                    errors.append(f"{where}: forbidden import {name!r} in production code")
                if FORBIDDEN_NAMES & set(parts):
                    errors.append(f"{where}: {name!r} bypasses backend/agent_runtime")
            if isinstance(node, ast.Attribute) and node.attr in {"spawn_run", "terminate_session"}:
                errors.append(f"{where}: direct gateway call .{node.attr}")
            if isinstance(node, ast.ClassDef) and re.match(r"(Mock|Fake|Stub)", node.name):
                errors.append(f"{where}: mock-like class {node.name}")
            if isinstance(node, ast.keyword) and node.arg == "shell":
                errors.append(f"{where}: shell= argument is forbidden")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "spawn_continue" in line:
                errors.append(f"{_rel(path)}:{lineno}: spawn_continue reference")
            if BAD_WORDS.search(line):
                errors.append(f"{_rel(path)}:{lineno}: mock/bypass wording: {line.strip()[:80]}")
    if errors:
        raise GateError("\n".join(errors))


def _run(*args: str, label: str | None = None, timeout: float = 1500) -> None:
    command = [sys.executable, "-m", *args]
    print(f"    $ {label or ' '.join(('python', '-m', *args))}", flush=True)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True, check=False, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise GateError(f"timed out after {timeout:.0f}s: {' '.join(args)}") from exc
    print(f"      ({time.monotonic() - started:.1f}s, exit {proc.returncode})", flush=True)
    if proc.returncode != 0:
        raise GateError((proc.stdout + proc.stderr).strip()[-4000:])


def stage_static() -> None:
    _run("ruff", "check", *LINT_TARGETS)
    _run("mypy", "--strict", "backend", "scripts/verify_m4.py")


def stage_unit() -> None:
    _run("pytest", *UNIT_TESTS, "-q")


def stage_integration() -> None:
    _run("pytest", *INTEGRATION_TESTS, "-q")


def stage_baseline() -> None:
    sys.path.insert(0, str(ROOT))
    guard_module = importlib.import_module("backend.verification.baseline_guard")
    guard = guard_module.BaselineRegressionGuard()
    before = guard.snapshot_baseline(str(ROOT))
    if not any(f.endswith("test_m4_execution_invariants.py") for f in before.file_hashes):
        raise GateError("the M4 invariants test is missing from the protected baseline")
    print(f"    baseline snapshot {before.root_hash[:16]} ({len(before.file_hashes)} files)")
    _run("pytest", "tests/baseline/", "-q")
    after = guard.snapshot_baseline(str(ROOT))
    if after.root_hash != before.root_hash:
        drift = sorted(
            p
            for p in {*before.file_hashes, *after.file_hashes}
            if before.file_hashes.get(p) != after.file_hashes.get(p)
        )
        raise GateError(f"protected baseline drifted during the run: {drift}")


def stage_contracts() -> None:
    sys.path.insert(0, str(ROOT))
    errors: list[str] = []
    for module, symbols in CONTRACT_SYMBOLS.items():
        try:
            mod = importlib.import_module(module)
        except Exception as exc:
            errors.append(f"{module}: import failed: {exc}")
            continue
        errors += [f"{module}.{s} missing" for s in symbols if not hasattr(mod, s)]
    for package, symbols in EXPORTED.items():
        exported = set(getattr(importlib.import_module(package), "__all__", []))
        errors += [f"{package} does not export {s}" for s in symbols if s not in exported]
    for target, params in METHODS.items():
        module_name, _, dotted = target.partition(":")
        cls_name, _, method_name = dotted.partition(".")
        try:
            method = getattr(getattr(importlib.import_module(module_name), cls_name), method_name)
        except AttributeError:
            errors.append(f"{target} missing")
            continue
        actual = list(inspect.signature(method).parameters)
        errors += [f"{target} lacks parameter {p!r}" for p in params if p not in actual]
    from backend.db.models import Base

    for table in TABLES:
        if table not in Base.metadata.tables:
            errors.append(f"table {table!r} is not registered")
    paths = importlib.import_module("backend.main").create_app().openapi()["paths"]
    for route, methods in ROUTES.items():
        if route not in paths or not methods <= set(paths[route]):
            errors.append(f"route {sorted(methods)} {route} missing")
    main = importlib.import_module("scripts.verify_m4").main
    if list(inspect.signature(main).parameters) != ["argv"]:
        errors.append("scripts.verify_m4.main must accept (argv)")
    if errors:
        raise GateError("\n".join(errors))


# (id, label, function): stages 1-6 of the checkpoint, mapped to gates M4-G01..M4-G08
STAGES: list[tuple[str, str, Callable[[], None]]] = [
    ("M4-S1", "role manifests and zero-mock hygiene (G07, G08)", stage_manifests_and_hygiene),
    ("M4-S2", "ruff and mypy --strict (G08)", stage_static),
    ("M4-S3", "unit tests: lock, planner, DAG, scheduler (G01, G03, G04)", stage_unit),
    ("M4-S4", "integration: change flow, worktrees, 5-level QA (G02, G05, G06)", stage_integration),
    ("M4-S5", "protected baseline suites and zero drift (G06, G07)", stage_baseline),
    ("M4-S6", "contract symbols, signatures, tables and routes (G08)", stage_contracts),
]


def gate_prior_milestones() -> None:
    for script in ("verify_m1.py", "verify_m2.py", "verify_m3.py"):
        print(f"    $ python scripts/{script}", flush=True)
        proc = subprocess.run(
            [sys.executable, f"scripts/{script}"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise GateError(f"{script} failed:\n" + (proc.stdout + proc.stderr).strip()[-4000:])


def run_m4_gate(emit_json: bool = False, skip_prior: bool = False) -> int:
    results: list[dict[str, str]] = []
    code = 0
    steps: list[tuple[str, str, Callable[[], None]]] = list(STAGES)
    if not skip_prior:
        steps.insert(0, ("M4-S0", "prior milestone gates (M1, M2, M3)", gate_prior_milestones))
    for gate_id, label, fn in steps:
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
        print("\nM4 checkpoint")
        for r in results:
            print(f"  {r['id']}  {r['status']:<4}  {r['label']}")
        print("RESULT:", "PASS" if code == 0 else "FAIL")
        if code == 0:
            print("[M4 VERIFIED] All 6 stages passed.")
    return code


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    return run_m4_gate("--json" in args, "--skip-prior" in args)


if __name__ == "__main__":
    sys.exit(main())
