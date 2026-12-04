# AgentForge

AgentForge is a stateless mission control for disposable, fresh-session AI agents. Every agent run starts with no inherited memory, lessons or project context, receives only a sanitized task packet, and is terminated as soon as it returns a validated, structured result. A deterministic Python backend owns state, access control and orchestration. Agents never own them.

It is built as a Kiro Crew application for the Kiroween 2026 Frankenstein category, and it uses Kiro specs, steering, custom agents and hooks throughout its own development.

## What it proves

| # | Priority | Where it lives |
| :-: | :-- | :-- |
| 1 | Fresh-session isolation: `include_memory`, `include_lessons`, `include_project` and `keep` are always `false` | `backend/agent_runtime/`, `agents/*.json` |
| 2 | Versioned Mission Charter with a fresh Clarifier and user approval | `backend/mission_engine/` |
| 3 | Backend-enforced hub ACL over a 7-zone Central Knowledge Hub | `backend/knowledge_hub/` |
| 4 | Central Issue Hub with a 10-state lifecycle and Master stage gates | `backend/issue_hub/` |
| 5 | Fresh Permission Agent with `APPROVE`, `DENY` and `ALTERNATIVE` decisions | `backend/permissions/` |
| 6 | Research and task Split-Verify-Fix loops | `backend/research_engine/`, `backend/orchestration/` |
| 7 | Challenger, fixer and independent re-verification | `backend/research_engine/point_challenger_loop.py` |
| 8 | Architect lock with versioned change control | `backend/architect/` |
| 9 | AI scheduler proposals validated by the backend `C_max` rules, run in isolated Git worktrees | `backend/orchestration/` |
| 10 | Five-level QA with a protected `tests/baseline/` suite | `backend/verification/` |
| 11 | Monitor-only Mission Guardian 2.0 that reports issues and never edits state | `backend/monitoring/mission_guardian.py` |
| 12 | Agent Passports, `Decimal` cost tracking and offline Time-Machine Replay | `backend/monitoring/` |

## Architecture

```text
Mission Control UI (React, TypeScript, Vite, Tailwind)   MCP clients (Kiro IDE)
          |  REST + Server-Sent Events                          |  stdio
          v                                                     v
   FastAPI backend  <----------------------------------  mcp_server/ (thin adapter)
   missions, hub, issues, permissions, tasks, monitoring, stream
          |
   deterministic services: ACL engine, issue hub, stage gate, schedulers,
   baseline guard, guardian, passports, cost tracker, replay engine
          |
   backend/agent_runtime/  (the only place that launches agents)
          |  sanitized task packet in, validated structured result out
          v
   Kiro Crew gateway: one disposable session per run, terminated after the run
```

- `backend/` is Python 3.11 with FastAPI and Pydantic v2. SQLite and PostgreSQL share one SQLAlchemy schema.
- `agents/` holds one Kiro Crew agent file (`name`, `model`, `description`, `prompt`, `tools`) per disposable agent. The backend-owned `backend/agent_runtime/role_policy.py` makes every role one-shot and fresh.
- `mcp_server/` exposes `list_missions`, `start_mission`, `get_mission_trace` and `list_open_issues`. Each tool calls the same backend services and access checks as the REST API.
- `ui/` is the Mission Control dashboard with eight views: Mission Control, Agent Workforce, Task Explorer, Knowledge Hub, Issues and Permissions, Verification and Replay, Guardian and Logs, and Agent Network.
- `tests/fixtures/` is the only place for fakes, recorded runs and demo data. Production folders hold none.

## Quick start

One command starts the backend on port 8000 and the dashboard on port 5173:

```bash
docker compose up
```

The stack reads the defaults listed in `.env.example`. Copy that file to `.env` to override them. The Kiro Crew gateway is expected at `AGENTFORGE_KIRO_GATEWAY_URL` (default `http://host.docker.internal:5476`). Add `--profile postgres` to start PostgreSQL as well.

### Kiro Crew connection

AgentForge talks to a real Kiro Crew gateway. Kiro Crew starts the backend (`python -m backend.serve`) and provides `PORT`, `KIROCREW_APP_NAME`, `KIROCREW_PROXY_SECRET`, `KIROCREW_GATEWAY_ORIGIN` and `KIROCREW_GATEWAY_ORIGIN_PROOF`. The backend exchanges the secret for an app token (`POST /api/apps/{name}/token`), sends it as the `mc_token_<port>` cookie, and refreshes it before expiry and after a 401 or 403. When origin and proof are both present, the proof is checked as HMAC-SHA256 of the origin keyed by the secret before the secret is sent.

Each agent run is `POST /api/spawn` with `include_memory`, `include_lessons`, `include_project` and `keep` all `false` and `silent` true, a bounded `GET /api/spawn/{id}?wait_secs=N` poll, and `DELETE /api/spawn/{id}` afterwards. The earlier "terminate session" step maps to that DELETE. `POST /api/spawn/{id}/continue` is never used. `POST /api/spawn/{id}/release` is not needed because `keep` is never true. Spawned agent names use the `<app>--<role>` form, which the Kiro Crew docs do not confirm for the `agent` field. Outside Kiro Crew, set `KIROCREW_PROXY_SECRET` yourself; it is held as a secret value and never logged or returned by any API.

Run it locally without containers (Python 3.11 and Node 22.12 or newer):

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn backend.main:app --port 8000

