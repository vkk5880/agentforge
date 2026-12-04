"""Test-only seeding helpers and scripted payloads for the M4 architect and execution tests."""

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.architect import ArchitectAuthorityService
from backend.contracts.architecture import ArchitectureLockRecord
from backend.contracts.issues import IssueCreate, IssueStatus, IssueTransitionRequest, IssueType
from backend.issue_hub import IssueHubRepository
from backend.knowledge_hub import HubArtifactWrite, KnowledgeHubRepository
from backend.research_engine.integrator import DECISIONS_PATH, PACKAGE_PATH
from tests.fixtures.research_seed import seed_charter
from tests.fixtures.scripted_launcher import ScriptedLauncher, mode_of

MID = "mission-1"
MODULES = ("catalog", "payments")


def spec_payload(
    modules: tuple[str, ...] = MODULES, summary: str = "Layered shop"
) -> dict[str, Any]:
    return {
        "summary": summary,
        "modules": [
            {
                "name": name,
                "responsibility": f"Owns the {name} capability",
                "owned_paths": [f"backend/{name}"],
                "depends_on": [],
                "public_interfaces": [f"{name}.api"],
            }
            for name in modules
        ],
        "contract_edges": [],
        "data_flow": "requests flow through the api into each module",
        "db_schema": "one table per module",
        "dependencies": ["fastapi"],
        "security_notes": "validate all input",
    }


def architect_handler(
    modules: tuple[str, ...] = MODULES, verdict: dict[str, Any] | None = None
) -> Callable[[Any], dict[str, Any]]:
    def handle(packet: Any) -> dict[str, Any]:
        mode = mode_of(packet)
        if mode == "architecture-design":
            return spec_payload(modules)
        if mode in {"architecture-review", "architecture-change-review"}:
            return verdict or {"verdict": "PASS", "defects": [], "notes": "consistent"}
        raise AssertionError(f"unexpected mode {mode!r}")

    return handle


async def seed_research(session: AsyncSession, mission_id: str = MID) -> None:
    await seed_charter(session, mission_id)
    hub = KnowledgeHubRepository(session)
    for path, body in (
        (PACKAGE_PATH, {"package_version": 1, "finalized_point_ids": ["p1"]}),
        (DECISIONS_PATH, {"technical_decisions": "use fastapi", "unresolved_limitations": []}),
    ):
        await hub.write_artifact(
            mission_id,
            "ACCESS_CONTROL_DECISIONS",
            path,
            HubArtifactWrite(content=json.dumps(body)),
            "master-seed",
            "MASTER",
        )
    await session.flush()


async def lock_v1(
    session: AsyncSession, launcher: ScriptedLauncher, mission_id: str = MID
) -> ArchitectureLockRecord:
    return await ArchitectAuthorityService(session, launcher).create_and_lock_initial_architecture(
        mission_id, "charter-1", "package-1", "master-run-1"
    )


def section_payload(module: str, **overrides: Any) -> dict[str, Any]:
    section: dict[str, Any] = {
        "section_id": f"sec-{module}",
        "module": module,
        "title": f"Build {module}",
        "owned_directories": [f"backend/{module}"],
        "milestones": [f"{module} api", f"{module} persistence"],
        "integration_seams": [],
        "acceptance_gates": [f"{module} unit tests pass"],
    }
    section.update(overrides)
    return section


def plan_payload(modules: tuple[str, ...] = MODULES) -> dict[str, Any]:
    return {"sections": [section_payload(m) for m in modules]}


PASS_REPORT: dict[str, Any] = {"passed": True, "defects": [], "uncovered_domains": []}
NO_IMPROVEMENT: dict[str, Any] = {
    "disposition": "NO_MATERIAL_IMPROVEMENT",
    "better_alternatives": [],
    "overlooked_risks": [],
    "justification": "plan is complete",
}


