#!/bin/sh
# start_network.sh — one-command Osiris Eye network start (PAPER-ONLY).
# Node + peer discovery/bootstrap + auto-evidence hook; keyless own-node
# ingest and dashboard are opt-in flags passed through, e.g.:
#   sh scripts/start_network.sh --keyless --dashboard
#   sh scripts/start_network.sh --bootstrap /ip4/<host>/tcp/4001/p2p/<PeerId>
# Live status: ~/.osiris-network/network-status.json
# Honesty: live_trading_authorized=false, acceptance=false,
# keyless licensed=false and never relayed to peers.
# Deployment: OSIRIS_RUST_VERIFIERS_ENV_FILE=<pinned env> (or
# OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS=1) fails closed unless every
# Rust verifier is digest-pinned + REQUIRED=1 before the node starts.
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ -n "${OSIRIS_RUST_VERIFIERS_ENV_FILE:-}" ] || [ "${OSIRIS_DEPLOYMENT_REQUIRE_RUST_VERIFIERS:-0}" = "1" ]; then
  if [ -n "${OSIRIS_RUST_VERIFIERS_ENV_FILE:-}" ]; then
    # Verify (parse-only) BEFORE sourcing: sourcing executes the file.
    python3 "$DIR/pin_rust_verifiers.py" check --env-file "$OSIRIS_RUST_VERIFIERS_ENV_FILE" >/dev/null || {
      echo "start_network: Rust verifier pinning preflight FAILED (fail-closed)" >&2; exit 1; }
    set -a; . "$OSIRIS_RUST_VERIFIERS_ENV_FILE"; set +a
  else
    python3 "$DIR/pin_rust_verifiers.py" check >/dev/null || {
      echo "start_network: Rust verifier pinning preflight FAILED (fail-closed)" >&2; exit 1; }
  fi
fi
exec python3 "$DIR/network_bootstrap.py" start "$@"
