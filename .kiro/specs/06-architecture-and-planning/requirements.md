# Requirements: Architecture and Planning

Milestone: M4. Mandatory fresh Architect, versioned structural lock, implementation planning and verified task splitting.

## EARS requirements

1. WHEN research is integrated, THE SYSTEM SHALL run a fresh Architect and store a versioned architecture lock before any implementation task is planned.
2. IF any agent requests a structural change, THE SYSTEM SHALL require an `ARCHITECTURE_CHANGE` issue and a new lock version.
3. WHEN an architecture version changes, THE SYSTEM SHALL trigger a replan of affected tasks.
4. WHEN the Implementation Planner produces a plan, THE SYSTEM SHALL have a Challenger review it in a bounded loop.
5. WHEN a task is split, THE SYSTEM SHALL verify the split and build an acyclic task DAG.

## Correctness properties

- Lock monotonicity: versions strictly increase; old versions remain readable.
- DAG validity: the task graph has no cycles and every dependency exists.
- No planning without lock: the planner refuses to run without a current lock.
