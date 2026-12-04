"""AI scheduling adapter: a fresh ai-scheduler session proposes waves; the backend decides."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.contracts import AuthorizedNoteSlice
from backend.contracts.mission import NonBlank
from backend.mission_engine.controller import AgentLauncherProtocol
from backend.orchestration.dependency_graph import ImplementationTaskNode
from backend.research_engine._common import launch_role

SCHEDULE_SCHEMA = {"waves": "array", "rationale": "string"}
SCHEDULE_INSTRUCTIONS = (
    "Sequence every pending task into execution waves. Respect dependencies, keep each wave "
    "within the stated ceiling and give tasks that share paths different waves. You only "
    "propose; the backend validates."
)


class ProposedWaveItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: NonBlank
    worker_role: str = "implementer"
    risk: Literal["low", "medium", "high"] = "low"
    rationale: str = ""


class ScheduleProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    waves: list[list[ProposedWaveItem]] = Field(min_length=1)
    rationale: str = ""


class AISchedulerAdapter:
    def __init__(self, launcher: AgentLauncherProtocol) -> None:
        self._launcher = launcher

    async def propose_schedule(
        self,
        mission_id: str,
        tasks: list[ImplementationTaskNode],
        completed_task_ids: set[str],
        ceilings: tuple[int, int],
        rejection: BaseModel | None = None,
        attempt: int = 1,
    ) -> ScheduleProposal:
        """Each call is a brand-new session that sees only the DAG, ceilings and the last report."""
        c_max, c_active = ceilings
        notes = [
            AuthorizedNoteSlice(
                note_id=f"dag-{mission_id}-{attempt}",
                path="pending_tasks",
                content="["
                + ",".join(
                    t.model_dump_json(exclude={"acceptance_criteria", "title"})
                    for t in tasks
                    if t.task_id not in completed_task_ids
                )
                + "]",
            ),
            AuthorizedNoteSlice(
                note_id=f"done-{mission_id}-{attempt}",
                path="completed_task_ids",
                content=", ".join(sorted(completed_task_ids)),
            ),
        ]
        if rejection is not None:
            notes.append(
                AuthorizedNoteSlice(
                    note_id=f"rejection-{mission_id}-{attempt}",
                    path="rejection_report",
                    content=rejection.model_dump_json(),
                )
            )
        result = await launch_role(
            self._launcher,
            role="ai-scheduler",
            mode="schedule-propose",
            mission_id=mission_id,
            task_id=f"schedule-{mission_id}-{attempt}",
            instructions=SCHEDULE_INSTRUCTIONS,
            objective=(
                f"{SCHEDULE_INSTRUCTIONS}\nBackend ceiling: at most {c_max} tasks per wave "
                f"(currently {c_active} are ready)."
            ),
            notes=notes,
            schema=SCHEDULE_SCHEMA,
            output_model=ScheduleProposal,
        )
        return ScheduleProposal.model_validate(result.structured_output)
