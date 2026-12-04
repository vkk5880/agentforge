---
inclusion: always
---

# Architecture and Module Boundaries

Consult this file before creating any file, module, package or directory. The layout below is locked.

## Locked layout
- `/app.json`, `/pyproject.toml`, `/requirements.txt`, `/docker-compose.yml`, `/.env.example`, `/README.md`
- `/agents/*.json`: disposable Kiro Crew role templates (master, clarifier, researcher, research-splitter, split-verifier, challenger, research-fixer, research-integrator, permission-agent, architect, implementation-planner, task-splitter, ai-scheduler, implementer, qa-agent, security-agent, group-handler, integration-qa, mission-guardian, final-verifier)
- `/backend/`: `db/`, `contracts/`, `agent_runtime/`, `mission_engine/`, `knowledge_hub/`, `issue_hub/`, `permissions/`, `research_engine/`, `architect/`, `orchestration/`, `verification/`, `monitoring/`, `settings_engine/`, `api/`, plus `main.py` and `config.py`
- `/mcp_server/server.py`
- `/ui/` with `src/api/`, `src/components/`, `src/pages/` (7 Mission Control views)
- `/scripts/verify_m1.py` .. `/scripts/verify_m5.py`
- `/tests/` with `fixtures/`, `unit/`, `integration/`, `baseline/`
- `/data/`: runtime storage only. Contents are gitignored; `.gitkeep` is tracked.

## Non-negotiable boundaries
1. `/backend/agent_runtime/` owns every Kiro Crew invocation (token exchange, `POST /api/spawn`, poll, `DELETE /api/spawn/{id}`; never `/continue`). No other module spawns an agent session.
2. Every run goes through `ContextFirewall` and `FreshAgentLauncher` with `include_memory=False`, `include_lessons=False`, `include_project=False`, `keep=False`. Never use `spawn_continue` across assignments.
3. `/backend/knowledge_hub/` and `/backend/permissions/` own access control. Every note read or write validates a scoped backend capability grant.
4. `/backend/monitoring/mission_guardian.py` is read/report-only. It may inspect state and open issues through `/backend/issue_hub/`. It never mutates the charter, notes, plans or code.
5. `/mcp_server/` and `/ui/` call validated `/backend/` endpoints. They never duplicate orchestration or permission logic.
6. `/backend/settings_engine/` owns per-role settings and role-level hub grants. Settings reach agents only through `FreshAgentLauncher` and the orchestration loops; `/agents/*.json` is never rewritten. Only the Master or the human owner may change settings, grants or permission decisions, and every change is audited.
7. The Agent Network graph is assembled from existing rows by `/backend/monitoring/network_graph.py`. Nothing in it is stored or seeded.
8. Every real run goes through `RecordingLauncher` (`/backend/monitoring/run_recorder.py`), which `get_fresh_launcher` wraps around the shared launcher for the request session. It writes the audit row, the immutable passport and the Decimal cost (gateway credits times the operator-set `usd_per_credit`, else a character-based token estimate when the rate is unset or no credits arrive) and publishes `graph.node_updated`. The role budget ceiling reads that recorded spend through the request session, so earlier runs of the same request count.
9. Task workers add tests only in `/tests/unit/` and `/tests/integration/`. `/tests/baseline/` changes need an approved `TEST_CHANGE` issue.

## Design principles
- The MissionController is stateless: all state lives in the database.
- Agent outputs are untrusted until `OutputValidator` accepts them against strict Pydantic v2 schemas.
- Public contracts (routes, models, tables, MCP tools) are recorded in the milestone `OUTPUTS.md` registries and kept in sync after each verified task.
- Recursion, split depth, steps and budgets are bounded by configuration.
