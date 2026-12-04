# Design: Integration, Guardian and Quality

Milestone: M4/M5.

## Approach

- `/backend/verification/`: 5-level QA, worktree runner, baseline guard. `/backend/monitoring/`: Guardian, passport, cost tracker, replay, SSE.
- `/mcp_server/server.py` tools: `list_missions`, `start_mission`, `get_mission_trace`, `list_open_issues`.
- `/ui/`: React, TypeScript, Vite, Tailwind with 8 views (MissionControl, Workforce, TaskExplorer, KnowledgeHub, IssueAndPermissionCenter, VerificationAndReplay, GuardianAndLogs, AgentNetwork). Demo fixtures only in `/tests/fixtures/`.
- `/docker-compose.yml` runs backend, UI and database.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
