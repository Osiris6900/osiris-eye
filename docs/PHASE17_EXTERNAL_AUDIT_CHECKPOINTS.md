# Phase 17 — External Audit Checkpoints

Phase 17 adds operator-held checkpoints over the durable Phase 16 journal.
Production checkpoints are **Ed25519 v2 signed and hash-chained**
(`osiris.audit-checkpoint.v2-ed25519`): the private seed lives only in
Rust key custody, Python never holds key bytes, and verification is
Rust-authoritative against an operator-pinned public key. A checkpoint
records an anchor ID, signer ID, sequence, event count, journal head
hash, predecessor checkpoint hash, and anchor time. Verification checks
the signature before trusting any field, then the referenced sequence
and hash against the current journal, detecting missing checkpoint rows
(including common truncation/rollback cases); the current journal must
also verify cleanly. A checkpoint remains verifiable after later events
are appended. Paper-only: every record and result carries
`live_trading_authorized=false`.

## API

- `POST /platform/audit/checkpoint-create` — body:
  `{"anchor_id":"vault-2026-11-03"}` plus optional
  `"prev_checkpoint_hash":"<previous checkpoint_hash>"` (genesis
  `00…0` by default). Produces a signed v2 record only: unconfigured
  signer or Rust key custody fails closed with HTTP 422 — it never
  returns an unsigned or v1 HMAC checkpoint.
- `POST /platform/audit/checkpoint-verify` — body:
  `{"checkpoint":{...}}` plus optional
  `"expected_prev_checkpoint_hash"` and `"prev_sequence"` for chain
  continuity. V2 records are signature-verified first, then matched
  against the journal; `external_anchor_authenticity_verified` is
  `true` only when both pass. Unsigned records (phase 18 bundle
  compatibility) still match-check but always report authenticity
  `false`; a record claiming any other schema is rejected, never
  silently downgraded.

## Operator provisioning (producer + verifier)

Template: `config/rust_verifiers.env.example` (placeholders fail
closed; pin real binary digests per
`docs/DEPLOYMENT_RUST_VERIFIER_PINNING.md`).

1. On the operator/producer host, generate a 32-byte Ed25519 seed in
   your secret manager or with a CSPRNG, and store it as the file
   `OSIRIS_AUDIT_CHECKPOINT_KEY_FILE` points at, mode `0600` from
   creation. Only the digest-pinned Rust `key-custody` binary reads
   it. Never commit the seed, paste it in chat, or put it on a
   command line.
2. Set `OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID` (stable signer identity,
   e.g. `audit-signer-1`) on the producer. Signer identity comes from
   this configuration, never from the request body.
3. Pin the verifier out-of-band: set
   `OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX` (the signer's public
   key, hex) and the same `OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID` on
   verifier hosts, alongside the pinned `p1-trust-verify` binary
   (`OSIRIS_P1_RUST_BIN`/`_SHA256`/`_REQUIRED=1`). The public key is
   returned as `public_key_hex` on the first signed checkpoint —
   confirm it through an independent channel before pinning; do not
   trust-on-first-use from the record alone. A verifier host holds no
   signing material and cannot forge checkpoints.
4. Rotation = new seed + new signer ID + new pinned public key;
   old checkpoints keep verifying only while the old pin is retained
   for them.

## Operational requirements and limitations

Copy checkpoint JSON to an independently controlled system (for example,
a separately administered immutable evidence store). If the checkpoint is
stored only beside the SQLite database, a privileged actor may rewrite both.
The v2 signature proves the checkpoint was produced by the pinned
signer key; it is not a trusted timestamp, WORM guarantee, replication
service, or proof that the original event was true. Any invalid or
unavailable evidence must remain a control failure; this feature never
enables new risk or live execution. This wiring promotes no gate by
itself (external reviewer/host evidence remains separate).
