# P2P reviewer scope pack

Status: **NOT COMMISSIONED**. Tracker #323, related #380 and #405. Gate T06
stays Remaining. This pack is the map a future independent reviewer would
use. It is not a signed report, not an appointment, and not release acceptance.
Live trading stays disabled.

The machine-readable copy is `docs/P2P_REVIEWER_SCOPE_PACK.json`.
`scripts/check_reviewer_scope_pack.py` fails if that file claims a review
happened, names a reviewer, or accepts T06. Filling in a reviewer belongs in
the intake checked by `scripts/check_external_crypto_review_intake.py`, after
the operator actually commissions someone. That intake still cannot verify a
signature.

## What to read

- `docs/security-review-commission-scope.md` — proposed statement of work.
- `docs/security-reviewer-intake-checklist.md` — operator checklist. Not evidence.
- `docs/P2P_SECURITY_MODEL.md` — implemented controls and the evidence boundary.
- `docs/P2P_RESILIENCE.md` — mDNS, UPnP, AutoNAT, DCUtR, and relay defaults.
- `docs/P2P_DEPENDENCY_REVIEW.md` and `docs/P2P_DEPENDENCY_ADVISORIES.json` —
  point-in-time OSV matching. paste 1.0.15 / RUSTSEC-2024-0436 remains.
- `docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md` — operator key handling.

In-flight scaffolding, not part of this tree until merged:

- #521 wire decoders and libFuzzer harnesses. Not a coverage-guided campaign.
- #525 transport inventory and a default-deny profile that is not the process default.
- #528 T01 paste residual visibility. Does not accept T01.

## What to inspect

| Path | Question |
|---|---|
| `services/p2p-node/src/e2ee.rs` | Recipient encryption, key binding, low-order X25519 keys, no ratchet. |
| `services/p2p-node/src/delivery_receipt.rs` | What a signed receipt attests, and what it does not. |
| `services/p2p-node/src/revocation.rs` | Authority signature, sequence floor, snapshot bounds. |
| `services/p2p-node/src/peer_auth.rs` | Unset allowlist is open admission. Revocation wins. |
| `services/p2p-node/src/peer_key_store.rs` | Durable bindings and epoch rollback. |
| `services/p2p-node/src/main.rs` | Noise, Yamux, GossipSub, NAT/relay defaults, replay journal. |
| `services/p2p-node/src/bin/relay.rs` | Relay process stays down unless explicitly enabled. |

## Commands the reviewer can rerun

```sh
cargo test --locked --manifest-path services/p2p-node/Cargo.toml --all-targets
python3 scripts/check_release_gate_status.py
python3 scripts/check_p2p_known_vulnerable_locks.py services/p2p-node/Cargo.lock
python3 -m unittest scripts/test_check_external_crypto_review_intake.py
```

Record the exact SHA, toolchain, exit codes, and sanitized logs. Loopback and
single-process tests are not independent-host evidence.

## BLOCKED (external/human)

Unblock only when all of these exist:

1. The operator appoints a named independent reviewer or organization.
2. Both sides agree this scope, disclosure rules, and the exact 40-character SHA.
3. The reviewer delivers a signed report or a verifiable signed-report reference.
4. Open critical and high findings have a fix commit and an independent retest, or the decision stays unapproved.

No field in this pack can be set to mark T06 accepted. Do not enable live trading.
