#!/usr/bin/env bash
# One peer of the public-relay evidence run. ROLE=a|b|c.
# PAPER-ONLY synthetic probes. Hosts are same-owner CI runners; this is a
# public-internet relay measurement, NOT independent-host acceptance.
set -euo pipefail
ROLE="${ROLE:?}"; BIN="${BIN:?}"; TMP="${TMP:?}"; RUN_ID="${RUN_ID:?}"; ATTEMPT="${ATTEMPT:?}"
case "$ROLE" in a|b|c) ;; *) echo "ROLE must be a, b or c" >&2; exit 2 ;; esac
mkdir -p "$TMP"
LOG="$TMP/peer-$ROLE.log"; FIFO="$TMP/peer-$ROLE.stdin"
rm -f "$FIFO"; mkfifo "$FIFO"
exec 3<>"$FIFO"
STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
dl() { python3 scripts/p2p_workflow_coordination.py download-artifact \
  --name "$1-$RUN_ID-$ATTEMPT" --destination "$TMP/$1.json" --timeout 900; }
wait_log() { # pattern attempts
  for _ in $(seq 1 "${2:-180}"); do
    grep -F "$1" "$LOG" >/dev/null 2>&1 && return 0; sleep 1
  done; echo "TIMEOUT waiting: $1"; cat "$LOG"; return 1
}
jget() { python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$1" "$2"; }

dl relay-endpoint
RELAY_ADDR="$(jget "$TMP/relay-endpoint.json" public_address)"
RELAY_PEER="$(jget "$TMP/relay-endpoint.json" peer_id)"

start_node() { # extra env assignments as args
  env OSIRIS_NODE_KEY="$TMP/peer-$ROLE.key" \
    OSIRIS_REPLAY_CACHE="$TMP/peer-$ROLE.replay" \
    OSIRIS_PEER_CACHE="$TMP/peer-$ROLE.peercache" \
    OSIRIS_PEER_KEY_STORE="$TMP/peer-$ROLE.peerkeys" \
    OSIRIS_LISTEN_ADDR="/ip4/0.0.0.0/tcp/0" \
    OSIRIS_RELAY_ADDRESSES="$RELAY_ADDR" \
    OSIRIS_AUTO_RELAY=1 OSIRIS_HOLE_PUNCH_ENABLED=1 OSIRIS_E2EE_ENABLED=1 \
    OSIRIS_MDNS_ENABLED=0 OSIRIS_UPNP_ENABLED=0 \
    OSIRIS_HEALTH_HTTP_ADDR="127.0.0.1:1911$1" "${@:2}" \
    "$BIN" <"$FIFO" >>"$LOG" 2>&1 &
  echo $! > "$TMP/peer-$ROLE.pid"
}
case "$ROLE" in a) HP=0;; b) HP=1;; c) HP=2;; esac
if [ "$ROLE" != a ]; then dl peer-a-endpoint; fi
BOOT=()
if [ "$ROLE" != a ]; then
  BOOT=("OSIRIS_BOOTSTRAP_PEERS=$(jget "$TMP/peer-a-endpoint.json" circuit_address)")
fi
start_node "$HP" "${BOOT[@]}"
wait_log "peer_id=" 60
PEER_ID="$(sed -n 's/^peer_id=//p' "$LOG" | head -n1)"
wait_log "relay_reservation_accepted=true" 240
CIRCUIT="$RELAY_ADDR/p2p-circuit/p2p/$PEER_ID"
printf '{"peer_id":"%s","circuit_address":"%s","hostname":"%s"}\n' \
  "$PEER_ID" "$CIRCUIT" "$(hostname)" > "$TMP/peer-$ROLE-endpoint.json"
echo "PEER_${ROLE^^}_READY peer=$PEER_ID circuit=$CIRCUIT"

