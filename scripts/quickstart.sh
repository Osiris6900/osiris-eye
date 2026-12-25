#!/usr/bin/env bash
# One-command local start: quant API (paper-only) + web dashboard.
# Usage: bash scripts/quickstart.sh [--api-only|--web-only]
# Stop: Ctrl+C (both child processes are terminated).
# Env: OSIRIS_API_PORT (8000), OSIRIS_WEB_PORT (5173),
#      OSIRIS_QUICKSTART_SKIP_INSTALL=1 to skip pip/npm installs.
#      OSIRIS_ADMIN_TOKENS: if unset/empty (and the API is started), a
#      strong one-run analyst token is generated, exported for the API
#      child, and printed once for the dashboard Connect box. A preset
#      value is left untouched and never printed.
# Deployment: OSIRIS_RUST_VERIFIERS_ENV_FILE=<pinned env> (or
#      OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS=1) makes startup fail
#      closed unless every Rust verifier is digest-pinned + REQUIRED=1
#      (scripts/pin_rust_verifiers.py, docs/DEPLOYMENT_RUST_VERIFIER_PINNING.md).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
API_PORT="${OSIRIS_API_PORT:-8000}"
WEB_PORT="${OSIRIS_WEB_PORT:-5173}"
MODE="${1:-all}"
case "$MODE" in
  all|--api-only|--web-only) ;;
  *) echo "usage: bash scripts/quickstart.sh [--api-only|--web-only]" >&2; exit 2 ;;
esac

command -v python3 >/dev/null || { echo "python3 (>=3.11) not found" >&2; exit 1; }
if [ -n "${OSIRIS_RUST_VERIFIERS_ENV_FILE:-}" ] || [ "${OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS:-0}" = "1" ]; then
  if [ -n "${OSIRIS_RUST_VERIFIERS_ENV_FILE:-}" ]; then
    # Verify (parse-only) BEFORE sourcing: sourcing executes the file.
    python3 "$ROOT/scripts/pin_rust_verifiers.py" check --env-file "$OSIRIS_RUST_VERIFIERS_ENV_FILE" >/dev/null || {
      echo "quickstart: Rust verifier pinning preflight FAILED (fail-closed); see docs/DEPLOYMENT_RUST_VERIFIER_PINNING.md" >&2; exit 1; }
    set -a; . "$OSIRIS_RUST_VERIFIERS_ENV_FILE"; set +a
  else
    python3 "$ROOT/scripts/pin_rust_verifiers.py" check >/dev/null || {
      echo "quickstart: Rust verifier pinning preflight FAILED (fail-closed); see docs/DEPLOYMENT_RUST_VERIFIER_PINNING.md" >&2; exit 1; }
  fi
  echo "Rust verifiers: digest-pinned, REQUIRED=1 (paper-only)"
fi
if [ "$MODE" != "--api-only" ]; then
  command -v npm >/dev/null || { echo "npm (Node.js >=24) not found; use --api-only or install Node 24 LTS" >&2; exit 1; }
fi

VENV="$ROOT/services/quant-api/.venv"
if [ "$MODE" != "--web-only" ]; then
  if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv "$VENV"
  fi
  if [ "${OSIRIS_QUICKSTART_SKIP_INSTALL:-0}" != "1" ]; then
    "$VENV/bin/pip" install -q -e "$ROOT/services/quant-api"
  fi
fi
if [ "$MODE" != "--api-only" ] && [ "${OSIRIS_QUICKSTART_SKIP_INSTALL:-0}" != "1" ] \
   && [ ! -d "$ROOT/apps/web/node_modules" ]; then
  (cd "$ROOT/apps/web" && npm ci)
fi

# Dashboard Connect needs a role token, but a fresh clone has none
# configured, so the admin/control-plane routes fail closed (503) and
# the user is stuck at the Connect box. When OSIRIS_ADMIN_TOKENS is
# unset/empty and this run starts the API, mint a strong analyst token
# (read_health/read_audit/read_research only; paper-only) for this run
# only, export it for the API child, and print it once. A preset value
# is never modified or printed. --web-only starts no API, so it mints
# nothing: a token printed there would not be configured anywhere.
if [ "$MODE" != "--web-only" ] && [ -z "${OSIRIS_ADMIN_TOKENS:-}" ]; then
  QUICKSTART_ANALYST_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  # Hex-only by construction, so this JSON needs no escaping.
  OSIRIS_ADMIN_TOKENS="{\"analyst\":\"$QUICKSTART_ANALYST_TOKEN\"}"
  export OSIRIS_ADMIN_TOKENS
  echo "Dashboard Connect token (analyst, this run only): $QUICKSTART_ANALYST_TOKEN"
  echo "WARNING: ye token share/screenshot mat karo (do not share or screenshot it)."
  echo "Paste it into the dashboard Connect box. Restarting quickstart mints a new one;"
  echo "set OSIRIS_ADMIN_TOKENS yourself to keep a stable token across runs."
  unset QUICKSTART_ANALYST_TOKEN
fi

PIDS=()
cleanup() {
  trap - INT TERM EXIT
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
}
trap cleanup INT TERM EXIT

if [ "$MODE" != "--web-only" ]; then
  (cd "$ROOT/services/quant-api" && exec "$VENV/bin/uvicorn" osiris_api.main:app \
      --host 127.0.0.1 --port "$API_PORT") &
  PIDS+=($!)
  echo "API:       http://127.0.0.1:$API_PORT/health  (docs: http://127.0.0.1:$API_PORT/docs)"
fi
if [ "$MODE" != "--api-only" ]; then
  (cd "$ROOT/apps/web" && OSIRIS_API_TARGET="http://127.0.0.1:$API_PORT" \
      exec npm run dev -- --host 127.0.0.1 --port "$WEB_PORT" --strictPort) &
  PIDS+=($!)
  echo "Dashboard: http://127.0.0.1:$WEB_PORT/"
fi
echo "Paper-only: live_trading_authorized=false. Press Ctrl+C to stop."

# Exit (non-zero) as soon as any child dies, so failures are not hidden.
set +e
wait -n "${PIDS[@]}"
STATUS=$?
set -e
if [ "$STATUS" -ne 0 ]; then
  echo "quickstart: a child process exited with status $STATUS" >&2
fi
exit "$STATUS"
