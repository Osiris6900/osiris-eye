# P0 Key Custody, Rust TOTP, and Per-Actor Ed25519 Attestation

Paper-only: `live_trading_authorized=false` always. Nothing here
authorizes live trading, and no external acceptance is claimed.

## What moved to Rust

`crates/risk-kernel/src/key_custody.rs` + the `key-custody` binary:

- **Secret-file custody.** Private keys and TOTP seeds are read only
  by Rust, from owner-only (`0600`) regular files: symlinks rejected
  (including `O_NOFOLLOW` on Linux), any group/other permission bit
  rejected, bounded reads (4 KiB cap), no-overwrite `0600` creation,
  secret buffers overwritten on drop and never printed.
- **TOTP verification in Rust** (RFC 4226/6238, HMAC-SHA-1 pinned by
  RFC known-answer vectors): ±1 counter window, constant-time
  comparison of every candidate, replay rejection (matched counter
  must strictly advance), malformed seed/code/time fails closed.
- **Per-actor Ed25519 attestation** (`ed25519-dalek`, already used by
  `services/p2p-node`; Ed25519 is never hand-rolled). Each actor
  signs with its own key; the verifier is a different actor
  (`verifier != signer` enforced) holding only a public-key
  **actor registry with revocation** and per-actor role grants, so a
  signature valid for one role cannot be replayed as another
  (role confusion), revoked actors fail even with valid signatures,
  and tampering with subject/artifact/nonce/expiry breaks
  verification. Canonical form
  `osiris.integration-gate.v3-ed25519|role|actor|subject|artifact_sha256|issued_us|expires_us|nonce`
  is domain-separated from the HMAC v2 form and rejects
  separator/control-bearing fields. Golden vectors (RFC 8032 plus a
  pinned canonical-encoding signature) are in the Rust tests.

## Python bridge

`osiris_api.key_custody_rust_bridge` invokes the binary
digest-pinned (`OSIRIS_RUST_KEY_CUSTODY_BIN` +
`OSIRIS_RUST_KEY_CUSTODY_SHA256`), passes secret *paths* only via the
child environment, shape-checks verdicts, and treats
unavailable/disagreeing verdicts as rejection.
`OSIRIS_RUST_KEY_CUSTODY_REQUIRED=1` fails closed when unconfigured
instead of falling back to Python.

When `OSIRIS_TOTP_SECRET_DIR` is set with the binary,
`IdentityService.verify` delegates to Rust
(`<dir>/<actor>.totp`, `0600` enforced by Rust) and Python never
opens the sealed TOTP seed on that path. Unconfigured deployments
keep the legacy Python path and are reported honestly as
`python_only` by `rust_key_custody_status()`.

## Migration state and honest limits

- Ed25519 **augments** the shared-HMAC attestation; the HMAC path is
  unchanged and remains fail-closed during migration. The gate does
  not yet require Ed25519 co-signatures — wiring that requirement is
  a follow-up once actor keys are provisioned in custody files.
- The verify binary is stateless across processes: callers must
  claim a verified signature in their durable single-use registry
  (as the integration gate already does for HMAC evidence) so
  cross-process replay fails closed.
- Enrollment still creates the sealed Python seed; provisioning
  `0600` custody files (and retiring sealed seeds) is an operator
  procedure not automated here.
- **Independent cryptographic review (gate T06) is still pending.**
  This is internal implementation with known-answer/golden-vector
  tests only; it is not external review, certification, or
  acceptance evidence.
