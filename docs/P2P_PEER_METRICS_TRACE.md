# Local peer-metrics trace

`POST /control-plane/telemetry/collect` reads one numeric-loopback
`/peer-metrics` document. On success it stores that document and a trace
named `p2p.local_peer_metrics`.

The trace attributes and the `osiris_p2p_*` gauges on
`GET /control-plane/metrics` are sums from that document: peer count,
connections, disconnects, published messages, verified receipts, and
unconfirmed timeouts. Peer ids are not copied into the trace or the gauges.
`independent_host_provenance_verified` is false.

No `osiris_p2p_*` series is emitted when a snapshot has not been collected,
or when the stored document fails the counter contract. A failed collect
does not write a zero-valued gauge or a trace.

The trace remains in the local telemetry outbox until an operator exports it
with the existing control-plane export. Export to a collector, retention, and
an approved production SLO are not done here. This is one local process. It
does not move T17 and it does not authorize live trading.
