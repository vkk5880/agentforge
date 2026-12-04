"""Live Agent Network graph, task DAG graph and the human stage-gate action."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from backend.api.common import MissionId, OwnerToken, PrincipalDep, Session
from backend.api.missions import get_fresh_launcher
from backend.contracts.graph import (
    MissionGraph,
    TaskGraphEdge,
    TaskGraphNode,
    TaskGraphResponse,
)
from backend.issue_hub import MasterStageIssueGate, StageGateEvaluation
from backend.monitoring.network_graph import MissionGraphAssembler
from backend.monitoring.run_recorder import RecordingLauncher
from backend.orchestration import TaskDependencyGraph
from backend.orchestration.task_splitter import load_latest_dag_tasks
from backend.settings_engine.audit import write_audit

router = APIRouter(prefix="/api/v1/missions", tags=["graph"])

Launcher = Annotated[RecordingLauncher, Depends(get_fresh_launcher)]


@router.get("/{mission_id}/graph", dependencies=[OwnerToken])
async def mission_graph(mission_id: MissionId, session: Session) -> MissionGraph:
    return await MissionGraphAssembler(session).assemble(mission_id)


@router.get("/{mission_id}/tasks/graph", dependencies=[OwnerToken])
async def task_graph(mission_id: MissionId, session: Session) -> TaskGraphResponse:
    tasks = await load_latest_dag_tasks(session, mission_id)
    if not tasks:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "NO_TASKS")
    metrics = TaskDependencyGraph.validate_and_compute_metrics(tasks)
    wave_of = {
        task_id: wave for wave, tier in enumerate(metrics.parallel_tiers) for task_id in tier
    }
    return TaskGraphResponse(
        mission_id=mission_id,
        arch_version=tasks[0].arch_version,
        nodes=[
            TaskGraphNode(
                task_id=t.task_id,
                title=t.title,
                group_id=t.group_id,
                module=t.module,
                status=t.status,
                wave=wave_of[t.task_id],
            )
            for t in tasks
        ],
        edges=[TaskGraphEdge(source=dep, target=t.task_id) for t in tasks for dep in t.depends_on],
        waves=metrics.parallel_tiers,
    )


@router.post("/{mission_id}/graph/gates/{target_stage}/enforce")
async def enforce_stage_gate(
    mission_id: MissionId,
    target_stage: str,
    principal: PrincipalDep,
    session: Session,
    launcher: Launcher,
) -> StageGateEvaluation:
    """Evaluate a stage gate for the Master or the human owner. A blocked gate answers 409."""
    evaluation = await MasterStageIssueGate(session, launcher).enforce_stage_gate(
        mission_id, target_stage, f"{principal.kind}:{principal.actor}"
    )
    await write_audit(
        session,
        "stage_gate.enforce",
        principal.actor,
        principal.kind,
        f"{mission_id}:{target_stage}",
        {"passed": evaluation.passed},
    )
    return evaluation
