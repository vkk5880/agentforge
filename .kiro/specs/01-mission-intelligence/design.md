# Design: Mission Intelligence

Milestone: M1.

## Approach

- `/backend/mission_engine/`: `MissionController` loads state, applies one transition, persists, returns. No in-memory mission state.
- `/backend/contracts/`: Pydantic v2 `Mission`, `MissionCharter`, state enum. Charter hashed with SHA-256 on lock.
- `/backend/db/`: dual SQLite/PostgreSQL async engine behind one session factory; tables for missions and charters.
- Clarifier runs only via `/backend/agent_runtime/`.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
