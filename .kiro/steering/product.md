---
inclusion: always
---

# Product: AgentForge (`kc`)

## Mission
AgentForge turns a natural-language mission into a verified, auditable result by running a dynamic workforce of disposable, context-isolated AI agents. A deterministic backend owns state, permissions, scheduling and verification. Agents propose; the backend decides.

## Positioning
- AgentForge is a native Kiro Crew App Kit app: `/app.json`, Kiro Crew agent files in `/agents/*.json` (role policy lives in `/backend/agent_runtime/role_policy.py`), and a Mission Control UI in `/ui/`.
- It does not rebuild the Kiro Crew session host or tool primitives. It adds mission intelligence on top: charter, knowledge hub, issues, permissions, research, architecture lock, scheduling, QA and monitoring.
- Backend: Python 3.11, FastAPI, Pydantic v2, async SQLAlchemy (SQLite for dev, PostgreSQL for prod). UI: React, TypeScript, Vite, Tailwind CSS. An MCP server in `/mcp_server/` exposes the same backend services.

## Differentiators
1. Zero conversational inheritance: every agent run is a fresh one-shot session behind a context firewall.
2. Backend-enforced capability ACL over a 7-zone Central Knowledge Hub. Prompts never substitute for access checks.
3. Universal Issue Hub and a fresh Permission Agent. Master reviews open issues at every stage gate.
4. Recursive split-verify-fix loops for both research and implementation tasks, plus a Point Challenger.
5. Mandatory fresh Architect with a versioned structural lock.
6. AI scheduler proposals validated by a deterministic backend scheduler (capacity, DAG readiness, disjoint file ownership) before isolated Git worktrees are allocated.
7. 5-level hierarchical QA with a protected `/tests/baseline/` regression suite.
8. Monitor-only Mission Guardian, Agent Passport, Decimal cost tracking and deterministic replay.

## Out of scope for the MVP
- Visual drag-and-drop workflow canvas editor.
- Distributed multi-node cloud worker pool.
- Live external payments or live external repo auto-merge. Protected WRITE actions stop at human approval or draft artifacts.

## Milestones
M1 foundation and fresh runtime, M2 knowledge/issue/permission hub, M3 recursive research and challenger, M4 architect, scheduler and execution, M5 guardian, dashboard, MCP and demo. Each milestone ends with `/scripts/verify_mN.py`.
