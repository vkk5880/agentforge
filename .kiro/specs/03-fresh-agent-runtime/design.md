# Design: Fresh Agent Runtime

Milestone: M1.

## Approach

- `ContextFirewall` builds the packet from ACL-approved notes. `FreshAgentLauncher` fixes the four isolation flags and has no override path.
- `kiro_bridge` is the only gateway adapter and speaks the real Kiro Crew API: it exchanges the app secret (`POST /api/apps/{name}/token`, header `X-App-Secret`) for a token sent as the `mc_token_<port>` cookie, refreshes it before expiry and once after a 401 or 403, and checks `KIROCREW_GATEWAY_ORIGIN_PROOF` (HMAC-SHA256 of the origin) when present. A self-managed app (`make live`) takes its secret from the `secret` field of the `POST /api/apps/register` response and has no origin proof.
- One agent run is `POST /api/spawn` with `include_memory`, `include_lessons`, `include_project` and `keep` all false and `silent` true, then `GET /api/spawn/{id}?wait_secs=N` until done within `kiro_gateway_timeout_seconds` (on timeout the run is deleted), then `DELETE /api/spawn/{id}`, which is what terminate means. The result text must be one JSON object. `/continue` is never called and the client has no method for it; `/release` is not needed because `keep` is never true.
- `agents/*.json` use the real agent format (`name`, `model`, `description`, `prompt`, `tools`). The one-shot, all-flags-false, no-continuation policy lives in the backend (`agent_runtime/role_policy.py`), and an agent file with extra keys is refused. The `<app>--<role>` agent name (`agent_name_for_role`) follows the Kiro Crew naming convention and is not confirmed for the spawn `agent` field.
- `backend.serve` is the Kiro Crew `backend.entryPoint`: it binds 127.0.0.1 on `$PORT` and serves the unsigned health route `/api/v1/health`.
- `OutputValidator` parses output with strict Pydantic v2 models and returns typed result or a validation error.
- Canary proof lives in `/tests/integration/` and is re-run by the quality gate hook.
- A static check in `/scripts/verify_m1.py` scans for spawn calls outside the runtime package.

## Constraints

- Follow the locked layout and boundaries in the steering files.
- Public contracts are recorded in the milestone outputs registry once verified.
- No mocks or fixtures in production folders.
