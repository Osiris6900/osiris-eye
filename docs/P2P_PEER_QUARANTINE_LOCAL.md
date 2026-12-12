# Local peer quarantine

This is a local-only slice of issue #398. It does not close that issue, does
not update a release-gate checkbox, and is not multi-host trust acceptance.

`scripts/p2p_network_intelligence.py` still only ranks caller-supplied metrics.
A healthy rank is not verification and cannot admit, allowlist, or override a
blocked peer. `scripts/p2p_peer_quarantine.py` applies an explicit quarantine
reason. Quarantine only denies.

Severe reasons (`invalid_signature`, `eclipse_sybil_suspicion`, `equivocation`,
`operator`) do not expire. `malformed_message_flood` and `stale_heartbeat`
expire after their TTL and stay denied through the cooldown. A score below the
exit threshold does not release a ban. At capacity, only an already-expired
TTL ban can be removed, and only when its cooldown still fits. An active severe
ban is never evicted. If the ban table and the denylist are both full, the
new identity is not stored and admission stays closed for the life of that
in-memory object so an untracked peer is not admitted later. A score cannot
reopen it.

Manual release needs an operator id and a reason, appends an audit record, and
starts cooldown. It does not admit the peer. When the audit log is full, the
release is refused and the ban stays. `LIVE_EXECUTION_ENABLED` is false.

Multi-host trust acceptance remains a separate blocked gate. Restarting this
object is not that measurement.
