"""Milestone M3 checkpoint gate. Runs gates M3-G01..M3-G09 and stops at the first failure."""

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
ENGINE = ROOT / "backend" / "research_engine"
AGENTS = ROOT / "agents"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
ENGINE_FILES = (
    "__init__.py",
    "_common.py",
    "sanitizer.py",
    "broad_researcher.py",
    "research_verifier.py",
    "research_splitter.py",
    "submaster.py",
    "split_quality_loop.py",
    "point_challenger_loop.py",
    "integrator.py",
)
# manifest role -> structured_output fields its instructions must describe
MANIFESTS: dict[str, tuple[str, ...]] = {
    "researcher": ("overview", "major_domains", "sources", "unknowns", "recommended_groups"),
    "research-splitter": (
        "groups",
        "topics",
        "point_id",
        "success_criteria",
        "removed_group_slugs",
    ),
    "split-verifier": ("passed", "defects", "uncovered_domains"),
    "challenger": (
        "NO_MATERIAL_IMPROVEMENT",
        "IMPROVEMENT_REQUIRED",
        "better_alternatives",
        "overlooked_risks",
        "justification",
    ),
    "research-fixer": ("findings", "recommendation", "sources", "change_summary"),
    "research-integrator": (
        "library_index",
        "summary_notes",
        "technical_decisions",
        "unresolved_limitations",
    ),
    "research-verifier": (
        "PASS_WITH_WARNINGS",
        "RESEARCH_REQUIRED",
        "unresolved_topics",
        "defect_notes",
    ),
}
UNIT_TESTS = (
    "tests/unit/test_broad_researcher.py",
    "tests/unit/test_research_verifier.py",
    "tests/unit/test_research_splitter.py",
)
INTEGRATION_TESTS = (
    "tests/integration/test_research_split_loop.py",
    "tests/integration/test_point_challenger_loop.py",
    "tests/integration/test_research_integrator.py",
)
BASELINE_TEST = "tests/baseline/test_m3_research_invariants.py"
M3_TESTS = (*UNIT_TESTS, *INTEGRATION_TESTS, BASELINE_TEST)
# module -> public symbols (contracts M3-C01..M3-C05 and the per-task registry)
CONTRACT_SYMBOLS: dict[str, list[str]] = {
    "backend.research_engine.sanitizer": ["UntrustedContentSanitizer", "SanitizedEvidence"],
    "backend.research_engine.broad_researcher": ["BroadResearchService", "BroadResearchReport"],
    "backend.research_engine.research_verifier": [
        "ResearchVerifierService",
        "MasterResearchReview",
        "ResearchVerificationResult",
        "ResearchVerdict",
    ],
    "backend.research_engine.research_splitter": [
        "ResearchSplitterService",
        "SplitBudget",
        "ResearchTree",
        "ResearchGroupNode",
        "ResearchTopicNode",
        "ResearchPointSpec",
    ],
    "backend.research_engine.submaster": [
        "SubmasterCoordinator",
        "SubmasterBranchPlan",
        "BranchAccessOutcome",
    ],
    "backend.research_engine.split_quality_loop": [
        "ResearchSplitQualityLoop",
        "SplitVerificationReport",
        "SplitDefect",
        "VerifiedResearchTree",
    ],
    "backend.research_engine.point_challenger_loop": [
        "PointChallengerLoop",
        "PointResearchArtifact",
        "ChallengerAssessment",
        "ChallengerDisposition",
        "FinalizedResearchPoint",
    ],
    "backend.research_engine.integrator": [
        "ResearchIntegrator",
        "ApprovedResearchPackage",
        "ResearchPackageApprovalResult",
    ],
}
# "module:Class.method" (under backend.research_engine) -> required parameter names
METHODS: dict[str, tuple[str, ...]] = {
    "sanitizer:UntrustedContentSanitizer.sanitize": (
        "raw_text",
        "source_uri",
        "max_chars",
    ),
    "broad_researcher:BroadResearchService.run_broad_research": (
        "mission_id",
        "charter",
    ),
    "research_verifier:ResearchVerifierService.run_master_review": (
        "mission_id",
        "charter",
        "report_hub_path",
    ),
    "research_verifier:ResearchVerifierService.verify_broad_research": (
        "mission_id",
        "charter",
        "report_hub_path",
        "max_rounds",
    ),
    "research_splitter:ResearchSplitterService.split_broad_research": (
        "mission_id",
        "verified_report_path",
        "budget",
    ),
    "submaster:SubmasterCoordinator.decompose_group_branch": (
        "mission_id",
        "group",
        "budget",
    ),
    "submaster:SubmasterCoordinator.handle_cross_branch_need": (
        "mission_id",
        "group_slug",
        "target_path",
        "reason",
        "mode",
    ),
    "split_quality_loop:ResearchSplitQualityLoop.verify_tree_once": (
        "mission_id",
        "charter_summary_path",
        "candidate_tree",
        "budget",
    ),
    "split_quality_loop:ResearchSplitQualityLoop.run_verified_split": (
        "mission_id",
        "verified_report_path",
        "budget",
        "max_fix_rounds",
    ),
    "point_challenger_loop:PointChallengerLoop.challenge_point": (
        "mission_id",
        "point",
        "artifact_hub_path",
    ),
    "point_challenger_loop:PointChallengerLoop.execute_and_finalize_point": (
        "mission_id",
        "point",
        "branch_grant_id",
        "max_repair_rounds",
    ),
    "integrator:ResearchIntegrator.integrate_and_approve": (
        "mission_id",
        "charter",
        "finalized_points",
    ),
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


def _load_manifest(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"{_rel(path)} unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise GateError(f"{_rel(path)} must be a JSON object")
    return data


def gate_files_and_manifests() -> None:
    wanted = [f"backend/research_engine/{f}" for f in ENGINE_FILES]
    wanted += [f"agents/{role}.json" for role in MANIFESTS]
    wanted += [*M3_TESTS, "scripts/verify_m3.py"]
    errors = [f"missing file: {f}" for f in wanted if not (ROOT / f).is_file()]
    if errors:
        raise GateError("\n".join(errors))
    for role, fields in MANIFESTS.items():
        data = _load_manifest(AGENTS / f"{role}.json")
        name = f"agents/{role}.json"
        errors += _policy_problems(role, name)
        text = str(data.get("prompt", ""))
        if "untrusted" not in text.lower() and role != "research-integrator":
            errors.append(f"{name} does not state the untrusted-content rule")
        errors += [f"{name} does not describe {f!r}" for f in fields if f not in text]
    if errors:
        raise GateError("\n".join(errors))


def gate_hygiene() -> None:
    errors: list[str] = []
    for path in sorted(ENGINE.glob("*.py")):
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
        for lineno, line in enumerate(text.splitlines(), 1):
            if "spawn_continue" in line:
                errors.append(f"{_rel(path)}:{lineno}: spawn_continue reference")
            if BAD_WORDS.search(line):
                errors.append(f"{_rel(path)}:{lineno}: mock/bypass wording: {line.strip()[:80]}")
    for role in MANIFESTS:
        text = (AGENTS / f"{role}.json").read_text(encoding="utf-8")
        if "CANARY-" in text or BAD_WORDS.search(text):
            errors.append(f"agents/{role}.json: mock, bypass or canary content in manifest")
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
        "scripts/verify_m3.py",
        "tests/unit",
        "tests/integration",
        "tests/baseline",
        "tests/fixtures",
    )
    _run("mypy", "--strict", "backend", "scripts/verify_m3.py")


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
    package = importlib.import_module("backend.research_engine")
    exported = set(getattr(package, "__all__", []))
    for symbols in CONTRACT_SYMBOLS.values():
        errors += [
            f"backend.research_engine does not export {s}" for s in symbols if s not in exported
        ]
    for target, params in METHODS.items():
        module_name, _, dotted = target.partition(":")
        module_name = f"backend.research_engine.{module_name}"
        cls_name, _, method_name = dotted.partition(".")
        try:
            method = getattr(getattr(importlib.import_module(module_name), cls_name), method_name)
        except AttributeError:
            errors.append(f"{target} missing")
            continue
        actual = list(inspect.signature(method).parameters)
        errors += [f"{target} lacks parameter {p!r}" for p in params if p not in actual]
    if errors:
        raise GateError("\n".join(errors))


def gate_m3_tests() -> None:
    _run(
        "pytest",
        *M3_TESTS,
        "--cov=backend.research_engine",
        "--cov-fail-under=90",
        "-q",
    )


def gate_full_suite() -> None:
    _run("pytest", "tests/baseline/", "-q")


def gate_prior_milestones() -> None:
    for script in ("verify_m1.py", "verify_m2.py"):
        command = [sys.executable, f"scripts/{script}"]
        print(f"    $ python scripts/{script}", flush=True)
        proc = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise GateError((proc.stdout + proc.stderr).strip()[-4000:])


GATES: list[tuple[str, str, Callable[[], None]]] = [
    ("M3-G01", "required files and role manifests", gate_files_and_manifests),
    ("M3-G02", "zero-mock hygiene and runtime boundary", gate_hygiene),
    ("M3-G03", "ruff and mypy --strict", gate_static),
    ("M3-G04", "contract symbols and signatures", gate_contracts),
    ("M3-G05", "M3 unit, integration and baseline tests with coverage", gate_m3_tests),
    ("M3-G06", "protected baseline suites (M1 + M2 + M3)", gate_full_suite),
    ("M3-G07", "prior milestone gates (M1, M2)", gate_prior_milestones),
]


def run_m3_gate(emit_json: bool = False) -> int:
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
        print("\nM3 checkpoint")
        for r in results:
            print(f"  {r['id']}  {r['status']:<4}  {r['label']}")
        print("RESULT:", "PASS" if code == 0 else "FAIL")
    return code


def main() -> int:
    return run_m3_gate("--json" in sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
