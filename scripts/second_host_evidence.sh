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

# Topology class from the peer multiaddr host part. Must stay in lockstep
# with classify_peer() in scripts/check_second_host_evidence.py: only
# 100.64.0.0/10 (RFC 6598 CGNAT, used by Tailscale) is overlay; RFC1918 /
# link-local / reserved addresses are never "cross-host" evidence.
classify_peer() {
  case "$1" in
    "") echo single-node ;;
    /ip4/127.*|/ip6/::1/*) echo loopback ;;
    /ip4/10.*|/ip4/192.168.*|/ip4/192.0.2.*|/ip4/198.51.100.*|/ip4/203.0.113.*|/ip4/198.1[89].*|/ip6/2001:db8:*|/ip6/2001:DB8:*|/ip4/172.1[6-9].*|/ip4/172.2[0-9].*|/ip4/172.3[01].*|/ip6/f[cd]*/*|/ip6/F[CD]*/*) echo private-lan ;;
    /ip4/169.254.*|/ip6/fe[89ab]*/*|/ip6/FE[89AB]*/*|/ip4/0.*|/ip4/22[4-9].*|/ip4/2[3-5][0-9].*) echo link-local ;;
    /ip4/100.6[4-9].*|/ip4/100.[7-9][0-9].*|/ip4/100.1[01][0-9].*|/ip4/100.12[0-7].*) echo overlay-candidate ;;
    /ip4/*|/ip6/*) echo cross-host-candidate ;;
    *) echo dns-unresolved ;;
  esac
}
json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\000-\037'
}
if [ "${1:-}" = "--classify" ]; then classify_peer "${2:-}"; exit 0; fi

PEER=""
SECONDS_RUN=30
DR=0
while [ $# -gt 0 ]; do
  case "$1" in
    --seconds)
      [ $# -ge 2 ] || { echo "--seconds needs a value" >&2; exit 2; }
      case "$2" in ''|*[!0-9]*) echo "--seconds must be an integer 1-3600" >&2; exit 2 ;; esac
      SECONDS_RUN="$2"; shift 2 ;;
    --dr) DR=1; shift ;;
    --help|-h) sed -n '2,16p' "$0"; exit 0 ;;
    /ip4/*|/ip6/*|/dns4/*|/dns6/*|/dnsaddr/*) PEER="$1"; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "${#SECONDS_RUN}" -gt 4 ] || [ "$SECONDS_RUN" -lt 1 ] || [ "$SECONDS_RUN" -gt 3600 ]; then
  echo "--seconds must be an integer 1-3600" >&2; exit 2
fi
for _port in "${OSIRIS_LISTEN_PORT:-4001}" "${OSIRIS_HEALTH_PORT:-19090}"; do
  case "$_port" in ''|*[!0-9]*) echo "listen/health port must be numeric" >&2; exit 2 ;; esac
  if [ "${#_port}" -gt 5 ] || [ "$_port" -lt 1 ] || [ "$_port" -gt 65535 ]; then
    echo "listen/health port out of range" >&2; exit 2
  fi
done

TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="evidence-second-host-$TS"
if [ -e "$OUT" ] || [ -L "$OUT" ]; then OUT="$OUT-$$"; fi
if [ -e "$OUT" ] || [ -L "$OUT" ]; then
  echo "evidence dir already exists: $OUT" >&2; exit 2
fi
mkdir "$OUT" || exit 2
LOG="$OUT/node.log"
STATE=$(mktemp -d 2>/dev/null || mktemp -d -t osiris-state) || exit 2
chmod 700 "$STATE" 2>/dev/null || true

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

CLASS=$(classify_peer "$PEER")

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
# On interrupt the ephemeral state (private keys) must not be left behind;
# on the normal path it is removed after the optional DR backup below.
trap 'cleanup; rm -rf "$STATE"; exit 3' INT TERM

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
CONNECTED=$(grep -c 'peer_connected=' "$LOG" 2>/dev/null); CONNECTED=${CONNECTED:-0}
RELAYED=$(grep -m1 'peer_connection_path' "$LOG" 2>/dev/null | sed 's/.*relayed=//' | awk '{print $1}')
[ -n "$RELAYED" ] || RELAYED="not-observed"

cleanup; sleep 1; kill -9 "$NODE_PID" 2>/dev/null; trap - INT TERM

# --- optional local DR timing (labelled local-only, NOT two-machine) ---
DR_JSON="null"
DR_FAIL=0
if [ "$DR" = 1 ]; then
  T0=$(date +%s)
  # Private identity keys must never enter the shareable evidence bundle.
  if tar --exclude='./node.key' --exclude='./transport.key' --exclude='*.key' \
       -cf "$OUT/state-backup.tar" -C "$STATE" . 2>/dev/null; then
    BACKUP_SHA=$(sha256sum "$OUT/state-backup.tar" 2>/dev/null | cut -d' ' -f1)
    mkdir -p "$OUT/restore-check"
    if [ -z "$BACKUP_SHA" ] || \
       ! tar -xf "$OUT/state-backup.tar" -C "$OUT/restore-check" 2>/dev/null; then
      DR_FAIL=1
    fi
  else
    DR_FAIL=1; BACKUP_SHA=""
  fi
  T1=$(date +%s)
  if [ "$DR_FAIL" = 1 ]; then
    DR_JSON="{\"scope\":\"local-only-not-two-machine\",\"error\":\"backup-or-restore-failed\",\"private_keys_excluded\":true}"
  else
    DR_JSON="{\"scope\":\"local-only-not-two-machine\",\"backup_sha256\":\"$BACKUP_SHA\",\"backup_restore_seconds\":$((T1 - T0)),\"private_keys_excluded\":true}"
  fi
fi
rm -rf "$STATE"

RESULT="fail"
EXIT=3
if [ "$HEALTH_OK" = 1 ] && [ -n "$PEER_ID" ]; then
  if [ -z "$PEER" ]; then RESULT="single-node-healthy"; EXIT=0
  elif [ "$CONNECTED" -gt 0 ]; then RESULT="peer-connected"; EXIT=0
  else RESULT="peer-not-connected"; EXIT=3; fi
fi

HOSTNAME_E=$(json_escape "$HOSTNAME_V"); UNAME_E=$(json_escape "$UNAME_V")
LISTENER_E=$(json_escape "$LISTENER"); PEER_E=$(json_escape "$PEER")
PEER_ID_E=$(json_escape "$PEER_ID"); TAILSCALE_E=$(json_escape "$TAILSCALE_IP")
cat >"$OUT/evidence.json" <<EOF
{
  "schema": "osiris.second-host-evidence.v1",
  "captured_at_utc": "$TS",
  "classification": "$CLASS",
  "result": "$RESULT",
  "live_trading_authorized": false,
  "paper_only": true,
  "host": {"hostname": "$HOSTNAME_E", "uname": "$UNAME_E", "tailscale_ipv4": "$TAILSCALE_E"},
  "git_head": "$GIT_HEAD",
  "binary_sha256": "$BIN_SHA",
  "peer_id": "$PEER_ID_E",
  "listener_address": "$LISTENER_E",
  "bootstrap_peer": "$PEER_E",
  "peer_connected_count": $CONNECTED,
  "connection_relayed": "$RELAYED",
  "health_ok": $HEALTH_OK,
  "dr": $DR_JSON,
  "limitations": [
    "single run; not a soak, not independent review",
    "loopback class proves local wiring only",
    "overlay-candidate class proves overlay reachability, not public NAT traversal or relay/DCUtR acceptance",
    "acceptance rows in docs/external-packets/366-405-second-host-acceptance-runbook.md still require independent hosts and reviewer"
  ]
}
EOF

if [ "$DR_FAIL" = 1 ] && [ "$EXIT" = 0 ]; then EXIT=3; fi
echo "evidence: $OUT/evidence.json result=$RESULT class=$CLASS peer_id=$PEER_ID"
echo "share this listener address with the other host: $LISTENER"
exit $EXIT
