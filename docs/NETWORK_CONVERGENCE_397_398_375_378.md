# Team NETWORK convergence layer — #397 #398 #375 #378

Paper-only (`live_trading_authorized=false` everywhere). This slice adds
`services/quant-api/src/osiris_api/research_lab/network_convergence.py`
plus deterministic tests; it does not promote any gate and is not
independent-host evidence (`independent_hosts_verified=false`).

## Audit of merged slices on main (de5181f)

| Issue | State | Already on main | Gap closed here |
|---|---|---|---|
| #397 Distributed state reconciliation | open | `research_lab/reconcile.py`: strict-JSON state diff + bounded replay guard | Actual node sync merge: order-independent convergence, content-digest dedupe, equivocation exclusion + quarantine advisory, tombstones |
| #398 Network trust and reputation | closed (#545) | `scripts/p2p_peer_quarantine.py`: bounded scoring, deny-only quarantine | Identity-bound trust: peer-id ↔ fingerprint binding, rebind/Sybil quarantine, only signature-verified behaviour scores, reputation never admits |
| #375 HA and split-brain safety | closed (#514) | Paper-writer incarnation fencing on one token | Quorum rule: strict-majority distinct voters, epoch fencing token, minority partition cannot write, same-epoch split brain fences both sides, lease expiry |
| #378 Time sync and event ordering | open | `research_lab/clock.py`: single-offset drift gate, sequence check, skew gate | Hybrid logical clock (monotonic under wall regression, future-skew rejection) and offset+drift (ppm) estimation from samples, fail-closed on outliers |

## Design invariants

- Same event set, any arrival order → same state and `state_digest`.
- Same `event_id`, different content → equivocation: every copy excluded
  (arrival order never picks a winner), quarantine advisory emitted.
- Trust layer is deny-only: `admitted` is always `False`; admission stays
  an explicit allowlist decision. Severe quarantine never auto-expires;
  release needs cooldown expiry plus explicit operator approval.
- A minority partition cannot reach quorum, claim leadership, or write.
  Stale-epoch fencing tokens and expired leases fail closed.
- Clock estimation fails closed on <3 samples, non-monotonic local time,
  non-finite values, residual outliers, or drift beyond the bound.

## Production wiring (same-host only)

The primitives are wired into the real verified-receipt gossip path,
Rust trust boundary first (Python proposes, Rust verifies):

- Rust `services/p2p-node/src/convergence.rs` mirrors the four
  primitives and `ConvergenceGate::admit_verified_receipt` runs in
  `main.rs` after receipt signature verification, before bridge/commit:
  quorum writer fence (#375), HLC future-skew bound (#378),
  peer-id ↔ identity-key fingerprint binding (#398), and the NodeSync
  equivocation guard (#397). Equivocation/rebind quarantines the peer
  sticky via `peer_trust` (`note_equivocation`/`note_identity_rebind`).
  Writer configuration: `OSIRIS_CONVERGENCE_CLUSTER_SIZE` (default 1),
  `OSIRIS_CONVERGENCE_EPOCH` (default 1), `OSIRIS_CONVERGENCE_VOTERS`
  (default the local peer). A multi-node cluster without strict-majority
  voters fails the claim and receipt commits fail closed; the lease is
  renewed on the receipt tick. Fence/binding/sync state is
  process-local.
- Python bridge `VerifiedReceiptConsumer` runs `HybridLogicalClock`
  and `NodeSync` (peek before the ledger write, record only after the
  durable commit, so a rejected delivery never consumes its event id)
  on every kernel-authenticated Rust receipt event. Identity binding
  and quorum fencing are not duplicated in Python: the envelope carries
  no identity fingerprint or voter set, and inventing either would be
  fabrication.

## Remaining external (pending, not fabricated)

- Independent-host / multi-host chaos evidence for #375 and cross-node
  acceptance for #397/#378 (second host, real network partitions, real
  clock drift between machines). The wiring above is same-host only:
  `independent_hosts_verified=false`.
- Durable/shared quorum and binding state across hosts (today the Rust
  gate state is process-local; a restart forgets bindings and the sync
  guard, with the durable receipt ledger as restart authority).
- Independent reviewer sign-off per repo acceptance rules.
- No live-trading authorization is implied by any of this.
