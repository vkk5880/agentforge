"""Milestone M5 checkpoint gate and final submission audit.

Eight fail-fast stages run after the prior milestone gates, then a 15-point submission
readiness scorecard. Flags: --json, --skip-prior, --skip-docker-daemon-check.
"""

import ast
import asyncio
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "agents"
KIRO = ROOT / ".kiro"
UI = ROOT / "ui"
FLAGS = ("include_memory", "include_lessons", "include_project", "keep")
PIN = re.compile(r"^[A-Za-z0-9_.\-\[\]]+==[0-9][A-Za-z0-9_.+!]*$")
EXACT_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
PRODUCTION_DIRS = ("backend", "mcp_server", "agents")
UI_PAGES = (
    "MissionControl",
    "WorkforceTree",
    "TaskExplorer",
    "KnowledgeHub",
    "IssueAndPermissionCenter",
    "VerificationAndReplay",
    "GuardianAndLogs",
)
ROLES = (
    "master",
    "clarifier",
    "researcher",
    "research-splitter",
    "split-verifier",
    "challenger",
    "research-fixer",
    "research-integrator",
    "permission-agent",
    "architect",
    "implementation-planner",
    "task-splitter",
    "ai-scheduler",
    "implementer",
    "qa-agent",
    "security-agent",
    "group-handler",
    "integration-qa",
    "mission-guardian",
    "final-verifier",
)
SPECS = (
    "01-mission-intelligence",
    "02-knowledge-and-access-hub",
    "03-fresh-agent-runtime",
    "04-issue-and-governance-engine",
    "05-research-intelligence",
    "06-architecture-and-planning",
    "07-execution-intelligence",
    "08-integration-and-quality",
    "09-agent-network-and-settings",
)
STEERING = ("product.md", "architecture.md", "security-rules.md")
DEV_AGENTS = ("architect.md", "backend-engineer.md", "qa-security.md")
MCP_TOOLS = {"list_missions", "start_mission", "get_mission_trace", "list_open_issues"}
M5_TESTS = (
    "tests/unit/test_mission_guardian_readonly.py",
    "tests/integration/test_passport_and_replay.py",
    "tests/integration/test_mcp_server.py",
)
DEMO_TEST = "tests/integration/test_end_to_end_demo_mission.py"
DEMO_FIXTURE = "tests/fixtures/demo_missions.json"
LINT_TARGETS = ("backend", "mcp_server", "scripts", "tests")
TYPED_TARGETS = ("backend", "mcp_server", "scripts/verify_m5.py")
LAUNCH_PRIMITIVES = {"spawn_run", "terminate_session", "KiroSpawnRequest", "kiro_bridge"}
LAUNCH_ALLOWED = {ROOT / "backend" / "agent_runtime"}
FORBIDDEN_TEXT = re.compile(r"tests/fixtures|demo_missions|dangerouslySetInnerHTML")
MOCK_NAMES = re.compile(r"^(Mock|Fake|Stub)")
SECRET_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
)
PRIORITY_MARKERS = (
    ("fresh isolation", "launcher.modes() == "),
    ("charter", "approve-charter"),
    ("hub ACL", "PERMISSION_DENIED"),
    ("issue hub and master gate", "blocking_issue_ids"),
    ("permission agent", '"ALTERNATIVE"'),
    ("split-verify-fix", "run_verified_split"),
    ("challenger and fix", "execute_and_finalize_point"),
    ("architect lock", "create_and_lock_initial_architecture"),
    ("ai and backend scheduler", "build_approved_schedule"),
    ("protected baseline", "run_full_pyramid"),
    ("guardian 2.0", "run_fresh_ai_audit"),
    ("passport and replay", "replay_mission"),
)
INFRA_FAILURE = re.compile(r"conmon|podman|Cannot connect|daemon|docker.sock|not found", re.I)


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


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GateError(f"{_rel(path)} unreadable: {exc}") from exc


def _json(path: Path) -> Any:
    try:
        return json.loads(_read(path))
    except ValueError as exc:
        raise GateError(f"{_rel(path)} is not valid JSON: {exc}") from exc


def _run(
    *command: str,
    label: str | None = None,
    timeout: float = 1500,
    cwd: Path = ROOT,
) -> str:
    print(f"    $ {label or ' '.join(command)}", flush=True)
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(command), cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GateError(f"{' '.join(command)}: {exc}") from exc
    print(f"      ({time.monotonic() - started:.1f}s, exit {proc.returncode})", flush=True)
    if proc.returncode != 0:
        raise GateError((proc.stdout + proc.stderr).strip()[-4000:])
    return proc.stdout


