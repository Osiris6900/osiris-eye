#!/usr/bin/env bash
# #366/#405 harness: run on BOTH hosts; captures peer ids + connection + hash.
set -u
BIN="${1:-services/p2p-node/target/release/osiris-p2p-node}"
PORT="${PORT:-4001}"; HEALTH="${HEALTH:-9091}"; EV="${EV:-./p2p-evidence-$(hostname)}"
mkdir -p "$EV"
OSIRIS_LISTEN_ADDR="/ip4/0.0.0.0/tcp/$PORT" OSIRIS_HEALTH_HTTP_ADDR="127.0.0.1:$HEALTH" \
  OSIRIS_E2EE_ENABLED=1 "$BIN" > "$EV/node.log" 2>&1 &
PID=$!; sleep 6
curl -sf "http://127.0.0.1:$HEALTH/health" > "$EV/health.json"
grep -E "peer_connected=|connection_established" "$EV/node.log" > "$EV/connections.log" || true
sha256sum "$EV/health.json" | tee "$EV/health.sha256"
echo "HOST=$(hostname) PEER=$(grep -oE '12D3[A-Za-z0-9]+' "$EV/health.json" | head -1)"
kill $PID 2>/dev/null
echo "Send $EV to the OTHER host's PR comment for #366/#405 acceptance."
