# Design: Issue and Governance Engine

Milestone: M2.

## Approach

- `/backend/issue_hub/`: lifecycle table, specialist router, store. `/backend/permissions/`: review workflow and policy enforcer.
- `/backend/mission_engine/` stage gates call the issue hub and a fresh Master session.
- `/backend/api/`: Hub, Issue and Permission routers.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
