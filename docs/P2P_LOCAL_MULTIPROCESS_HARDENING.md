# P2P local multi-process hardening (worker #405)

Scope label, stated plainly: **same-host / loopback only**. Everything
below runs as multiple OS processes on one machine over `127.0.0.1`.
It is **not** independent-host evidence, **not** public NAT/DCUtR
evidence, and it promotes no delivery gate. Paper-only throughout
(`live_trading_authorized=false`); no issue is closed by this work.

## Local multi-process suite exercised

Existing process-level tests, run together as the local hardening set:

| Area | Test |
| --- | --- |
| 3-process E2EE delivery, non-recipient rejection | `scripts/test_p2p_e2ee_three_process.py` |
| Signed delivery receipts | `scripts/test_p2p_delivery_receipts.py` |
| Relay reservation + relayed delivery, identity persistence across restart | `scripts/test_p2p_three_process_relay.py` |
| Authority-signed revocation sync (3 nodes) | `scripts/test_p2p_global_revocation_sync.py` |
| Live-swarm revocation: disconnect + reconnect denial | `scripts/test_p2p_live_swarm_revocation.py` |
| Two-process observation exchange | `scripts/test_p2p_two_process.py` |
| Peer scoring / quarantine policy (offline) | `scripts/test_p2p_peer_quarantine.py`, `services/p2p-node/tests/peer_trust_policy.rs` |
| Gossip validation / forwarding disposition | unit tests in `services/p2p-node/src/main.rs` (`gossip_forwarding_disposition`, strict validation mode) |
| Relay quota, revocation policy, wire-decode bounds | `services/p2p-node/tests/{relay_quota,revocation_policy,wire_decode_property}.rs` |

Relay failure/recovery is covered locally by the relay test's
receiver restart (same key file, stable PeerId, fresh reservation)
and bootstrap restart/reconnect tests
(`scripts/test_p2p_bootstrap_restart.py`). A relay process dying
mid-circuit on a public network is **not** covered here.

## Hardening gaps fixed in this slice

Audit of unbounded per-peer state in `services/p2p-node/src/main.rs`
(most maps were already capped: pending revocation requests,
responders per request, pending receipts, paper-signal replay,
rejection-log keys, peer-trust tracking, net-guard connections):

1. **Revocation-sync responder requester map was Sybil-unbounded.**
   `RevocationSyncResponder::allow` inserted every fresh PeerId into
   `peer_windows` before the budget check and only pruned expired
   windows, so a flood of cheap identities inside one 60s window grew
   the map without bound even though every response was denied by
   the global budget. Now capped at `MAX_SYNC_REQUESTER_WINDOWS`
   (1024): expired windows prune first, a genuinely new requester at
   capacity is denied without being recorded, and already-tracked
   requesters keep their budget. Regression test:
   `revocation_sync_responder_requester_map_is_sybil_bounded`.
2. **`binding_accepted_logged` grew for the process lifetime.**
   The duplicate-log suppression set for accepted key bindings had
   no cap in open-network mode. Now capped at
   `MAX_BINDING_ACCEPTED_LOGGED` (4096) via
   `note_binding_accepted_logged`; at capacity new peers are not
   recorded and their acceptance line is suppressed, so the bound
   cannot be traded for a log flood. Regression test:
   `binding_accepted_logged_set_is_bounded_and_suppresses_at_capacity`.

## Still external / pending (unchanged)

- Independent second/third hosts with genuine cross-host evidence.
- Public NAT traversal / DCUtR hole-punching and public relay
  reachability (the public-tunnel relay route remains stopped).
- Independent reviewer sign-off and vendor feed licences.
- Gates remain 3 Implemented / 14 Partial / 3 Remaining; 0/33
  issues close-ready (2026-12-23, main through #837 @ `cf9726b`).