# Publish own probe once mesh subscriptions appear; wait for the other two.
INSTRUMENT="OSIRIS-PUBLIC-RELAY-${ROLE^^}"
publish() { # instrument payload
  local digest; digest="$(printf '%s' "$2" | sha256sum | cut -d' ' -f1)"
  printf '{"schema":"osiris.observation.v1","instrument":"%s","observed_at":"%s","provider":"osiris-public-relay-ci","payload_sha256":"%s","payload":"%s"}\n' \
    "$1" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$digest" "$2" >&3
}
# Give gossipsub mesh time to form via relay, then publish (retry x3).
for i in 1 2 3; do sleep 10; publish "$INSTRUMENT" "public relay probe $ROLE $i"; done
RECEIVED=""
for other in A B C; do
  [ "$other" = "${ROLE^^}" ] && continue
  if wait_log "instrument=OSIRIS-PUBLIC-RELAY-$other" 240; then
    RECEIVED="$RECEIVED OSIRIS-PUBLIC-RELAY-$other"
  fi
done
echo "RECEIVED:$RECEIVED"

REVOCATION_JSON=null
if [ "$ROLE" = a ]; then
  # Revocation enforcement: restart A revoking C; B probe must arrive,
  # C probe must not. Labelled startup enforcement, not propagation.
  dl peer-c-endpoint; C_PEER="$(jget "$TMP/peer-c-endpoint.json" peer_id)"
  kill "$(cat "$TMP/peer-a.pid")" 2>/dev/null || true; sleep 3
  : > "$TMP/peer-a-phase2.log"; LOG="$TMP/peer-a-phase2.log"
  start_node 0 "OSIRIS_REVOKED_PEERS=$C_PEER"
  wait_log "peer_id=$PEER_ID" 60
  wait_log "relay_reservation_accepted=true" 240
  printf '{"revoked_peer_id":"%s"}\n' "$C_PEER" > "$TMP/a-revoked-ready.json"
  echo "A_REVOKED_READY revoked=$C_PEER"
  B_OK=false; C_OK=false
  wait_log "instrument=OSIRIS-PUBLIC-RELAY-B2" 240 && B_OK=true
  sleep 30
  grep -F "instrument=OSIRIS-PUBLIC-RELAY-C2" "$LOG" >/dev/null 2>&1 && C_OK=true
  REVOCATION_JSON="{\"revoked_peer_id\":\"$C_PEER\",\"revoked_peer_rejected_on_other_host\":$([ "$C_OK" = false ] && echo true || echo false),\"rotated_key_admitted\":false,\"old_key_rejected\":$([ "$C_OK" = false ] && echo true || echo false),\"enforcement\":\"startup_revoked_peers_on_restarted_host_a\",\"b_probe_still_delivered\":$B_OK}"
else
  dl a-revoked-ready || true
  sleep 15
  publish "OSIRIS-PUBLIC-RELAY-${ROLE^^}2" "post revocation probe $ROLE"
  sleep 45
fi

HOLE=false; grep -F "hole_punch_succeeded" "$TMP"/peer-$ROLE*.log >/dev/null 2>&1 && HOLE=true
# Values pass through the environment, never shell interpolation into code:
# a hostile peer id / hostname in a log line must not become Python source.
export ROLE PEER_ID CIRCUIT INSTRUMENT RECEIVED HOLE STARTED REVOCATION_JSON TMP
python3 - <<'PYEOF'
import datetime, hashlib, json, os, socket
env = os.environ
with open(env["BIN"], "rb") as fh:
    binary_sha256 = hashlib.sha256(fh.read()).hexdigest()
result = {
  "host_id": "ci-peer-" + env["ROLE"], "hostname": socket.gethostname(),
  "peer_id": env["PEER_ID"], "git_head": env["GITHUB_SHA"],
  "binary_sha256": binary_sha256,
  "nat_type": "nat", "circuit_address": env["CIRCUIT"],
  "probe_instrument": env["INSTRUMENT"],
  "received_instruments": env["RECEIVED"].split(),
  "reservation_accepted": True, "e2ee_enabled": True,
  "hole_punch_succeeded": env["HOLE"] == "true",
  "started_at_utc": env["STARTED"],
  "ended_at_utc": datetime.datetime.now(
      datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
  "revocation": json.loads(env["REVOCATION_JSON"]),
}
with open(os.path.join(env["TMP"], "peer-" + env["ROLE"] + "-result.json"), "w") as fh:
    json.dump(result, fh, indent=2)
PYEOF
kill "$(cat "$TMP/peer-$ROLE.pid")" 2>/dev/null || true
echo "PEER_${ROLE^^}_DONE received=$RECEIVED hole_punch=$HOLE"
