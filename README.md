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
| 12 | Agent Passports, `Decimal` cost tracking and offline Time-Machine Replay. Every live run records its audit row, passport and cost (gateway credits times the operator-set `AGENTFORGE_USD_PER_CREDIT`, or a character-based estimate when that rate is unset or the gateway reports no credits) | `backend/monitoring/` |
| 13 | Live Agent Network: a graph of the agents of a mission, their Hub reads and writes, permission requests and Guardian issues, with per-role settings (budget ceiling, timeout, retries, challenge rounds, model) and Hub grants that only the human owner or Master may change, versioned and audited | `backend/monitoring/network_graph.py`, `backend/settings_engine/`, `ui/src/pages/AgentNetwork.tsx` |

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

## Quick start (live)

AgentForge runs live against a real Kiro Crew gateway and real agents. There is no demo mode or seed data in this path.

1. Install Python 3.11, Node 22.12 or newer, [`kiro-cli`](https://kiro.dev/cli/) and Kiro Crew (`curl -fsSL https://download.crew.kiro.dev/cli.sh | sh -s -- --version 0.14.1`).
2. Sign in once: `kiro-cli login`. Credentials stay with `kiro-cli`; nothing is stored in this repository.
3. Create the environment: `python -m venv .venv && .venv/bin/pip install -r requirements.txt`, then `npm ci` in `ui/`.
4. Run `make live`.

`make live` (`scripts/live.sh`) checks `kiro-cli whoami`, starts the Kiro Crew gateway on port 5476 when it is not already answering, builds the UI if needed, registers AgentForge as a self-managed app with `POST /api/apps/register` (owner only, no token needed from loopback), writes the 22 agents as `agentforge--<role>.json` into `${KIRO_HOME:-~/.kiro}/agents`, starts the backend on `127.0.0.1:8000` and the UI on port 5173, and stops everything on Ctrl+C. The registration response carries the app secret (`secret`); a repeat registration returns the same stored secret. The script passes it to the backend only through the `KIROCREW_PROXY_SECRET` environment variable of that process. It is never written to disk or logged, and the old `.app_secret` file is not used. A self-managed backend gets no origin proof, so none is checked; the gateway URL comes from `AGENTFORGE_KIRO_GATEWAY_URL`. The UI dev server proxies `/api/v1` to the backend, so the browser only needs port 5173.

### Codespaces

1. Open the repository in a Codespace. `.devcontainer/` pins the image, Node 22.23.4 and Kiro Crew 0.14.1, and installs `kiro-cli`, the Python environment and both npm trees.
2. In the terminal run `kiro-cli login` and finish the sign-in in your browser.
3. Run `make live`.
4. Open the forwarded ports: 5173 is AgentForge, 5476 is the Kiro Crew dashboard, 8000 is the API.

### Settings

Per-role defaults come from the environment until a human saves an override in the Agent Network panel. All of them are listed in `.env.example`:

| Setting | Default | Meaning |
| :-- | :-- | :-- |
| `AGENTFORGE_BUDGET_CEILING_USD` | `25.00` | Role budget ceiling. A role whose recorded spend in a mission has reached it is refused |
| `AGENTFORGE_KIRO_GATEWAY_TIMEOUT_SECONDS` | `120` | Role timeout |
| `AGENTFORGE_ROLE_DEFAULT_MAX_RETRIES` | `3` | Retry limit. Only `implementation-planner` reads it; other roles show it read-only |
| `AGENTFORGE_ROLE_DEFAULT_MAX_CHALLENGE_ROUNDS` | `2` | Challenge rounds. Only `research-verifier` reads it; other roles show it read-only |
| `AGENTFORGE_KIRO_MODEL` | unset | Role model, unset lets the gateway choose |
| `AGENTFORGE_USD_PER_CREDIT` | unset | USD price of one Kiro credit. Only you know it, so there is no default. Unset: cost is estimated from character counts and tagged as an estimate |
| `AGENTFORGE_OWNER_TOKEN` | unset | Credential for the owner and Master (see the security model). Unset: protected routes answer 503 |

### Docker

`docker compose up` starts the backend on port 8000 and the dashboard on port 5173 with the defaults in `.env.example`. The gateway is expected at `AGENTFORGE_KIRO_GATEWAY_URL` (default `http://host.docker.internal:5476`). Add `--profile postgres` to start PostgreSQL as well.

### Agent Network and graph settings

The eighth view, Agent Network, draws the agents of the selected mission, the Knowledge Hub and Issue Hub, and the edges between them: spawned-by, Hub reads and writes (refused ones are marked), permission requests and Guardian issues. It updates over Server-Sent Events as agents start and finish. Clicking a node opens its settings, clicking a permission edge lets a human approve, deny or redirect a pending request, and the Master node can enforce a stage gate.

Security model: every settings, ACL grant, permission-resolve and stage-gate route, and the reads that expose settings, audit, grants, model lists and the graph, require the backend credential `AGENTFORGE_OWNER_TOKEN`, sent as the `X-Owner-Token` header and compared in constant time. The token is never logged or returned. If it is unset the routes answer 503 (fail closed, there is no bypass flag), and a wrong or missing token gets 403. With a valid token, `X-Principal: human-owner` or `X-Agent-Role: MASTER` with `X-Agent-Id` picks who is acting for the audit trail; any other role, including the Mission Guardian, still gets 403. Code inside the backend calls the services directly and does not use these headers. `make live` generates a random token per run, passes it to the backend and adds it in the Vite dev proxy on the server side, so the browser bundle never holds it. Settings are versioned (a stale save gets 409), bounded, validated against the gateway model list, and each change is written to the audit log (`GET /api/v1/settings/audit`). Hub grants never cover the charter, decisions, baseline or secret paths.

`make live` binds the UI to `127.0.0.1`. Only when `CODESPACES` is set (Codespaces sets it) does it bind `0.0.0.0` so port forwarding can reach it; forwarded ports are private to your account by default, so keep port 5173 private. The Vite dev proxy adds the owner token to every request, so whoever can reach port 5173 acts as the human owner. `.devcontainer/devcontainer.json` cannot set port visibility (the dev container schema has no such key), so check the Ports tab and leave 5173 on Private. The `/missions/{id}/stream` events are not gated; they carry ids, roles, versions and statuses only. With `docker compose`, set `AGENTFORGE_OWNER_TOKEN` first; the stack refuses to start without it.

Limits: the retry and challenge-round settings are only editable for the roles whose loops read them. Spawned-by edges that follow from run order and role rather than a recorded parent are marked `inferred` and drawn dashed. The role budget check counts spend recorded earlier in the same request.

### Kiro Crew connection

AgentForge talks to a real Kiro Crew gateway. Two launch modes exist. With `make live` the app is self-managed (see above). When the gateway installs and starts the app itself, Kiro Crew starts the backend (`python -m backend.serve`) and provides `PORT`, `KIROCREW_APP_NAME`, `KIROCREW_PROXY_SECRET`, `KIROCREW_GATEWAY_ORIGIN` and `KIROCREW_GATEWAY_ORIGIN_PROOF`. The backend exchanges the secret for an app token (`POST /api/apps/{name}/token`), sends it as the `mc_token_<port>` cookie, and refreshes it before expiry and after a 401 or 403. When origin and proof are both present (gateway-spawned backend only), the proof is checked as HMAC-SHA256 of the origin keyed by the secret before the secret is sent.

Each agent run is `POST /api/spawn` with `include_memory`, `include_lessons`, `include_project` and `keep` all `false` and `silent` true, a bounded `GET /api/spawn/{id}?wait_secs=N` poll, and `DELETE /api/spawn/{id}` afterwards. The earlier "terminate session" step maps to that DELETE. `POST /api/spawn/{id}/continue` is never used. `POST /api/spawn/{id}/release` is not needed because `keep` is never true. Spawned agent names use the `<app>--<role>` form, which the Kiro Crew docs do not confirm for the `agent` field. Outside Kiro Crew, set `KIROCREW_PROXY_SECRET` yourself; it is held as a secret value and never logged or returned by any API.

Running `uvicorn backend.main:app --port 8000` and `npm run dev` in `ui/` by hand also works once `KIROCREW_PROXY_SECRET` is set.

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

Playwright specs run against the real backend and UI with a scripted gateway (`tests/e2e/support/gateway_server.py`) because `kiro-cli login` is personal and cannot run in CI. GitHub Actions therefore uses that gateway fake, while `make live` and Codespaces use the real one. Playwright browsers run only in GitHub Actions: locally use `npx tsc --noEmit` and `npx playwright test --list` in `tests/e2e`.

The full suite (ruff, `mypy --strict .`, pytest, `scripts/verify_m1.py` to `verify_m5.py`, UI typecheck, Vitest and build, `docker compose config` and `docker compose build`) runs in GitHub Actions only on manual dispatch: `.github/workflows/full-suite.yml`. The Playwright end-to-end suite and its demo videos run in `.github/workflows/e2e-videos.yml`.

## Demo videos

Per-test and full-walkthrough recordings of the working UI are listed in [docs/videos/README.md](docs/videos/README.md). The full run is in [docs/videos/full-walkthrough.mp4](docs/videos/full-walkthrough.mp4). They are produced by the `e2e-videos` GitHub Actions workflow (`.github/workflows/e2e-videos.yml`), which runs the Playwright suite in `tests/e2e`. All conditions in one 1920x1080 video (`all-conditions.mp4`, a title card before each) are on the [`demo-videos` release](https://github.com/vkk5880/agentforge/releases/tag/demo-videos); each run with `release_video` enabled (the default) replaces its assets. A manual run of that workflow also republishes the videos to the `docs/demo-videos` branch, to be merged into `main` via a pull request.

All Python dependencies use `==` pins. All `ui/package.json` dependencies use exact `X.Y.Z` versions.

## Replay walkthrough in under 3 minutes

This walkthrough is deterministic and works offline, because Time-Machine Replay reads recorded runs and calls no gateway. It follows one mission that mixes a secure e-commerce checkout with a PatchPilot defect repair:

1. Start the stack with `make live` (or `docker compose up`), open `http://localhost:5173` and start a mission. A fresh Clarifier asks one question, a fresh Master drafts the charter, and you approve it.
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

- `.kiro/specs/01-*` to `09-*`: nine specifications, each with EARS `requirements.md`, `design.md` and `tasks.md`.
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
| `GET /api/v1/missions/{id}/graph`, `.../tasks/graph` | Agent Network graph and task dependency graph |
| `/api/v1/settings/...` | Role settings, models, Hub grants and the audit log (changes need the human owner or Master) |
| `/api/v1/missions/{id}/architecture`, `.../tasks`, `.../schedule`, `.../qa` | Architect lock, task DAG, scheduling and 5-level QA |

## Attribution

AgentForge is built on the open-source Kiro Crew application model: role manifests for disposable one-shot sessions, a gateway that spawns and terminates them, and Kiro IDE for specs, steering, hooks and MCP. Thanks to the Kiro and Kiro Crew teams. The MCP server uses the official [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk). The dashboard uses React, Vite and Tailwind CSS.

## License

MIT License. See `LICENSE`.
