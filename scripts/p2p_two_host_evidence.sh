#!/usr/bin/env bash
# #366/#405 harness: run on BOTH hosts; captures peer ids + connection + hash.
# Fail-closed: a missing binary, dead node, or unreachable health endpoint
# exits nonzero and never prints an acceptance-ready message. PAPER-ONLY.
set -u
BIN="${1:-services/p2p-node/target/release/osiris-p2p-node}"
PORT="${PORT:-4001}"; HEALTH="${HEALTH:-9091}"; EV="${EV:-./p2p-evidence-$(hostname)}"
for _port in "$PORT" "$HEALTH"; do
  case "$_port" in ''|*[!0-9]*) echo "PORT/HEALTH must be numeric" >&2; exit 2 ;; esac
  if [ "${#_port}" -gt 5 ] || [ "$_port" -lt 1 ] || [ "$_port" -gt 65535 ]; then
    echo "PORT/HEALTH out of range" >&2; exit 2
  fi
done
if [ ! -x "$BIN" ]; then
  echo "node binary not executable: $BIN" >&2; exit 2
fi
if [ -L "$EV" ]; then
  echo "refusing symlinked evidence dir: $EV" >&2; exit 2
fi
mkdir -p "$EV" || { echo "cannot create evidence dir: $EV" >&2; exit 2; }
OSIRIS_LISTEN_ADDR="/ip4/0.0.0.0/tcp/$PORT" OSIRIS_HEALTH_HTTP_ADDR="127.0.0.1:$HEALTH" \
  OSIRIS_E2EE_ENABLED=1 "$BIN" > "$EV/node.log" 2>&1 &
PID=$!
cleanup() { kill "$PID" 2>/dev/null; }
trap cleanup INT TERM EXIT

HEALTH_OK=0
for _ in $(seq 1 15); do
  kill -0 "$PID" 2>/dev/null || break
  if curl -fsS -m 3 "http://127.0.0.1:$HEALTH/health" > "$EV/health.json" 2>/dev/null \
     && [ -s "$EV/health.json" ]; then
    HEALTH_OK=1; break
  fi
  sleep 1
done
if [ "$HEALTH_OK" != 1 ]; then
  echo "health endpoint unreachable; evidence capture FAILED (see $EV/node.log)" >&2
  exit 3
fi
grep -E "peer_connected=|connection_established" "$EV/node.log" > "$EV/connections.log" || true
PEER_ID="$(grep -oE '12D3[A-Za-z0-9]+' "$EV/health.json" | head -1)"
if [ -z "$PEER_ID" ]; then
  PEER_ID="$(sed -n 's/^peer_id=//p' "$EV/node.log" | head -1)"
fi
if [ -z "$PEER_ID" ]; then
  echo "no peer id observed; evidence capture FAILED" >&2
  exit 3
fi
sha256sum "$EV/health.json" | tee "$EV/health.sha256" || exit 3
echo "HOST=$(hostname) PEER=$PEER_ID"
cleanup; trap - INT TERM EXIT
echo "Send $EV to the OTHER host's PR comment for #366/#405 acceptance."
exit 0
