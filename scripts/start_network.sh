#!/bin/sh
# start_network.sh — one-command Osiris Eye network start (PAPER-ONLY).
# Node + peer discovery/bootstrap + auto-evidence hook; keyless own-node
# ingest and dashboard are opt-in flags passed through, e.g.:
#   sh scripts/start_network.sh --keyless --dashboard
#   sh scripts/start_network.sh --bootstrap /ip4/<host>/tcp/4001/p2p/<PeerId>
# Live status: ~/.osiris-network/network-status.json
# Honesty: live_trading_authorized=false, acceptance=false,
# keyless licensed=false and never relayed to peers.
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/network_bootstrap.py" start "$@"
