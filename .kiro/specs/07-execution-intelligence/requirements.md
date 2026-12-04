# Requirements: Execution Intelligence

Milestone: M4. AI scheduler with backend capacity and ownership validation, and isolated Git worktree workers.

## EARS requirements

1. WHEN tasks are ready, THE SYSTEM SHALL ask a fresh AI Scheduler to propose groupings.
2. WHEN a proposal is received, THE SYSTEM SHALL validate concurrency against `C_max = min(C_API, C_budget, C_runtime, C_project)`, DAG readiness and disjoint file ownership.
3. IF a proposal violates any constraint, THE SYSTEM SHALL reject it and fall back to a deterministic valid grouping.
4. WHEN a group is admitted, THE SYSTEM SHALL allocate an isolated Git worktree per worker.
5. IF a worker writes outside its owned files, THE SYSTEM SHALL reject the change.

## Correctness properties

- Capacity: running workers never exceed `C_max`.
- Disjoint ownership: no two concurrent workers own the same file.
- Readiness: no task starts before all dependencies are verified.
- Isolation: a worker's worktree changes cannot reach other worktrees before verification.
