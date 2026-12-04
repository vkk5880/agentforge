#!/usr/bin/env bash
# One-command live start against the real Kiro Crew gateway, real agents and the real UI.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATEWAY_URL="${AGENTFORGE_KIRO_GATEWAY_URL:-http://localhost:5476}"
APP_NAME="agentforge"
BACKEND_PORT="${AGENTFORGE_BACKEND_PORT:-8000}"
UI_PORT=5173
KIROCREW_HOME="${KIROCREW_HOME:-$HOME/.kiro/crew}"
PYTHON="${ROOT}/.venv/bin/python"
PIDS=()

log() { printf '[live] %s\n' "$*"; }
die() { printf '[live] error: %s\n' "$*" >&2; exit 1; }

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

log "installing and enabling the ${APP_NAME} app (22 agents)"
if ! kirocrew app install "$ROOT"; then
  kirocrew app update "$APP_NAME" || die "could not install or update the app"
fi
kirocrew app enable "$APP_NAME" || die "enable failed. Trust the app first (Settings, Security, Third-party apps in the dashboard at ${GATEWAY_URL}), then run make live again"

secret="${KIROCREW_PROXY_SECRET:-}"
if [[ -z "$secret" && -r "$KIROCREW_HOME/apps/$APP_NAME/.app_secret" ]]; then
  secret="$(<"$KIROCREW_HOME/apps/$APP_NAME/.app_secret")"
fi
[[ -n "$secret" ]] || die "no app secret. Set KIROCREW_PROXY_SECRET or check ${KIROCREW_HOME}/apps/${APP_NAME}/.app_secret"

log "starting the backend on 127.0.0.1:${BACKEND_PORT}"
(
  cd "$ROOT"
  export PORT="$BACKEND_PORT" KIROCREW_APP_NAME="$APP_NAME" KIROCREW_PROXY_SECRET="$secret"
  export AGENTFORGE_KIRO_GATEWAY_URL="$GATEWAY_URL"
  exec "$PYTHON" -m backend.serve
) &
PIDS+=("$!")
wait_for_http "http://127.0.0.1:${BACKEND_PORT}/api/v1/health" 60 "the backend"

log "starting the UI on port ${UI_PORT}"
(
  cd "$ROOT/ui"
  export AGENTFORGE_BACKEND_URL="http://127.0.0.1:${BACKEND_PORT}"
  exec npm run dev -- --host 0.0.0.0 --port "$UI_PORT" --strictPort
) &
PIDS+=("$!")
wait_for_http "http://127.0.0.1:${UI_PORT}/" 60 "the UI"

log "Kiro Crew dashboard:  ${GATEWAY_URL}"
log "AgentForge UI:        http://localhost:${UI_PORT}"
log "AgentForge API:       http://localhost:${BACKEND_PORT}/docs"
log "Press Ctrl+C to stop."
wait
