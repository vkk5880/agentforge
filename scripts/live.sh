#!/usr/bin/env bash
# One-command live start against the real Kiro Crew gateway, real agents and the real UI.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATEWAY_URL="${AGENTFORGE_KIRO_GATEWAY_URL:-http://localhost:5476}"
APP_NAME="agentforge"
BACKEND_PORT="${AGENTFORGE_BACKEND_PORT:-8000}"
UI_PORT=5173
PYTHON="${ROOT}/.venv/bin/python"
PIDS=()

log() { printf '[live] %s\n' "$*"; }
die() { printf '[live] error: %s\n' "$*" >&2; exit 1; }
warn() { printf '[live] WARNING: %s\n' "$*" >&2; }

cleanup() {
  trap - EXIT INT TERM
  local pid
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT TERM

wait_for_http() { # url seconds label: any HTTP answer counts as up
  local url="$1" seconds="$2" label="$3" code i
  for ((i = 0; i < seconds; i++)); do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "$url" || true)"
    if [[ "$code" != "000" && -n "$code" ]]; then
      return 0
    fi
    sleep 1
  done
  die "${label} did not answer at ${url} within ${seconds}s"
}

command -v kiro-cli >/dev/null || die "kiro-cli is not installed. Install it from https://kiro.dev/cli/ then run: kiro-cli login"
command -v kirocrew >/dev/null || die "kirocrew is not installed. See the README, section Codespaces."
[[ -x "$PYTHON" ]] || die "missing ${PYTHON}. Run: python -m venv .venv && .venv/bin/pip install -r requirements.txt"

if ! kiro-cli whoami >/dev/null 2>&1; then
  die "kiro-cli is not signed in. Run: kiro-cli login"
fi
log "kiro-cli is signed in"

if curl -s -o /dev/null --max-time 2 "$GATEWAY_URL/"; then
  log "Kiro Crew gateway already answers at ${GATEWAY_URL}"
else
  log "starting the Kiro Crew gateway"
  kirocrew gateway >"${TMPDIR:-/tmp}/kirocrew-gateway.log" 2>&1 &
  PIDS+=("$!")
  wait_for_http "$GATEWAY_URL/" 60 "the Kiro Crew gateway"
fi

if [[ ! -f "$ROOT/ui/dist/index.html" ]]; then
  log "building the UI"
  (cd "$ROOT/ui" && npm ci && npm run build)
fi

log "registering ${APP_NAME} as a self-managed app"
register_body="$("$PYTHON" - "$ROOT/app.json" <<'PY'
import json
import sys

manifest = json.load(open(sys.argv[1], encoding="utf-8"))
for key in ("agents", "backend", "ui"):
    manifest.pop(key, None)
print(json.dumps({
    "name": manifest["name"],
    "version": manifest["version"],
    "displayName": manifest["displayName"],
    "resources": "app",
    "lifecycle": "app",
    "manifest": manifest,
}))
PY
)"
# Loopback requests from the owner need no token. The response carries the app secret
# (field "secret"); a repeat registration returns the same stored secret.
register_response="$(printf '%s' "$register_body" | curl -sS --max-time 20 -X POST \
  -H 'Content-Type: application/json' --data-binary @- "$GATEWAY_URL/api/apps/register")" \
  || die "could not reach ${GATEWAY_URL}/api/apps/register"
secret="$(printf '%s' "$register_response" | "$PYTHON" -c 'import json,sys
try:
    data = json.load(sys.stdin)
except ValueError:
    data = {}
print(data.get("secret", "") if isinstance(data, dict) else "")')"
[[ -n "$secret" ]] || die "registration returned no app secret. Is the gateway local and owner-enabled? Open ${GATEWAY_URL} and check the app list"
unset register_response register_body

log "writing the 22 agents as ${APP_NAME}--<role> into the kiro-cli agents folder"
"$PYTHON" - "$ROOT/agents" "$APP_NAME" "${KIRO_HOME:-$HOME/.kiro}/agents" <<'PY'
import json
import pathlib
import sys

src, app, dest = pathlib.Path(sys.argv[1]), sys.argv[2], pathlib.Path(sys.argv[3])
dest.mkdir(parents=True, exist_ok=True)
count = 0
for path in sorted(src.glob("*.json")):
    spec = json.loads(path.read_text(encoding="utf-8"))
    role = str(spec.get("name", path.stem))
    spec["name"] = f"{app}--{role}"
    (dest / f"{app}--{role}.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    count += 1
print(f"[live] wrote {count} agent files to {dest}")
PY

# A fresh owner token per run: the backend requires it, the Vite proxy adds it server-side.
owner_token="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(32))')"
[[ -n "$owner_token" ]] || die "could not generate the owner token"

# Loopback only by default. In Codespaces the forwarded port must be reachable from the
# container's own interface; forwarded ports are private to the signed-in user by default.
if [[ -n "${CODESPACES:-}" ]]; then
  UI_HOST="0.0.0.0"
  warn "Codespaces: keep port ${UI_PORT} set to Private in the Ports tab. The dev proxy adds the owner token, so anyone who can open that port acts as the owner."
else
  UI_HOST="127.0.0.1"
fi

log "starting the backend on 127.0.0.1:${BACKEND_PORT}"
(
  cd "$ROOT"
  # Self-managed: no gateway origin or origin proof is injected. The secret lives only in this process environment.
  export PORT="$BACKEND_PORT" KIROCREW_APP_NAME="$APP_NAME" KIROCREW_PROXY_SECRET="$secret"
  unset KIROCREW_GATEWAY_ORIGIN KIROCREW_GATEWAY_ORIGIN_PROOF
  export AGENTFORGE_KIRO_GATEWAY_URL="$GATEWAY_URL" AGENTFORGE_OWNER_TOKEN="$owner_token"
  exec "$PYTHON" -m backend.serve
) &
PIDS+=("$!")
wait_for_http "http://127.0.0.1:${BACKEND_PORT}/api/v1/health" 60 "the backend"

log "starting the UI on ${UI_HOST}:${UI_PORT}"
(
  cd "$ROOT/ui"
  export AGENTFORGE_BACKEND_URL="http://127.0.0.1:${BACKEND_PORT}" AGENTFORGE_OWNER_TOKEN="$owner_token"
  exec npm run dev -- --host "$UI_HOST" --port "$UI_PORT" --strictPort
) &
PIDS+=("$!")
wait_for_http "http://127.0.0.1:${UI_PORT}/" 60 "the UI"

log "Kiro Crew dashboard:  ${GATEWAY_URL}"
log "AgentForge UI:        http://localhost:${UI_PORT}"
log "AgentForge API:       http://localhost:${BACKEND_PORT}/docs"
log "Press Ctrl+C to stop."
wait
