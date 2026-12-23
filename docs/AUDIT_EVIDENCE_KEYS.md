# Audit evidence keys and anchors

Package 57 signs audit checkpoints and phase 18 evidence bundles with Ed25519.
The private key is not created by this repository and must not be committed.

## What is signed

- A checkpoint is the chain head hash, the sequence, the event count, and the
  time. It is written to a file outside the SQLite database.
- A phase 18 bundle signature covers the bundle hash. The hash covers every
  event.
- The paper book and the phase 16 journal are hash-chained on the server. Phase
  16 also stamps the actor and the timestamp. Caller sequence, actor, and hash
  fields are not the chain.
- `build_audit_chain` is still a caller-supplied calculator. Its
  `durable_storage` and `actor_authentication_verified` flags stay false. The
  fail-closed verifier reports that chain as `unverifiable`, never `ok`.

`ok` requires an intact chain, a server actor provisioned in
`OSIRIS_AUDIT_ACTOR`, and a signature that verifies against an external public
key. Anything missing is `unverifiable`. A broken link, a bad signature, or a
checkpoint that does not match the chain is `tampered`.

## Provision a key

Key custody is environment-only (see `docs/KEY_CUSTODY.md`): Python never
reads a private key file. Generate the key in your secret manager or on the
operator workstation, keep the private seed there, and inject it as
`OSIRIS_AUDIT_SIGNING_KEY` (standard-base64 32-byte seed or PKCS8 PEM text).
The legacy `OSIRIS_AUDIT_SIGNING_KEY_FILE` is refused fail-closed
(`key_file_refused`): checkpoints stay unsigned and verification stays
`unverifiable` until it is unset.

The *public* verifying key may still be a file
(`OSIRIS_AUDIT_VERIFYING_KEY_FILE`, SubjectPublicKeyInfo PEM or raw 32-byte
public key; symlinks refused). A verifier does not need the private key.
Do not put the private key on the command line, in chat, or in this repo.

```bash
export OSIRIS_AUDIT_SIGNING_KEY=<base64-seed-or-PEM-from-secret-manager>
export OSIRIS_AUDIT_VERIFYING_KEY_FILE=/var/lib/osiris/keys/audit-verify-key.pem
export OSIRIS_AUDIT_ACTOR=osiris-quant-api
export OSIRIS_AUDIT_ANCHOR_PATH=/var/lib/osiris/anchors/phase16.json
```

Both key variables are unset by default. With no signing key, checkpoints
and bundles say `unsigned` and verification returns `unverifiable`. The
process does not invent a key and does not exit because the variable is
empty.

## Write and check an anchor

The anchor is a local JSON file. It can also be a copy of that file committed
in git. Commit only the public checkpoint. Never commit the signing key.

```bash
python scripts/verify_audit_evidence.py checkpoint \
  --chain paper \
  --database "$OSIRIS_PAPER_EXECUTION_DB" \
  --anchor /var/lib/osiris/anchors/paper.json

python scripts/verify_audit_evidence.py verify \
  --chain paper \
  --database "$OSIRIS_PAPER_EXECUTION_DB" \
  --anchor /var/lib/osiris/anchors/paper.json \
  --public-key /var/lib/osiris/keys/audit-verify-key.pem
```

Phase 16 appends refresh `OSIRIS_AUDIT_ANCHOR_PATH` when that variable is set.
`OSIRIS_AUDIT_CHECKPOINT_EVERY` is an optional event interval. Unset means
every committed append. `0` disables the automatic refresh. The paper book does
not refresh an anchor from inside its write path; run the checkpoint command
on a schedule. That keeps this package independent of the open paper-book
changes.

Exit status is `0` for `ok`, `1` for `tampered`, and `2` for `unverifiable`
or an unsigned checkpoint.

A rewrite that rebuilds a consistent chain from genesis still matches the
in-database hashes. It does not match a checkpoint that was signed earlier and
kept outside the database. Replacing the anchor file as well fails the
signature unless the attacker has the private key. A git history of the public
checkpoint shows that replacement even when the working copy was overwritten.

## RFC 3161

Each checkpoint carries an RFC 3161 stub: the SHA-256 imprint of the checkpoint
body, `tsa_contacted: false`, and no token. No timestamp authority is
contacted, and `trusted_timestamp_verified` stays false. A checkpoint that
claims a token or a contacted authority is not accepted as time evidence.

## Hash-chained checkpoints: HMAC v1 and Ed25519 v2

The signed, hash-chained audit checkpoint
(`osiris_api.audit_checkpoint_signing`, Rust
`crates/risk-kernel/src/audit_checkpoint.rs`) has two generations.
v1 is HMAC-SHA256: every verifier must hold the shared secret
(`OSIRIS_P1_TRUST_SECRET`), so keep it operator-held off the journal
host. v2 is Ed25519 and preferred: the private seed lives only in
Rust key custody — `OSIRIS_AUDIT_CHECKPOINT_KEY_FILE` points at a
`0600` seed file (32 raw bytes or 64 hex) that only the digest-pinned
`key-custody` binary reads; Python passes a path, never key bytes,
and has no fallback signer. Verifiers pin only
`OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX` (32-byte public key, hex)
and `OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID`; the digest-pinned
`p1-trust-verify` binary is the only v2 verifier (no Python-only
mode, unconfigured fails closed), so a verifier host holds no
signing material and cannot forge checkpoints. The v2 canonical form
binds the signer id under a distinct domain separator, so v1 HMAC
signatures, attestation signatures, and other signers' checkpoints
cannot be reinterpreted as v2 evidence. Key rotation is a new
signer id + new pinned public key; old checkpoints keep verifying
under the old pin. This is internal implementation only — independent
cryptographic review is still pending and not claimed.

Producer wiring: `POST /platform/audit/checkpoint-create` is the v2
producer (`phase17_audit_checkpoint.create_signed_audit_checkpoint_v2`)
— signer identity from `OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID`, seed only
via `OSIRIS_AUDIT_CHECKPOINT_KEY_FILE` in Rust custody, optional
`prev_checkpoint_hash` chaining; unconfigured custody/signer fails
closed with no unsigned or v1 fallback.
`POST /platform/audit/checkpoint-verify` dispatches v2 records to the
Rust verifier before trusting any field, then journal-matches;
authenticity is claimed only when both pass. Step-by-step provisioning
(including out-of-band public-key pin confirmation — never
trust-on-first-use from a record's `public_key_hex` alone) is in
`docs/PHASE17_EXTERNAL_AUDIT_CHECKPOINTS.md`; placeholders for all
three `OSIRIS_AUDIT_CHECKPOINT_*` variables are in
`config/rust_verifiers.env.example`.

## Limits

This is not a hardware security module, a WORM volume, or a human identity
provider. Custody rules are in `docs/KEY_CUSTODY.md`. Hash integrity is not proof
that an event was true. `live_trading_authorized` and live execution stay false.
