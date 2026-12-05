# OSIRIS P2P local node telemetry for Admin Centre (T17)

The authenticated Admin Centre can optionally show a real **single-node**
`GET /health` response from the running Rust P2P process, alongside (but not
combined with) identity enrollment. This fixes the previous limitation where
the dashboard had only an enrolled-identity registry and could not distinguish
it from connected sessions.

## Setup

1. Start the Rust P2P node with `OSIRIS_HEALTH_HTTP_ADDR=127.0.0.1:9090`.
2. In the separately running Quant API process set
   `OSIRIS_P2P_LOCAL_HEALTH_PORT=9090`. Use a numeric local TCP port only.
3. Authenticate to the read-only Admin Centre and open **Network**.

The API always dials the literal `127.0.0.1`, never a user-provided
hostname/URL, follows no redirects, sends no credentials, times out after
0.3 seconds and reads at most 4096 bytes. It validates a fixed set of fields
and discards all unknown fields, including node PeerId. If the port is
unconfigured, invalid, inaccessible, or the response fails validation, the
local live node status stays **unavailable**; it does not fall back to counting
enrolled identities as currently connected peers.

These are **observations for one local process**, not a network-wide total,
time-series monitoring, independent host verification, cryptographically
authenticated attestation, public uptime, or production T17 signoff.
The source health endpoint must remain restricted to loopback.
No live trading or broker orders are enabled. PAPER-ONLY.

## Per-peer counters

The same loopback port also serves `GET /peer-metrics`. When
`OSIRIS_P2P_LOCAL_HEALTH_PORT` is set, the authenticated Admin Centre reads
that path with the same numeric-loopback, no-redirect, 0.3 second timeout
rules and a 256 KiB body cap. The Rust node fills the document from admitted
Noise connections, disconnects, published tracked messages, receipt timeouts,
and cryptographically verified admission receipts. Receipt latency is that
admission acknowledgement, not a ping RTT. The listener snapshot is replaced
when one of those events is recorded, and again on the health interval. A
counter does not appear on the endpoint until one of those publishes.

The admin projection keeps only the known counter fields. A contract failure,
an impossible counter (a receipt or timeout without a matching publish, or a
connected peer with zero connection events), or an unreachable port leaves
`local_peer_metrics.peer_count` and `peers` null. Empty `peers` is shown only
when the node itself reported no admitted peers. Health totals and these
per-peer counters are separate observations and are not rewritten into one
number. `independent_host_provenance_verified` and `authenticated_or_attested`
stay false. `evidence_class` is `single_process_loopback_probe`.

`peer_telemetry` becomes `local_node_peer_metrics` only after this probe
validates. A health-only success stays `local_node_loopback_health`.

### Local advisory alerts

`risk_status` adds flags only from that validated projection:

- `peer_receipt_timeout` when `unconfirmed_timeouts` is greater than zero.
  The message repeats that counter. It is cumulative since the node process
  started, not a rate.
- `peer_receipt_latency` when the latest verified-receipt sample is at least
  5000 ms. That number is a local advisory (`RECEIPT_LATENCY_ALERT_MS`), not
  an approved production SLO.
- `peer_metrics_unreadable` when the port is set and the probe fails, and
  only when `peer_count` and `peers` are null.

An unset port raises no peer alert. A disconnected peer is not alerted:
`disconnects` is a lifetime counter, and a rate needs a retained series this
process does not keep. Durable alert keys are the sha256 of the peer id
because the alert store accepts only `[a-z0-9_-]`. The message contains the
peer id. These flags do not authorize live trading and do not move T17.

### Operator file check

Save a `/peer-metrics` body and review the contract without contacting a host:

```bash
python scripts/validate_peer_metrics_snapshot.py peer-metrics.json
```

The script prints `osiris.peer-metrics-snapshot-review.v1` with
`evidence_class: operator_supplied_file` and
`independent_host_provenance_verified: false`. A valid file is not host
provenance and does not move T17.

## BLOCKED (external/human) — independent-host acceptance

Issue #365 and gate T17 stay open. This loopback probe and the file check do
not show that the counters were observed on independent hosts.

Unblock requires all of the following, produced by people and machines outside
this change:

1. Two or more independently administered hosts, each running the Rust node.
2. An operator capture from each host of the `/peer-metrics` response body,
   the UTC time, the host identity, and the path type (direct, relay, or NAT).
3. The sha256 of each captured body, checked with
   `scripts/validate_peer_metrics_snapshot.py`.
4. A reviewer who did not produce the capture, confirming the bytes match
   those hosts.
5. Acceptance recorded against the exact source SHA. Do not mark T17
   Implemented from the loopback probe alone.

Also still blocked for #376: delivery of traces to an operator-run collector,
retention and paging of those traces, and any production alert SLO. The 5000 ms
latency warning above is not that SLO. Disconnect-rate alerts stay blocked
until a retained per-peer series and an operator-approved threshold exist.

Release inventory stays 3 evidenced / 14 partial / 3 remaining.
