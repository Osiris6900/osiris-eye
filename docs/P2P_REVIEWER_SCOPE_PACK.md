# P2P reviewer scope pack

Status: **NOT COMMISSIONED**. Tracker #323, related #380 and #405. Gate T06
stays Remaining. This pack is the map a future independent reviewer would
use. It is not a signed report, not an appointment, and not release acceptance.
Live trading stays disabled (`live_trading_authorized=false`, PAPER-ONLY).

The machine-readable copy is `docs/P2P_REVIEWER_SCOPE_PACK.json`.
`scripts/check_reviewer_scope_pack.py` fails if that file claims a review
happened, names a reviewer, accepts T06, drops any required crypto surface
from the inventory below, or revives a stale claim. Filling in a reviewer
belongs in the intake checked by
`scripts/check_external_crypto_review_intake.py`, after the operator
actually commissions someone. That intake still cannot verify a signature,
independence, or report contents; it only rejects internally inconsistent
or placeholder approval declarations.

## What to read

- `docs/security-review-commission-scope.md`
- `docs/security-reviewer-intake-checklist.md`
- `docs/external-packets/323-380-reviewer-commissioning-packet.md`
- `docs/release/T06_EXTERNAL_CRYPTO_AUDIT_INTAKE.md`
- `docs/P2P_SECURITY_MODEL.md`
- `docs/P2P_TRANSPORT_THREAT_MODEL.md`
- `docs/P2P_RESILIENCE.md`
- `docs/P2P_DEPENDENCY_REVIEW.md`
- `docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md`
- `services/p2p-node/vendor/netlink-packet-core/VENDOR.md`

Dependency note: `paste` 1.0.15 (RUSTSEC-2024-0436) no longer appears in
either lockfile. It was eliminated by vendoring `netlink-packet-core`
0.8.2 with `pastey` substituted for `paste` (see the vendored `VENDOR.md`
above). Because the vendored crate is path-sourced, the OSV scan and the
registry SBOM do not cover its bytes; `SHA256SUMS` in that directory pins
them and `scripts/check_t01_residual.py` verifies the disposition. Hash
agreement is not proof the tree matches upstream beyond the two documented
line changes — that comparison is part of the independent review, and the
disposition does not accept T01 or T06.

Wire decoders and libFuzzer harnesses, the transport-defaults inventory,
and the T01 residual checker are in this tree. A fuzz harness is not a
coverage-guided campaign, and the default-deny operator profile is not
the process default.

## What to inspect

| Path | Question |
|---|---|
| `services/p2p-node/src/e2ee.rs` | Recipient X25519/HKDF/ChaCha20-Poly1305, key binding, low-order keys, zeroization, known-answer vectors, and the lack of a ratchet. |
| `services/quant-api/src/osiris_api/p2p_e2ee.py` | Second, Python envelope implementation: is it wire-compatible with the Rust envelope or a parallel protocol, and do low-order/canonical-encoding/replay checks match? |
| `services/quant-api/src/osiris_api/p2p_identity.py` | Ed25519 node identity, enrollment challenge proof-of-possession, challenge expiry/replay. |
| `services/p2p-node/src/delivery_receipt.rs` | Signed receipt acceptance, pending-attempt binding, and what a receipt does not attest. |
| `services/p2p-node/src/verified_receipt_bridge.rs` | Linux peer-credential bridge from verified receipt to local ledger spool; who can forge or replay an enqueue? |
| `services/p2p-node/src/revocation.rs` | Authority-signed revocation, sequence floors, and snapshot bounds. |
| `services/p2p-node/src/peer_auth.rs` | Unset allowlist means open admission. Revocation overrides trust. |
| `services/p2p-node/src/peer_trust.rs` | Trust scoring inputs: can a peer inflate its own trust or frame another peer? |
| `services/p2p-node/src/peer_key_store.rs` | Durable remote key bindings and epoch rollback rejection. |
| `services/p2p-node/src/paper_signal.rs` | Hand-rolled HMAC-SHA256, constant-time compare, secret zeroization, cross-language canonical contract; paper-only boundary. |
| `services/quant-api/src/osiris_api/paper_integration.py` | Quant-api side of the paper-signal HMAC contract and fail-closed defaults; no live-order path. |
| `services/p2p-node/src/wire_decode.rs` | Size-capped wire decoders feeding the fuzz targets; allocation bounds before signature work. |
| `services/p2p-node/fuzz/fuzz_targets/decode_encrypted_envelope.rs` | Fuzz harness coverage of envelope screening; a harness is not a coverage-guided campaign. |
| `services/p2p-node/src/main.rs` | Noise/Yamux transport, GossipSub strict signatures, UPnP, DCUtR, AutoNAT, relay defaults, replay journal, identity/transport key file creation and permissions. |
| `services/p2p-node/src/bin/relay.rs` | Standalone relay stays down unless OSIRIS_RELAY_SERVER_ENABLED=true. |
| `services/p2p-node/Cargo.toml` | Crypto dependency selection/features and the [patch.crates-io] vendoring entry. |
| `services/p2p-node/Cargo.lock` | Locked crypto crate versions; vendored netlink-packet-core is path-sourced with no registry checksum. |
| `services/p2p-node/vendor/netlink-packet-core/SHA256SUMS` | Vendored-crate byte pinning; compare against upstream 0.8.2 (crates.io checksum in VENDOR.md) beyond the two documented paste-to-pastey line changes. |

## Commands the reviewer can rerun

```sh
cargo test --locked --manifest-path services/p2p-node/Cargo.toml --all-targets
python3 scripts/check_release_gate_status.py
python3 scripts/check_p2p_known_vulnerable_locks.py services/p2p-node/Cargo.lock
python3 scripts/check_t01_residual.py
python3 scripts/check_reviewer_scope_pack.py
python3 -m unittest scripts/test_check_external_crypto_review_intake.py
python3 -m pytest services/quant-api/tests/test_p2p_e2ee.py -q
```

Record the exact SHA, toolchain, exit codes, and sanitized logs. Loopback and
single-process tests are not independent-host evidence.

## BLOCKED (external/human)

Unblock only when all of these exist:

1. A named independent reviewer or organization is appointed by the operator.
2. The operator and reviewer agree this scope, the disclosure rules, and the exact 40-character SHA.
3. The reviewer delivers a signed report or a verifiable signed-report reference.
4. Open critical and high findings have a fix commit and an independent retest, or the decision stays unapproved.

No field in this pack can be set to mark T06 accepted. Do not enable live trading.
