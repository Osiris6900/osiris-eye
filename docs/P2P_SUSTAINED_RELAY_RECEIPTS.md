# Sustained encrypted receipt delivery + relay failure/recovery (same host)

`scripts/test_p2p_sustained_relay_receipts.py` closes the local evidence gap
between the two older harnesses: delivery receipts were only proven for a
single direct message (`test_p2p_delivery_receipts.py`) and relay E2EE only
for a single message without receipts (`test_p2p_core_relay_e2ee.py`).
Neither exercised sustained receipt-acknowledged delivery through a relay,
nor relay failure and recovery.

## Topology and phases

Three real OS processes on **one host, loopback only**: sender core node →
Circuit Relay v2 → recipient core node. mDNS, UPnP, AutoNAT, auto-relay and
hole punching are disabled and `OSIRIS_RELAY_ONLY=1` is set; the sender
bootstraps only the recipient's circuit address, and every observed
sender/recipient connection must be `relayed=true`.

## Gap found and fixed: relay outage silently became a direct connection

The first run of this harness (2026-12-22) passed phase 1 (25/25
acknowledged) and phase 2, but recovery never happened: after the relay was
killed, DHT/bootstrap query dials used identify-learned direct loopback
addresses and the sender connected to the recipient **directly**
(`relayed=false`), so it never re-dialed the circuit after the relay
restarted. Disabling hole punching does not prevent this. On one host or a
LAN, a relay outage was therefore masked as a direct connection and
relay-only evidence after any disconnect was invalid.

Fix: opt-in `OSIRIS_RELAY_ONLY=1` (default off, laptop-mesh defaults
unchanged; invalid values refuse startup). Under relay-only admission the
node rejects any established direct connection to an application peer
(`peer_rejected=<peer> reason=relay_only_direct_connection`, closing only
that connection), while relayed peer connections and the direct hop to a
configured relay — or the relay named by a circuit bootstrap address — stay
allowed. The harness records how many such rejections were observed
(timing-dependent) and asserts every sender/recipient connection stayed
relayed; the gate itself is unit-tested in `main.rs`.

1. **Sustained** — 25 (configurable `--messages`, 5..500) recipient-addressed
   E2EE observations, ack-gated one at a time. Each must yield the exact
   decrypted payload digest at the recipient, a signed delivery receipt, and
   the sender's `observation_delivery_acknowledged` with matching
   `message_id` and `envelope_sha256` before the next is sent. Ack latency
   min/median/p95/max is recorded.
2. **Relay failure** — the relay process is killed. Both circuit ends must
   drop (`peer_disconnected`), and a probe published during the bounded
   outage window must not be received or acknowledged. The probe outcome is
   recorded honestly as `publish_deferred_no_mesh` or
   `published_but_unconfirmed`; neither is delivery, and no acknowledgement
   is manufactured.
3. **Recovery** — the relay restarts with the same identity on the same
   loopback port. The recipient must re-reserve
   (`relay_reservation_accepted=true` again), the sender must reconnect via
   the circuit, and 5 further messages (`--recovery-messages`) must each be
   receipt-acknowledged exactly as in phase 1.

Cross-phase invariants: unique message IDs, relayed-only connections,
no observation plaintext in any process log, all processes alive at the end.

## Run

```bash
cargo build --locked --release --manifest-path services/p2p-node/Cargo.toml --bins
python scripts/test_p2p_sustained_relay_receipts.py --evidence /tmp/sustained-relay-receipts.json
```

The harness sets `OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS=5` (fastest
supported tick) so recovery is observable inside the harness budget;
production defaults are unchanged. Evidence JSON schema
`osiris.p2p.sustained-relay-receipts.v1` carries
`scope=same-host-multi-process-loopback`, `independent_hosts_verified=false`,
`public_nat_verified=false`, `paper_only=true` and
`live_trading_authorized=false`.

## Evidence boundary

This is **same-host multi-process evidence only**. It does not establish
independent-host delivery, public-internet NAT traversal, DCUtR, relay
diversity/failover across distinct relays, in-flight delivery during the
outage, or production uptime, and it promotes no release gate (T04/T18/T19
remain Partial pending genuine independent-host evidence). The outage probe
is not retransmitted automatically; a missing acknowledgement stays
`unconfirmed`, consistent with [P2P_DELIVERY_RECEIPTS.md](P2P_DELIVERY_RECEIPTS.md).

CI wiring note: the harness runs in CI transitively — the gating
`scripts/test_p2p_core_relay_e2ee.py` step in the `ci.yml` rust job executes
it as a subprocess and fails the job if it fails. It stays registered in
`PENDING_WORKFLOW_WIRING` in `scripts/check_ci_test_coverage.py` because it
has no direct workflow step yet: the automation GitHub App cannot push
`.github/workflows` changes, so the direct step next to the core-relay step
is prepared in `docs/CI_WORKFLOW_WIRING_PENDING.md` for an owner push, at
which point the pending entry and the transitive call are removed.
