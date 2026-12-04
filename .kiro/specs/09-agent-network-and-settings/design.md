# Design: Agent Network and Settings

Milestone: live Kiro Crew integration.

## Approach

- `/backend/contracts/graph.py` and `/backend/contracts/settings.py` hold the strict response and request models. Edges form a discriminated union on `kind`.
- `/backend/monitoring/network_graph.py` assembles the graph from `agent_run_audits`, `agent_passports`, `hub_access_audit`, `hub_permission_decisions`, `hub_permission_requests`, `hub_permission_resolutions` and Guardian issues. `version` counts the source rows, so it only grows.
- `spawned_by`: a permission-agent run points at the run that filed the request. Other audited runs point at the latest earlier Master run, else the mission node. Audit rows hold no parent field, so this follows recorded order and roles.
- Run status maps from audit and passport status: `COMPLETED` is done, `FAILED` is failed, `NEEDS_INPUT` is blocked. A run seen only through hub access is running.
- `hub_access_audit` is written by `enforce_hub_access` for allowed and refused calls. Refused calls are committed before the 403.
- `/backend/settings_engine/`: `service.py` (versioned role settings, optimistic lock), `provider.py` and `reader.py` (effective settings with config defaults, per-role spend), `acl.py` (role grants), `audit.py`. Tables: `role_settings`, `role_setting_versions`, `settings_audit`, `hub_role_zone_grants`.
- `RecordingLauncher` (`/backend/monitoring/run_recorder.py`) records every real run in the request session: audit row, passport and ledger entry, with cost from `credits` of `GET /api/spawn/{id}` times the operator-set `AGENTFORGE_USD_PER_CREDIT` (no default), or a character-based token estimate when the rate is unset or the gateway reports no credits. `RecordingLauncher` passes its own session's spend reader to the launcher, so spend written earlier in the same uncommitted request counts toward the ceiling.
- `FreshAgentLauncher` reads effective settings before each spawn: model and timeout go into the spawn request, and the budget ceiling is checked against the role's passport spend in the mission. `ImplementationPlannerLoop` uses `max_retries` and `ResearchVerifierService` uses `max_challenge_rounds` when the caller passes none. No production code path builds those two classes yet, so no role accepts a change to either limit (`SETTING_NOT_CONSUMED`, 422). The stored value is still returned, and the view reports `max_retries_editable` and `max_challenge_rounds_editable` as false so the UI shows both read-only with an explanation. Add a role to `RETRY_LIMIT_ROLES` or `CHALLENGE_ROUND_ROLES` in `backend/settings_engine/provider.py` when its loop is built with a settings reader.
- Known limit: the budget check reads committed and same-request spend. Runs of one role in separate requests that execute in parallel can each pass the ceiling before any of them records spend, so the ceiling can be overshot by the cost of the runs in flight. It is accepted; serializing the check per mission and role would remove it.
- Graph SSE events (`graph.*`) carry ids, roles, versions, statuses and changed field names only. They carry no audit detail, rationale, token or secret. `/missions/{id}/stream` is ungated by design, like the other mission reads, so anything published to it must stay free of those fields. `tests/integration/test_graph_event_payloads.py` checks this.
- `CapabilityACLEngine` checks role grants after the fixed role rules and before task grants. Only branch zones match, protected paths never match and Guardian writes never match.
- Identity is a credential, not a header. `require_owner_token` in `/backend/api/common.py` compares `X-Owner-Token` with `AGENTFORGE_OWNER_TOKEN` using `hmac.compare_digest` (503 when unset, 403 when wrong) on every settings route, the graph reads and the state-changing governance routes. `get_principal` then accepts `X-Agent-Role: MASTER` with `X-Agent-Id`, or `X-Principal: human-owner`, to name the actor. Any other role header is refused. `scripts/live.sh` generates the token per run and the Vite dev proxy injects it server side.
- `spawned_by` edges carry `inferred`. A permission-agent run is linked to its requester from the recorded decision; other runs are linked to the latest earlier Master run by order and role, because the launcher is not told which run asked for a spawn. The UI draws inferred edges dashed with a legend entry.
- `/backend/permissions/human_resolution.py` settles a non-approved decision: APPROVE re-runs the policy ceiling and mints a task-scoped grant, ALTERNATIVE needs an existing summary note, DENY confirms. One resolution per decision.
- Events: `MissionEventBroadcaster.publish_to_active_missions` sends settings and grant changes to every mission with a stream. Services without a request use `publish_session_event`, which reads the broadcaster the API attached to the session.

## Endpoints

- `GET /api/v1/missions/{id}/graph`, `GET /api/v1/missions/{id}/tasks/graph`, `POST /api/v1/missions/{id}/graph/gates/{stage}/enforce`.
- `GET /api/v1/settings/roles`, `GET|PUT /api/v1/settings/roles/{role}`, `GET /api/v1/settings/roles/{role}/history`, `GET /api/v1/settings/models`, `GET /api/v1/settings/agents/catalog`, `GET /api/v1/settings/audit`.
- `GET|POST /api/v1/settings/acl/grants`, `DELETE /api/v1/settings/acl/grants/{id}`.
- `POST /api/v1/permissions/{id}/decisions/{decision_id}/resolve`.

## Constraints

- No mocks or demo data in production folders. Fakes live in `/tests/fixtures/`.
- Models come from the live gateway list; the UI never hardcodes them.
- Identity headers follow the existing trust model of the API. Real deployments sit behind the Kiro Crew gateway.