cd ui && npm ci && npm run dev
```

Attach the MCP server to Kiro with `python -m mcp_server.server` (stdio transport, server name `agentforge-mission-intelligence`).

## Testing

```bash
pytest tests -q                       # unit, integration and protected baseline suites
ruff check .
mypy --strict backend mcp_server
npm --prefix ui run typecheck         # tsc --noEmit
npm --prefix ui test -- --run         # Vitest and React Testing Library
npm --prefix ui run build
python scripts/verify_m5.py           # final gate, runs verify_m1.py to verify_m4.py first
```

`scripts/verify_m5.py` stops at the first failing stage. It checks dependency pins, module boundaries and zero production mocks, lint and types, the `.kiro/` suite, the UI build, `tests/baseline/` checksums, the compose file and the demo mission, then prints a 15-point Kiroween readiness scorecard. Use `--skip-prior` to run only the M5 stages and `--skip-docker-daemon-check` when no container runtime is available.

The full suite (ruff, `mypy --strict .`, pytest, `scripts/verify_m1.py` to `verify_m5.py`, UI typecheck, Vitest and build, `docker compose config` and `docker compose build`) runs in GitHub Actions only on manual dispatch: `.github/workflows/full-suite.yml`. The Playwright end-to-end suite and its demo videos run in `.github/workflows/e2e-videos.yml`.

## Demo videos

Per-test and full-walkthrough recordings of the working UI are listed in [docs/videos/README.md](docs/videos/README.md). The full run is in [docs/videos/full-walkthrough.mp4](docs/videos/full-walkthrough.mp4). They are produced by the `e2e-videos` GitHub Actions workflow (`.github/workflows/e2e-videos.yml`), which runs the Playwright suite in `tests/e2e`. All conditions in one 1920x1080 video (`all-conditions.mp4`, a title card before each) are on the [`demo-videos` release](https://github.com/vkk5880/agentforge/releases/tag/demo-videos); each run with `release_video` enabled (the default) replaces its assets. A manual run of that workflow also republishes the videos to the `docs/demo-videos` branch, to be merged into `main` via a pull request.

All Python dependencies use `==` pins. All `ui/package.json` dependencies use exact `X.Y.Z` versions.

## The under-3-minute demo

The demo is deterministic and works offline. It follows one mission that mixes a secure e-commerce checkout with a PatchPilot defect repair:

1. Start the stack with `docker compose up`, open `http://localhost:5173` and start a mission. A fresh Clarifier asks one question, a fresh Master drafts the charter, and you approve it.
2. In Verification and Replay, enter the fixture id `demo-ecommerce-patchpilot` and run **Time-Machine Replay**. The 17 recorded steps replay offline in seconds. The result shows `external_calls_made: 0` and `trace_digest_match: true`.
3. Open Guardian and Logs to see the read-only Guardian banner, the `CostTracker` budget meter and the live completion log.
4. Open Issues and Permissions to see denied out-of-branch reads, the Permission Agent `ALTERNATIVE` card and the Master stage-gate banner.

The full walkthrough fits in 180 seconds (target 165 seconds). To run the same mission headlessly through the real services, with scripted agents at the gateway boundary only, run:

```bash
pytest tests/integration/test_end_to_end_demo_mission.py -q
```

It covers all 12 priorities in about 3 seconds: a drift issue opened by the Guardian blocks the Master stage gate until a routed specialist fixes it and an independent verifier resolves it. It also checks that every run produced an Agent Passport, that the MCP trace matches the stored passports and costs, and that `tests/baseline/` is unchanged. The recorded steps live in `tests/fixtures/demo_missions.json`. After editing them, run `python -m tests.fixtures.demo_digest` to refresh the expected trace digest.

## Using Kiro

The repository ships its Kiro setup in `.kiro/`:

- `.kiro/specs/01-*` to `08-*`: eight specifications, each with EARS `requirements.md`, `design.md` and `tasks.md`.
- `.kiro/steering/`: product, architecture, security and coding rules that every Kiro session follows.
- `.kiro/agents/`: custom development agents `architect`, `backend-engineer` and `qa-security`.
- `.kiro/hooks/quality-gate.json`: hooks that run pytest, ruff, mypy and `tsc --noEmit`, rerun the isolation canary and ACL checks, and protect `.env` and `tests/baseline/`.

## API overview

| Route | Purpose |
| :-- | :-- |
| `POST /api/v1/missions`, `GET /api/v1/missions/{id}` | Create and read missions, then clarify and approve the charter |
| `GET /api/v1/missions/{id}/stream` | Server-Sent Events for stage, agent, issue, permission, guardian and passport events |
| `GET /api/v1/missions/{id}/passports`, `POST /api/v1/missions/{id}/replay` | Agent Passports and deterministic replay |
| `GET /api/v1/missions/{id}/guardian`, `.../workforce`, `.../execution` | Guardian alerts and budget, agent sessions, schedule and worktrees |
| `/api/v1/hub/...`, `/api/v1/issues/...`, `/api/v1/permissions/...` | Capability-enforced hub, Issue Hub and Permission Agent |
| `/api/v1/missions/{id}/architecture`, `.../tasks`, `.../schedule`, `.../qa` | Architect lock, task DAG, scheduling and 5-level QA |

## Attribution

AgentForge is built on the open-source Kiro Crew application model: role manifests for disposable one-shot sessions, a gateway that spawns and terminates them, and Kiro IDE for specs, steering, hooks and MCP. Thanks to the Kiro and Kiro Crew teams. The MCP server uses the official [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk). The dashboard uses React, Vite and Tailwind CSS.

## License

MIT License. See `LICENSE`.
