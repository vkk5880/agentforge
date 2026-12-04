"""Legal mission stage transitions."""

from types import MappingProxyType

from backend.contracts.mission import MissionStage

S = MissionStage

ALLOWED_STAGE_TRANSITIONS: MappingProxyType[MissionStage, frozenset[MissionStage]] = (
    MappingProxyType(
        {
            S.DRAFT: frozenset({S.CLARIFYING, S.AWAITING_CHARTER_APPROVAL, S.FAILED}),
            S.CLARIFYING: frozenset({S.CLARIFYING, S.AWAITING_CHARTER_APPROVAL, S.FAILED}),
            S.AWAITING_CHARTER_APPROVAL: frozenset({S.CHARTER_APPROVED, S.CLARIFYING, S.FAILED}),
            S.CHARTER_APPROVED: frozenset(
                {S.BROAD_RESEARCH, S.AWAITING_CHARTER_APPROVAL, S.FAILED}
            ),
            S.BROAD_RESEARCH: frozenset({S.ARCHITECTURE, S.FAILED}),
            S.ARCHITECTURE: frozenset({S.PLANNING, S.FAILED}),
            S.PLANNING: frozenset({S.EXECUTION, S.FAILED}),
            S.EXECUTION: frozenset({S.VERIFICATION, S.FAILED}),
            S.VERIFICATION: frozenset({S.COMPLETED, S.EXECUTION, S.FAILED}),
            S.COMPLETED: frozenset(),
            S.FAILED: frozenset(),
        }
    )
)


class InvalidStageTransitionError(Exception):
    def __init__(self, current: MissionStage, target: MissionStage) -> None:
        super().__init__(f"illegal stage transition {current.value} -> {target.value}")
        self.current = current
        self.target = target


def validate_stage_transition(current: MissionStage, target: MissionStage) -> MissionStage:
    if target not in ALLOWED_STAGE_TRANSITIONS[current]:
        raise InvalidStageTransitionError(current, target)
    return target