def raw_task(
    task_id: str,
    module: str = "catalog",
    paths: list[str] | None = None,
    depends_on: list[str] | None = None,
    minutes: int = 30,
    group: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "task_id": task_id,
        "group_id": group or module,
        "module": module,
        "title": f"Implement {task_id}",
        "owned_paths": paths if paths is not None else [f"backend/{module}/{task_id}.py"],
        "read_scopes": [],
        "depends_on": depends_on or [],
        "estimated_minutes": minutes,
        "acceptance_criteria": [f"tests for {task_id} pass"],
    }
    task.update(overrides)
    return task


async def verified_plan(
    session: AsyncSession, mission_id: str, lock: ArchitectureLockRecord
) -> Any:
    from backend.orchestration import VerifiedImplementationPlan
    from backend.orchestration.implementation_planner import (
        ImplementationPlanSection,
        PlanVerificationReport,
    )

    sections = [
        ImplementationPlanSection.model_validate(section_payload(m))
        for m in lock.spec.module_names()
    ]
    return VerifiedImplementationPlan(
        plan_id="plan-1",
        mission_id=mission_id,
        arch_version=lock.arch_version,
        sections=sections,
        verification_report=PlanVerificationReport(
            passed=True, defects=[], checked_modules=lock.spec.module_names()
        ),
        challenger_improvements_applied=[],
        attempt_count=1,
        status="VERIFIED",
    )


def make_dag(tasks: list[dict[str, Any]], mission_id: str = MID, arch_version: int = 1) -> Any:
    from backend.orchestration import (
        ImplementationTaskNode,
        SplitVerificationVerdict,
        TaskDependencyGraph,
        VerifiedTaskDAG,
    )

    nodes = [
        ImplementationTaskNode.model_validate({**t, "arch_version": arch_version}) for t in tasks
    ]
    return VerifiedTaskDAG(
        dag_id="dag-test",
        mission_id=mission_id,
        arch_version=arch_version,
        groups=sorted({n.group_id for n in nodes}),
        tasks=nodes,
        metrics=TaskDependencyGraph.validate_and_compute_metrics(nodes),
        verifier_verdict=SplitVerificationVerdict(passed=True, defects=[]),
    )


async def git(*args: str, cwd: Any) -> str:
    import asyncio

    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return out.decode()


async def init_repo(root: Any, files: dict[str, str]) -> Any:
    """A real temporary Git repository with one commit on `main`."""
    root.mkdir(parents=True, exist_ok=True)
    await git("init", "-q", "-b", "main", cwd=root)
    await git("config", "user.name", "tester", cwd=root)
    await git("config", "user.email", "tester@example.invalid", cwd=root)
    for rel, body in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    await git("add", "-A", cwd=root)
    await git("commit", "-q", "-m", "initial", cwd=root)
    return root


def workdir_of(packet: Any) -> Any:
    from pathlib import Path

    for line in packet.objective.splitlines():
        if line.startswith("Working directory: "):
            return Path(line.removeprefix("Working directory: ").strip())
    raise AssertionError("objective has no working directory")


async def resolved_test_change(session: AsyncSession, mission_id: str = MID) -> str:
    repo = IssueHubRepository(session)
    issue = await repo.open_issue(
        mission_id,
        IssueCreate(issue_type=IssueType.TEST_CHANGE, title="update", description="needs update"),
        "dev",
        "run-dev",
        "IMPLEMENTATION_WORKER",
    )
    steps = [
        (IssueStatus.TRIAGED, "master", "MASTER"),
        (IssueStatus.ASSIGNED, "master", "MASTER"),
        (IssueStatus.IN_PROGRESS, "fixer", "IMPLEMENTATION_WORKER"),
        (IssueStatus.FIXED, "fixer", "IMPLEMENTATION_WORKER"),
        (IssueStatus.VERIFYING, "reviewer", "VERIFIER"),
        (IssueStatus.RESOLVED, "reviewer", "VERIFIER"),
    ]
    for status, actor, role in steps:
        await repo.transition_issue(
            mission_id,
            issue.issue_id,
            IssueTransitionRequest(
                to_status=status,
                actor_agent_id=actor,
                actor_run_id=f"run-{actor}",
                actor_role=role,
                assigned_role="implementer" if status is IssueStatus.ASSIGNED else None,
            ),
        )
    return issue.issue_id