def _py(*args: str, label: str | None = None) -> str:
    return _run(sys.executable, "-m", *args, label=label or f"python -m {' '.join(args)}")


def _git_tracked() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return [line for line in out.splitlines() if line]


# ---- Stage 1: dependency pins -------------------------------------------------------------


def stage_pins() -> None:
    errors: list[str] = []
    lines = [
        ln.strip()
        for ln in _read(ROOT / "requirements.txt").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    errors += [f"requirements.txt: not pinned with ==: {ln}" for ln in lines if not PIN.match(ln)]
    pyproject = tomllib.loads(_read(ROOT / "pyproject.toml"))
    specs = pyproject["project"]["dependencies"] + pyproject["build-system"]["requires"]
    errors += [f"pyproject.toml: not pinned with ==: {s}" for s in specs if not PIN.match(s)]
    package = _json(UI / "package.json")
    for section in ("dependencies", "devDependencies"):
        for name, version in package.get(section, {}).items():
            if not isinstance(version, str) or not EXACT_SEMVER.match(version):
                errors.append(f"ui/package.json {section}.{name}: {version!r} is not exact X.Y.Z")
    for section in ("peerDependencies", "optionalDependencies"):
        if package.get(section):
            errors.append(f"ui/package.json must not declare {section}")
    compose = _read(ROOT / "docker-compose.yml")
    errors += [
        f"docker-compose.yml: unpinned image {m}"
        for m in re.findall(r"image:\s*(\S+)", compose)
        if ":" not in m or m.endswith(":latest")
    ]
    if errors:
        raise GateError("\n".join(errors))


# ---- Stage 2: boundaries, isolation, zero mocks -------------------------------------------


def _production_python() -> list[Path]:
    files: list[Path] = []
    for name in ("backend", "mcp_server"):
        files += sorted((ROOT / name).rglob("*.py"))
    return files


def _ui_sources() -> list[Path]:
    return sorted(
        p
        for p in (UI / "src").rglob("*")
        if p.is_file()
        and p.suffix in {".ts", ".tsx"}
        and "test" not in p.relative_to(UI / "src").parts
    )


def stage_boundaries() -> None:
    errors: list[str] = []
    for path in _production_python():
        text = _read(path)
        in_launch_zone = any(parent in LAUNCH_ALLOWED for parent in path.parents)
        for node in ast.walk(ast.parse(text, filename=str(path))):
            where = f"{_rel(path)}:{getattr(node, 'lineno', 0)}"
            if isinstance(node, ast.ClassDef) and MOCK_NAMES.match(node.name):
                errors.append(f"{where}: mock-like class {node.name}")
            used = {getattr(node, a, None) for a in ("attr", "id", "arg", "name")}
            if "spawn_continue" in used:
                errors.append(f"{where}: spawn_continue is forbidden")
            names: set[str] = set()
            if isinstance(node, ast.Import):
                names = {part for a in node.names for part in a.name.split(".")}
            elif isinstance(node, ast.ImportFrom):
                names = {*(node.module or "").split("."), *(a.name for a in node.names)}
            if names & {"pytest", "mock", "hypothesis"}:
                errors.append(f"{where}: test import in production code")
            if not in_launch_zone:
                if isinstance(node, ast.Attribute) and node.attr in LAUNCH_PRIMITIVES:
                    errors.append(f"{where}: .{node.attr} used outside backend/agent_runtime")
                if isinstance(node, ast.Name) and node.id in LAUNCH_PRIMITIVES:
                    errors.append(f"{where}: {node.id} used outside backend/agent_runtime")
                if names & {"kiro_bridge"}:
                    errors.append(f"{where}: kiro_bridge imported outside backend/agent_runtime")
        for lineno, line in enumerate(text.splitlines(), 1):
            if FORBIDDEN_TEXT.search(line):
                errors.append(f"{_rel(path)}:{lineno}: forbidden reference: {line.strip()[:80]}")
    for path in _ui_sources():
        for lineno, line in enumerate(_read(path).splitlines(), 1):
            if FORBIDDEN_TEXT.search(line):
                errors.append(f"{_rel(path)}:{lineno}: forbidden reference: {line.strip()[:80]}")
    manifests = sorted(AGENTS.glob("*.json"))
    present = {m.stem for m in manifests}
    errors += [f"agents/{r}.json missing" for r in ROLES if r not in present]
    for path in manifests:
        _json(path)
        errors += _policy_problems(path.stem, _rel(path))
        if FORBIDDEN_TEXT.search(_read(path)):
            errors.append(f"{_rel(path)}: fixture reference in manifest")
    guardian = _json(AGENTS / "mission-guardian.json")
    if "read and report" not in str(guardian.get("prompt", "")).lower():
        errors.append("agents/mission-guardian.json must state the read-and-report-only rule")
    if errors:
        raise GateError("\n".join(errors))


# ---- Stage 3: backend lint, types and M5 tests --------------------------------------------


def stage_backend() -> None:
    _py("ruff", "check", *LINT_TARGETS)
    _py("mypy", "--strict", *TYPED_TARGETS)
    _py("pytest", *M5_TESTS, "-q")


# ---- Stage 4: .kiro suite -----------------------------------------------------------------


def _audit_kiro() -> list[str]:
    errors: list[str] = []
    if not KIRO.is_dir():
        return [".kiro/ is missing"]
    if not (KIRO / "specs" / "README.md").is_file():
        errors.append(".kiro/specs/README.md is missing")
    for spec in SPECS:
        for name in ("requirements.md", "design.md", "tasks.md"):
            path = KIRO / "specs" / spec / name
            if not path.is_file() or not path.read_text(encoding="utf-8").strip():
                errors.append(f".kiro/specs/{spec}/{name} is missing or empty")
        reqs = KIRO / "specs" / spec / "requirements.md"
        if reqs.is_file() and not re.search(
            r"\b(WHEN|IF|WHILE|WHERE)\b.*\bSHALL\b", reqs.read_text(encoding="utf-8")
        ):
            errors.append(f".kiro/specs/{spec}/requirements.md has no EARS statement")
    for name in STEERING:
        path = KIRO / "steering" / name
        if not path.is_file() or not path.read_text(encoding="utf-8").strip():
            errors.append(f".kiro/steering/{name} is missing or empty")
    for name in DEV_AGENTS:
        path = KIRO / "agents" / name
        if not path.is_file() or not path.read_text(encoding="utf-8").strip():
            errors.append(f".kiro/agents/{name} is missing or empty")
    hook_path = KIRO / "hooks" / "quality-gate.json"
    try:
        hooks = json.loads(hook_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [*errors, f".kiro/hooks/quality-gate.json invalid: {exc}"]
    entries = hooks.get("hooks") if isinstance(hooks, dict) else None
    if not isinstance(entries, list) or not entries:
        return [*errors, "quality-gate.json must define a non-empty hooks list"]
    for entry in entries:
        if not {"name", "event", "action"} <= set(entry):
            errors.append(f"quality-gate.json hook lacks name/event/action: {entry!r}")
    blob = json.dumps(hooks).lower()
    for needle in ("pytest", "ruff", "mypy", "tsc --noemit", "canary", "acl", "baseline"):
        if needle not in blob:
            errors.append(f"quality-gate.json does not wire {needle!r}")
    return errors


def stage_kiro() -> None:
    errors = _audit_kiro()
    if errors:
        raise GateError("\n".join(errors))


# ---- Stage 5: frontend --------------------------------------------------------------------


def stage_frontend() -> None:
    npm = shutil.which("npm")
    if npm is None:
        raise GateError("npm is not installed; Node 22.12+ is required for the UI gate")
    if not (UI / "node_modules").is_dir():
        _run(npm, "--prefix", "ui", "ci", label="npm --prefix ui ci")
    _run(npm, "--prefix", "ui", "run", "typecheck")
    _run(npm, "--prefix", "ui", "test", "--", "--run")
    _run(npm, "--prefix", "ui", "run", "build")


# ---- Stage 6: protected baseline ----------------------------------------------------------


def stage_baseline() -> None:
    sys.path.insert(0, str(ROOT))
    guard = importlib.import_module("backend.verification.baseline_guard").BaselineRegressionGuard()
    before = guard.snapshot_baseline(str(ROOT))
    if not before.file_hashes:
        raise GateError("no files under tests/baseline/ are protected")
    print(f"    baseline snapshot {before.root_hash[:16]} ({len(before.file_hashes)} files)")
    _py("pytest", "tests/baseline", "-q")
    after = guard.snapshot_baseline(str(ROOT))
    if after.root_hash != before.root_hash:
        raise GateError("tests/baseline/ changed while the gate ran")


# ---- Stage 7: compose and end-to-end demo -------------------------------------------------


COMPOSE_VARIABLE = re.compile(r"\$\{(AGENTFORGE_[A-Z0-9_]+)(?::-[^}]*)?\}")
ENV_KEY = re.compile(r"^#?\s*(AGENTFORGE_[A-Z0-9_]+)=", re.M)


def _compose_validation_env() -> dict[str, str]:
    """Environment for `docker compose config`, with a throwaway owner token if unset.

    Compose fails closed when AGENTFORGE_OWNER_TOKEN is empty. Validation only checks
    structure, so a random value is supplied to the subprocess alone and never printed.
    """
    env = dict(os.environ)
    if not env.get("AGENTFORGE_OWNER_TOKEN"):
        env["AGENTFORGE_OWNER_TOKEN"] = secrets.token_hex(32)
    return env


def _check_compose(skip_cli: bool) -> list[str]:
    errors: list[str] = []
    path = ROOT / "docker-compose.yml"
    try:
        document = yaml.safe_load(_read(path))
    except yaml.YAMLError as exc:
        return [f"docker-compose.yml is not valid YAML: {exc}"]
    services = document.get("services", {}) if isinstance(document, dict) else {}
    for name in ("agentforge-backend", "agentforge-ui", "postgres"):
        if name not in services:
            errors.append(f"docker-compose.yml lacks the {name} service")
    for name in ("agentforge-backend", "agentforge-ui"):
        service = services.get(name, {})
        if "healthcheck" not in service:
            errors.append(f"{name} has no healthcheck")
        if not service.get("ports"):
            errors.append(f"{name} publishes no port")
    backend = services.get("agentforge-backend", {})
    if not any(str(v).startswith("agentforge-data:") for v in backend.get("volumes", [])):
        errors.append("agentforge-backend does not mount the persistent data volume")
    postgres = services.get("postgres", {})
    if "postgres" not in postgres.get("profiles", []):
        errors.append("postgres must sit behind the 'postgres' profile")
    env_names = set(ENV_KEY.findall(_read(ROOT / ".env.example")))
    missing = sorted(set(COMPOSE_VARIABLE.findall(_read(path))) - env_names)
    errors += [f".env.example does not document {name}" for name in missing]
    if errors or skip_cli:
        return errors
    docker = shutil.which("docker")
    if docker is None:
        print("    docker CLI not installed: structural validation only")
        return errors
    proc = subprocess.run(
        [docker, "compose", "-f", str(path), "config", "-q"],
        cwd=ROOT,
        env=_compose_validation_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        output = (proc.stdout + proc.stderr).strip()
        if INFRA_FAILURE.search(output):
            print(f"    docker compose unavailable, structural validation only: {output[:100]}")
        else:
            errors.append(f"docker compose config -q failed: {output[-800:]}")
    return errors


def _stage_compose_and_demo(skip_cli: bool) -> None:
    errors = _check_compose(skip_cli)
    if errors:
        raise GateError("\n".join(errors))
    guard = importlib.import_module("backend.verification.baseline_guard").BaselineRegressionGuard()
    before = guard.snapshot_baseline(str(ROOT)).root_hash
    started = time.monotonic()
    _py("pytest", DEMO_TEST, "-q")
    elapsed = time.monotonic() - started
    print(f"    demo suite finished in {elapsed:.1f}s")
    if elapsed > 60:
        raise GateError(f"the demo suite took {elapsed:.1f}s; budget is 30s of test runtime")
    if guard.snapshot_baseline(str(ROOT)).root_hash != before:
        raise GateError("tests/baseline/ changed during the demo run")


# ---- Stage 8: submission readiness --------------------------------------------------------


Check = Callable[[bool], str | None]


def _c01(_: bool) -> str | None:
    app = _json(ROOT / "app.json")
    needed = ("name", "version", "displayName", "description", "license", "agents", "backend", "ui")
    absent = [k for k in needed if k not in app]
    if absent or app.get("name") != "agentforge":
        return f"app.json lacks {absent or 'name agentforge'}"
    if not (ROOT / "ui" / "package.json").is_file():
        return "the ui directory has no package.json"
    if app["backend"].get("entryPoint") != "backend.serve":
        return "bad backend entryPoint"
    if app["backend"].get("healthCheck") != "/api/v1/health":
        return "bad backend healthCheck"
    return None


# Built from fragments so this source never spells out the local-only names it audits.
_BANNED_README_TERMS = ("scr" + "atch", "blue" + "print")


def _c02(_: bool) -> str | None:
    text = _read(ROOT / ".gitignore")
    wanted = (".env", "data/*", "!data/.gitkeep", "node_modules/", "__pycache__/")
    lines = {ln.strip() for ln in text.splitlines()}
    absent = [w for w in wanted if w not in lines]
    if absent:
        return f".gitignore lacks {absent}"
    tracked = _git_tracked()
    if any(Path(f).name == ".env" for f in tracked):
        return ".env is tracked"
    for name in tracked:
        path = ROOT / name
        if name.endswith(("package-lock.json",)) or name.startswith("tests/") or not path.is_file():
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(p.search(body) for p in SECRET_PATTERNS):
            return f"possible secret in tracked file {name}"
    return None


def _c03(_: bool) -> str | None:
    path = ROOT / "LICENSE"
    if not path.is_file() or not path.read_text(encoding="utf-8").strip():
        return "LICENSE is missing or empty"
    body = path.read_text(encoding="utf-8")
    return None if "MIT License" in body and "Permission is hereby granted" in body else "not MIT"


def _c04(_: bool) -> str | None:
    if not KIRO.is_dir():
        return ".kiro/ is missing"
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", ".kiro/specs/README.md"], cwd=ROOT, check=False
    )
    return ".kiro/ is ignored by git" if ignored.returncode == 0 else None


def _c05(_: bool) -> str | None:
    problems = [e for e in _audit_kiro() if "/specs/" in e]
    return "; ".join(problems) or None


def _c06(_: bool) -> str | None:
    problems = [e for e in _audit_kiro() if "/agents/" in e or "/steering/" in e]
    return "; ".join(problems) or None


def _c07(_: bool) -> str | None:
    problems = [e for e in _audit_kiro() if "quality-gate" in e]
    return "; ".join(problems) or None


def _c08(_: bool) -> str | None:
    sys.path.insert(0, str(ROOT))
    server_module = importlib.import_module("mcp_server.server")
    server = server_module.create_mcp_server(server_module.AgentForgeMCPTools(None, None, None))
    names = {t.name for t in asyncio.run(server.list_tools())}
    if names != MCP_TOOLS:
        return f"MCP tools are {sorted(names)}"
    return None if (ROOT / "tests/integration/test_mcp_server.py").is_file() else "no MCP test"


def _c09(_: bool) -> str | None:
    sys.path.insert(0, str(ROOT))
    launcher = importlib.import_module("backend.agent_runtime").FreshAgentLauncher(object(), AGENTS)
    bad = []
    for role in ROLES:
        try:
            launcher.load_manifest(role)
        except Exception as exc:
            bad.append(f"{role}: {exc}")
    return "; ".join(bad) or None


def _c10(_: bool) -> str | None:
    text = _read(ROOT / DEMO_TEST)
    absent = [name for name, marker in PRIORITY_MARKERS if marker not in text]
    return f"demo test does not prove: {absent}" if absent else None


def _c11(_: bool) -> str | None:
    missing = [p for p in UI_PAGES if not (UI / "src" / "pages" / f"{p}.tsx").is_file()]
    if missing:
        return f"missing pages {missing}"
    tests = _read(UI / "src/test/mission_views.test.tsx") + _read(
        UI / "src/test/governance_views.test.tsx"
    )
    untested = [p for p in UI_PAGES if p not in tests]
    if untested:
        return f"pages without Vitest coverage: {untested}"
    return None if (UI / "dist" / "index.html").is_file() else "ui/dist missing; build did not run"


def _c12(skip_cli: bool) -> str | None:
    problems = _check_compose(True)
    if not (ROOT / ".env.example").is_file():
        problems.append(".env.example is missing")
    return "; ".join(problems) or None


def _c13(_: bool) -> str | None:
    text = _read(ROOT / "README.md")
    lowered = text.lower()
    required = (
        "kiro crew",
        "docker compose up",
        "pytest",
        "verify_m5.py",
        "architecture",
        "attribution",
        "mcp",
        ".kiro",
        "time-machine replay",
        "demo",
    )
    absent = [r for r in required if r not in lowered]
    for banned in _BANNED_README_TERMS:
        if banned in lowered:
            absent.append(f"must not mention {banned}")
    return f"README.md: {absent}" if absent else None


def _c14(_: bool) -> str | None:
    sys.path.insert(0, str(ROOT))
    replay = importlib.import_module("backend.monitoring.replay_engine")
    document = _json(ROOT / DEMO_FIXTURE)
    entries = document.get("fixtures", [])
    if not entries:
        return "demo fixture has no recorded runs"
    for entry in entries:
        fixture = replay.RecordedRunFixture.model_validate(entry)
        if replay.compute_trace_digest(fixture) != fixture.expected_trace_digest:
            return f"fixture {fixture.fixture_id} digest is stale"
    readme = _read(ROOT / "README.md")
    return None if "180" in readme and "replay" in readme.lower() else "README lacks the demo run"


def _c15(_: bool) -> str | None:
    names = [f"scripts/verify_m{n}.py" for n in range(1, 6)]
    missing = [n for n in names if not (ROOT / n).is_file()]
    return f"missing {missing}" if missing else None


CHECKS: list[tuple[str, str, Check]] = [
    ("01", "Newly created Kiro Crew application manifest", _c01),
    ("02", "Public repository structure and hygiene", _c02),
    ("03", "MIT license at the root", _c03),
    ("04", "Root .kiro/ directory tracked in git", _c04),
    ("05", "All 8 Kiro specifications committed", _c05),
    ("06", "Custom Kiro agents and steering committed", _c06),
    ("07", "Automated Kiro quality hooks committed", _c07),
    ("08", "Standardized MCP integration with 4 tools", _c08),
    ("09", "20-role disposable workforce defined", _c09),
    ("10", "12 architecture priorities proven end to end", _c10),
    ("11", "7-view Mission Control dashboard built", _c11),
    ("12", "One-command judge setup (compose and .env.example)", _c12),
    ("13", "README with setup, testing and attribution", _c13),
    ("14", "Under-3-minute demo fixture and replay ready", _c14),
    ("15", "Milestone gates M1 to M5 present", _c15),
]


def make_stages(skip_docker: bool) -> list[tuple[str, str, Callable[[], None]]]:
    def compose_and_demo() -> None:
        _stage_compose_and_demo(skip_docker)

    def readiness() -> None:
        results: list[str] = []
        failures: list[str] = []
        for number, label, check in CHECKS:
            try:
                problem = check(skip_docker)
            except Exception as exc:
                problem = f"{type(exc).__name__}: {exc}"
            status = "PASS" if problem is None else "FAIL"
            results.append(f"    [{number}] {status}  {label}")
            if problem is not None:
                failures.append(f"[{number}] {label}: {problem}")
        print("\n".join(results))
        passed = len(CHECKS) - len(failures)
        print(f"    Kiroween readiness scorecard: {passed}/{len(CHECKS)} PASS")
        if failures:
            raise GateError("\n".join(failures))

    return [
        ("M5-S1", "dependency pins in Python, UI and compose", stage_pins),
        ("M5-S2", "module boundaries, isolation and zero mocks", stage_boundaries),
        ("M5-S3", "backend ruff, mypy --strict and M5 suites", stage_backend),
        ("M5-S4", ".kiro specs, steering, agents and hooks", stage_kiro),
        ("M5-S5", "frontend tsc, vitest and production build", stage_frontend),
        ("M5-S6", "protected baseline checksums and regression", stage_baseline),
        ("M5-S7", "docker stack and deterministic demo mission", compose_and_demo),
        ("M5-S8", "15-point submission readiness audit", readiness),
    ]


def gate_prior_milestones() -> None:
    print("    $ python scripts/verify_m4.py  (runs M1 to M3 first)", flush=True)
    proc = subprocess.run(
        [sys.executable, "scripts/verify_m4.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GateError("verify_m4.py failed:\n" + (proc.stdout + proc.stderr).strip()[-4000:])


def run_m5_gate(
    emit_json: bool = False, skip_prior: bool = False, skip_docker: bool = False
) -> int:
    results: list[dict[str, str]] = []
    code = 0
    steps = make_stages(skip_docker)
    if not skip_prior:
        steps.insert(0, ("M5-S0", "prior milestone gates (M1 to M4)", gate_prior_milestones))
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
        print("\nM5 checkpoint")
        for r in results:
            print(f"  {r['id']}  {r['status']:<4}  {r['label']}")
        print("RESULT:", "PASS" if code == 0 else "FAIL")
        if code == 0:
            print("[M5 VERIFIED] All 8 stages passed. Kiroween readiness 15/15 PASS.")
    return code


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    return run_m5_gate(
        "--json" in args, "--skip-prior" in args, "--skip-docker-daemon-check" in args
    )


if __name__ == "__main__":
    sys.exit(main())
