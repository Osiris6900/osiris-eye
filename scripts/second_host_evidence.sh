#!/bin/sh
# second_host_evidence.sh — one-command second-host P2P/DR evidence capture.
#
# Usage:
#   sh scripts/second_host_evidence.sh [PEER_MULTIADDR] [--seconds N] [--dr]
#
# PEER_MULTIADDR example: /ip4/100.124.213.34/tcp/4001/p2p/12D3KooW...
# (the other host's listener_ready address from its own run of this script)
#
# Works on Linux and Android/Termux (POSIX sh). PAPER-ONLY: this node never
# submits broker orders. Evidence is written to ./evidence-second-host-<ts>/
# as evidence.json + node.log. Results are recorded exactly as observed;
# a missing connection is a failure (exit 3), never dressed up as a pass.
# A loopback peer is labelled loopback and proves nothing about cross-host
# NAT/relay behaviour. Tailscale overlay runs prove overlay reachability,
# not public-internet NAT traversal.
set -u

PEER=""
SECONDS_RUN=30
DR=0
while [ $# -gt 0 ]; do
  case "$1" in
    --seconds) SECONDS_RUN="$2"; shift 2 ;;
    --dr) DR=1; shift ;;
    --help|-h) sed -n '2,16p' "$0"; exit 0 ;;
    /ip4/*|/ip6/*|/dns4/*|/dns6/*|/dnsaddr/*) PEER="$1"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="evidence-second-host-$TS"
mkdir -p "$OUT" || exit 2
LOG="$OUT/node.log"
STATE=$(mktemp -d 2>/dev/null || mktemp -d -t osiris-state) || exit 2

# --- locate or build the binary (fail closed with exact remedy) ---
BIN="${OSIRIS_P2P_BINARY:-}"
if [ -z "$BIN" ]; then
  for cand in ./osiris-p2p-node \
      services/p2p-node/target/release/osiris-p2p-node \
      "$HOME/osiris-eye/services/p2p-node/target/release/osiris-p2p-node"; do
    if [ -x "$cand" ]; then BIN="$cand"; break; fi
  done
fi
if [ -z "$BIN" ] && [ -f services/p2p-node/Cargo.toml ] && command -v cargo >/dev/null 2>&1; then
  echo "building osiris-p2p-node (release)..." >&2
  cargo build --release --locked --manifest-path services/p2p-node/Cargo.toml \
    --bin osiris-p2p-node >&2 || { echo "build failed" >&2; exit 2; }
  BIN="services/p2p-node/target/release/osiris-p2p-node"
fi
if [ -z "$BIN" ] || [ ! -x "$BIN" ]; then
  cat >&2 <<'EOF'
osiris-p2p-node binary not found. On Android/Termux run once:
  pkg install -y git rust
  git clone https://github.com/Osiris6900/osiris-eye.git
  cd osiris-eye && sh scripts/second_host_evidence.sh [PEER_MULTIADDR]
(first run compiles the node; later runs reuse it)
EOF
  exit 2
fi

# --- host facts (observed, not asserted) ---
HOSTNAME_V=$(hostname 2>/dev/null || echo unknown)
UNAME_V=$(uname -a 2>/dev/null || echo unknown)
BIN_SHA=$(sha256sum "$BIN" 2>/dev/null | cut -d' ' -f1)
[ -n "$BIN_SHA" ] || BIN_SHA="unavailable"
GIT_HEAD=$(git rev-parse HEAD 2>/dev/null || echo "not-a-git-checkout")
TAILSCALE_IP=""
if command -v tailscale >/dev/null 2>&1; then
  TAILSCALE_IP=$(tailscale ip -4 2>/dev/null | head -n 1)
fi

CLASS="single-node"
case "$PEER" in
  "") CLASS="single-node" ;;
  *"/ip4/127."*|*"/ip6/::1/"*) CLASS="loopback" ;;
  *"/ip4/100."*) CLASS="tailscale-overlay-candidate" ;;
  *) CLASS="cross-host-candidate" ;;
esac

PORT="${OSIRIS_LISTEN_PORT:-4001}"
HEALTH_PORT="${OSIRIS_HEALTH_PORT:-19090}"
echo "starting node: listen=/ip4/0.0.0.0/tcp/$PORT peer=${PEER:-none} class=$CLASS" >&2

OSIRIS_LISTEN_ADDR="/ip4/0.0.0.0/tcp/$PORT" \
OSIRIS_HEALTH_HTTP_ADDR="127.0.0.1:$HEALTH_PORT" \
OSIRIS_BOOTSTRAP_PEERS="$PEER" \
OSIRIS_NODE_KEY="$STATE/node.key" \
OSIRIS_TRANSPORT_KEY="$STATE/transport.key" \
OSIRIS_REVOCATION_REGISTRY="$STATE/revocations.json" \
OSIRIS_REPLAY_CACHE="$STATE/replay.json" \
OSIRIS_PEER_CACHE="$STATE/peer-cache.json" \
  "$BIN" >"$LOG" 2>&1 </dev/null &
NODE_PID=$!

cleanup() { kill "$NODE_PID" 2>/dev/null; }
trap cleanup INT TERM

# --- observe for the run window ---
HEALTH_OK=0
ELAPSED=0
while [ "$ELAPSED" -lt "$SECONDS_RUN" ]; do
  sleep 2; ELAPSED=$((ELAPSED + 2))
  if [ "$HEALTH_OK" = 0 ]; then
    if command -v curl >/dev/null 2>&1; then
      curl -fsS -m 3 "http://127.0.0.1:$HEALTH_PORT/health" >"$OUT/health.json" 2>/dev/null && HEALTH_OK=1
    elif command -v wget >/dev/null 2>&1; then
      wget -q -O "$OUT/health.json" "http://127.0.0.1:$HEALTH_PORT/health" 2>/dev/null && HEALTH_OK=1
    fi
  fi
  if [ -n "$PEER" ] && grep -q "peer_connected=" "$LOG" 2>/dev/null && [ "$ELAPSED" -ge 10 ]; then
    break
  fi
  kill -0 "$NODE_PID" 2>/dev/null || break
done

PEER_ID=$(grep -m1 '^peer_id=' "$LOG" 2>/dev/null | cut -d= -f2)
LISTENER=$(grep -m1 'listener_ready' "$LOG" 2>/dev/null | sed 's/.*address=//')
CONNECTED=$(grep -c 'peer_connected=' "$LOG" 2>/dev/null || echo 0)
RELAYED=$(grep -m1 'peer_connection_path' "$LOG" 2>/dev/null | sed 's/.*relayed=//')
[ -n "$RELAYED" ] || RELAYED="not-observed"

cleanup; sleep 1; kill -9 "$NODE_PID" 2>/dev/null; trap - INT TERM

# --- optional local DR timing (labelled local-only, NOT two-machine) ---
DR_JSON="null"
if [ "$DR" = 1 ]; then
  T0=$(date +%s)
  tar -cf "$OUT/state-backup.tar" -C "$STATE" . 2>/dev/null
  BACKUP_SHA=$(sha256sum "$OUT/state-backup.tar" 2>/dev/null | cut -d' ' -f1)
  mkdir -p "$OUT/restore-check"
  tar -xf "$OUT/state-backup.tar" -C "$OUT/restore-check" 2>/dev/null
  T1=$(date +%s)
  DR_JSON="{\"scope\":\"local-only-not-two-machine\",\"backup_sha256\":\"$BACKUP_SHA\",\"backup_restore_seconds\":$((T1 - T0))}"
fi

RESULT="fail"
EXIT=3
if [ "$HEALTH_OK" = 1 ] && [ -n "$PEER_ID" ]; then
  if [ -z "$PEER" ]; then RESULT="single-node-healthy"; EXIT=0
  elif [ "$CONNECTED" -gt 0 ]; then RESULT="peer-connected"; EXIT=0
  else RESULT="peer-not-connected"; EXIT=3; fi
fi

cat >"$OUT/evidence.json" <<EOF
{
  "schema": "osiris.second-host-evidence.v1",
  "captured_at_utc": "$TS",
  "classification": "$CLASS",
  "result": "$RESULT",
  "live_trading_authorized": false,
  "paper_only": true,
  "host": {"hostname": "$HOSTNAME_V", "uname": "$UNAME_V", "tailscale_ipv4": "$TAILSCALE_IP"},
  "git_head": "$GIT_HEAD",
  "binary_sha256": "$BIN_SHA",
  "peer_id": "$PEER_ID",
  "listener_address": "$LISTENER",
  "bootstrap_peer": "$PEER",
  "peer_connected_count": $CONNECTED,
  "connection_relayed": "$RELAYED",
  "health_ok": $HEALTH_OK,
  "dr": $DR_JSON,
  "limitations": [
    "single run; not a soak, not independent review",
    "loopback class proves local wiring only",
    "tailscale-overlay class proves overlay reachability, not public NAT traversal or relay/DCUtR acceptance",
    "acceptance rows in docs/external-packets/366-405-second-host-acceptance-runbook.md still require independent hosts and reviewer"
  ]
}
EOF

echo "evidence: $OUT/evidence.json result=$RESULT class=$CLASS peer_id=$PEER_ID"
echo "share this listener address with the other host: $LISTENER"
exit $EXIT
