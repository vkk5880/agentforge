# Design: Architecture and Planning

Milestone: M4.

## Approach

- `/backend/architect/`: architect workflow, version store, change hook.
- `/backend/orchestration/`: planner and challenger loop, recursive task splitter, DAG builder.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
