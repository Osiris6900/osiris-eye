#!/bin/sh
# host_auto_evidence_hook.sh — daemon hook: wait for the first real second-host
# join, then auto-collect the evidence bundle + issue-comment draft.
# PAPER-ONLY; acceptance=false always; the draft is never posted automatically.
# Usage: sh scripts/host_auto_evidence_hook.sh /ip4/<other>/tcp/4001/p2p/<PeerId> [node.log]
# Env: OSIRIS_HOST_STATE_DIR, OSIRIS_EVIDENCE_OUT_DIR, OSIRIS_P2P_BINARY,
#      OSIRIS_HEALTH_URL, OSIRIS_EVIDENCE_SYNTHETIC=1 (test fixtures only)
set -u
PEER="${1:-}"
LOG="${2:-node.log}"
# Fail closed on a missing/malformed peer: without a named /p2p/<PeerId> the
# watcher would wait out its full timeout and could attribute any unrelated
# join to the second host. Exit 2 (invalid input) immediately instead.
case "$PEER" in
  ''|*[[:space:]]*|*/p2p/|*/p2p/*/*)
    echo "usage: sh scripts/host_auto_evidence_hook.sh /ip4/<other>/tcp/4001/p2p/<PeerId> [node.log]" >&2
    exit 2
    ;;
  */p2p/?*) ;;
  *)
    echo "usage: sh scripts/host_auto_evidence_hook.sh /ip4/<other>/tcp/4001/p2p/<PeerId> [node.log]" >&2
    exit 2
    ;;
esac
if [ "$#" -gt 2 ]; then
  echo "usage: sh scripts/host_auto_evidence_hook.sh /ip4/<other>/tcp/4001/p2p/<PeerId> [node.log]" >&2
  exit 2
fi
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/host_auto_evidence.py" watch \
  --log "$LOG" \
  --bootstrap-peer "$PEER" \
  --state-dir "${OSIRIS_HOST_STATE_DIR:-$HOME/.osiris-host}" \
  --out-dir "${OSIRIS_EVIDENCE_OUT_DIR:-evidence-auto}"
