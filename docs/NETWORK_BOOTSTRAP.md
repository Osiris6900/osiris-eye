# Network bootstrap — one-command start (PAPER-ONLY)

Code is finished now so that when the network is switched on, it completes
by itself. One command starts the node, discovery, and every hook:

```bash
sh scripts/start_network.sh                       # node + discovery + evidence hook
sh scripts/start_network.sh --keyless --dashboard # + own-node keyless data + dashboard API
sh scripts/start_network.sh --bootstrap /ip4/<host>/tcp/4001/p2p/<PeerId>
python3 scripts/network_bootstrap.py plan         # resolved config, starts nothing
python3 scripts/network_bootstrap.py local-mesh --nodes 3 --seconds 60
```

If the Rust binary is not built yet, `start` fails closed with the build
command, or builds it with `--build`
(`cargo build --locked --manifest-path services/p2p-node/Cargo.toml --bin osiris-p2p-node`).

## What starts

1. **P2P node** (`osiris-p2p-node`) with a durable state dir
   (`~/.osiris-network` by default): identity/transport keys, peer cache
   for restart rejoin, revocation registry, replay cache. Listen
   `/ip4/0.0.0.0/tcp/4001`, health `http://127.0.0.1:19090/health`.
2. **Peer discovery / bootstrap config**, resolved in order:
   `--bootstrap` flags → `OSIRIS_BOOTSTRAP_PEERS` →
   `deploy/p2p/bootstrap-peers.txt` (the community seed file the node also
   fetches over HTTPS). Every entry must end in `/p2p/<peer-id>`;
   placeholder/example entries are refused and reported, never dialled.
   Validation is strict: the host must match its component family
   (`ip4`/`ip6`/`dns*`), the port must be 1–65535, unspecified /
   multicast / reserved / documentation (TEST-NET) hosts are refused,
   and unknown trailing components are rejected rather than ignored.
   An explicitly named `--binary`/`OSIRIS_P2P_BINARY` that is missing
   fails closed instead of silently running a different binary, and
   out-of-range numeric flags (ports, intervals, node count) exit 2.
   mDNS (LAN discovery) is on by default (`--no-mdns` to disable); the
   peer cache rejoins known peers after restart without fixed config.
   With no bootstrap configured the node still starts and discovers on
   the LAN — status honestly reports
   `join_mode=mdns_and_peer_cache_only_no_bootstrap_configured` and
   `public_bootstrap_available=false` until a real public seed exists.
   To join a wider network later, add one long-lived public peer to
   `deploy/p2p/bootstrap-peers.txt` or pass `--bootstrap`.
3. **Auto-evidence hook** (`host_auto_evidence.py watch`, on by default,
   `--no-evidence` to disable): the first real second-host join
   automatically builds the second-host evidence bundle, validates it
   with the existing checkers, and writes an issue-comment draft under
   `<state-dir>/evidence-auto/`. It never posts anything;
   `acceptance=false` always — independent-host review remains external.
4. **Keyless data, own node only** (`--keyless`): Coinbase/Kraken public
   bars (defaults; 19 keyless sources registered in total — see
   [KEYLESS_PIPELINE.md](KEYLESS_PIPELINE.md)) ingest into the local
   hash-chained archive on an interval and are published to this node's
   dashboard/status only (`broadcast_scope=own_node_only`). Keyless is
   not licensed: `licensed=false`, `relay_to_peers_authorized=false`,
   `redistribution_authorized=false` on every record and status.
   Nothing keyless is ever broadcast to peers. Per the owner decision of
   2026-12-23 ([OWNER_DECISIONS_2026_12_23.md](OWNER_DECISIONS_2026_12_23.md))
   no vendor licence will be purchased for the owner's own use; peer
   relay would still require a real licence and a new decision.
5. **Dashboard live status**: `<state-dir>/network-status.json` is
   rewritten atomically every status interval (peer id, *currently*
   connected peers from connect/disconnect log events — cumulative
   history is reported separately as `ever_connected_peers` — bootstrap
   classification, keyless summary, evidence-hook state, health URL).
   A dashboard/evidence child that exits is reported as exited (the
   evidence hook's exit 0 is `collected_bundle_ready_acceptance_false`),
   never left claiming to run. `--dashboard` also launches the
   quant-api (uvicorn, `127.0.0.1:8000`) when importable; if it is not,
   status reports `unavailable_uvicorn_or_api_not_importable` instead of
   pretending a dashboard is running.

If the node process exits, the supervisor exits non-zero with the final
status written — it never silently idles pretending the network is up.
SIGINT/SIGTERM shut the whole group down cleanly.

## Sustained local mesh

`local-mesh --nodes N --seconds S` runs N nodes on this host: node 0 is
the seed, the rest bootstrap from it, and the run passes only if every
non-seed node is *still connected* at sampling time while all nodes stay
up for the full window (a peer that joined and left does not pass). The result is labelled `scope=same_host_local_only`,
`independent_hosts_verified=false`, `public_nat_verified=false`,
`acceptance=false`. It proves the bootstrap code path end to end; it is
not independent-host or public-NAT evidence and closes no issue.

## Honesty labels (every status/plan/result)

`live_trading_authorized=false`, `paper_only=true`, `acceptance=false`,
`licensed=false`, `relay_to_peers_authorized=false`. The paper kill
switch defaults to `engaged`. External acceptance is unchanged:
independent hosts, independent reviewers, and vendor licences are still
required before any issue can honestly close — this bootstrap makes the
evidence arrive by itself when a real second host joins, it does not
manufacture that evidence.
