//! Rust-owned signing/verification of hash-chained audit checkpoints.
//!
//! The Python checkpoint (`phase17_audit_checkpoint`) was unsigned: anyone
//! able to rewrite the journal could also rewrite the checkpoint that was
//! supposed to detect the rewrite (`external_anchor_authenticity_verified`
//! was hard-coded `False`). This module is the trust-boundary half:
//! checkpoints are HMAC-SHA256 signed over a canonical form, each one
//! hash-chained to its predecessor, and verification is
//! verify-before-trust — the signature is checked before any field
//! (sequence, head hash, chain link) is believed.
//!
//! Two signing generations, both hash-chained and verify-before-trust:
//!
//! * **v1 HMAC-SHA256** (legacy): in-crate HMAC from
//!   [`crate::attestation`] (pinned by RFC 4231 vectors). Every verifier
//!   must hold the shared secret, so the secret must stay operator-held
//!   and off the journal host for the anchor to mean anything — a
//!   checkpoint verified with a secret stored beside the journal proves
//!   integrity against accidents, not against a privileged rewriter.
//! * **v2 Ed25519** (preferred): asymmetric signing reusing the
//!   `ed25519-dalek` dependency this crate already carries for per-actor
//!   attestation ([`crate::key_custody`], also used by
//!   `services/p2p-node`) — no new dependency, never hand-rolled. The
//!   private seed lives only in Rust key custody (the `key-custody`
//!   binary reads a `0600` seed file; Python passes a path, never key
//!   bytes). Verifiers pin only the public key + expected signer id, so
//!   a verifier host cannot forge checkpoints. The v2 canonical form
//!   has a distinct domain separator and binds `signer_id`, so a v1
//!   HMAC signature, an attestation signature, or another signer's
//!   checkpoint can never be reinterpreted as v2 audit evidence.
//!
//! Canonical signed forms (byte-identical to Python
//! `osiris_api.audit_checkpoint_signing`):
//! `osiris.audit-checkpoint.v1|anchor_id|sequence|event_count|head_hash|prev_checkpoint_hash|anchored_us`
//! `osiris.audit-checkpoint.v2-ed25519|anchor_id|signer_id|sequence|event_count|head_hash|prev_checkpoint_hash|anchored_us`
//!
//! Paper-only: a valid checkpoint never authorizes live trading.

use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};

use crate::attestation::{hmac_sha256, sha256, CLOCK_SKEW_US, MIN_SECRET_LEN};

/// `prev_checkpoint_hash` of the first checkpoint in a chain.
pub const GENESIS_PREV_HASH: &str =
    "0000000000000000000000000000000000000000000000000000000000000000";

#[derive(Debug, Clone, Copy)]
pub struct AuditCheckpoint<'a> {
    pub anchor_id: &'a str,
    pub sequence: i64,
    pub event_count: i64,
    pub head_hash: &'a str,
    pub prev_checkpoint_hash: &'a str,
    pub anchored_us: i64,
    pub signature: &'a str,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CheckpointFailure {
    Malformed,
    TrustNotConfigured,
    SignatureInvalid,
    ChainLinkMismatch,
    SequenceNotMonotonic,
    AnchoredInFuture,
    SignerMismatch,
}

impl CheckpointFailure {
    pub fn code(self) -> &'static str {
        match self {
            CheckpointFailure::Malformed => "audit_checkpoint_malformed",
            CheckpointFailure::TrustNotConfigured => "trust_not_configured",
            CheckpointFailure::SignatureInvalid => "audit_checkpoint_signature_invalid",
            CheckpointFailure::ChainLinkMismatch => "audit_checkpoint_chain_link_mismatch",
            CheckpointFailure::SequenceNotMonotonic => {
                "audit_checkpoint_sequence_not_monotonic"
            }
            CheckpointFailure::AnchoredInFuture => "audit_checkpoint_anchored_in_future",
            CheckpointFailure::SignerMismatch => "audit_checkpoint_signer_mismatch",
        }
    }
}

fn is_hex64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn clean_field(value: &str, max_len: usize) -> bool {
    !value.is_empty()
        && value.len() <= max_len
        && !value.bytes().any(|b| b < 32 || b == 127 || b == b'|')
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

fn to_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push_str(&format!("{b:02x}"));
    }
    out
}

pub fn checkpoint_message(cp: &AuditCheckpoint) -> String {
    format!(
        "osiris.audit-checkpoint.v1|{}|{}|{}|{}|{}|{}",
        cp.anchor_id,
        cp.sequence,
        cp.event_count,
        cp.head_hash,
        cp.prev_checkpoint_hash,
        cp.anchored_us
    )
}

/// Hash that the *next* checkpoint chains to. Covers the signed canonical
/// form, so altering any field (or the signature's inputs) breaks the link.
pub fn checkpoint_hash(cp: &AuditCheckpoint) -> String {
    to_hex(&sha256(checkpoint_message(cp).as_bytes()))
}

pub fn sign_checkpoint(secret: &[u8], cp: &AuditCheckpoint) -> Result<String, CheckpointFailure> {
    if secret.len() < MIN_SECRET_LEN {
        return Err(CheckpointFailure::TrustNotConfigured);
    }
    validate_shape(cp)?;
    Ok(to_hex(&hmac_sha256(
        secret,
        checkpoint_message(cp).as_bytes(),
    )))
}

fn validate_shape(cp: &AuditCheckpoint) -> Result<(), CheckpointFailure> {
    if !clean_field(cp.anchor_id, 128)
        || cp.sequence < 0
        || cp.event_count != cp.sequence + 1
        || !is_hex64(cp.head_hash)
        || !is_hex64(cp.prev_checkpoint_hash)
        || cp.anchored_us <= 0
    {
        return Err(CheckpointFailure::Malformed);
    }
    Ok(())
}

/// Verify-before-trust: shape, then signature, and only then chain link,
/// monotonicity and freshness against the caller's trusted predecessor.
/// `expected_prev_hash`/`prev_sequence` come from the last checkpoint the
/// caller already trusts (genesis: [`GENESIS_PREV_HASH`], sequence -1).
pub fn verify_checkpoint(
    secret: &[u8],
    cp: &AuditCheckpoint,
    expected_prev_hash: &str,
    prev_sequence: i64,
    now_us: i64,
) -> Result<String, CheckpointFailure> {
    if secret.len() < MIN_SECRET_LEN {
        return Err(CheckpointFailure::TrustNotConfigured);
    }
    validate_shape(cp)?;
    if !is_hex64(cp.signature) {
        return Err(CheckpointFailure::Malformed);
    }
    let expected = sign_checkpoint(secret, cp)?;
    if !constant_time_eq(expected.as_bytes(), cp.signature.as_bytes()) {
        return Err(CheckpointFailure::SignatureInvalid);
    }
    // Signature valid: fields may now be believed.
    if !constant_time_eq(cp.prev_checkpoint_hash.as_bytes(), expected_prev_hash.as_bytes()) {
        return Err(CheckpointFailure::ChainLinkMismatch);
    }
    if cp.sequence <= prev_sequence {
        return Err(CheckpointFailure::SequenceNotMonotonic);
    }
    if cp.anchored_us > now_us.saturating_add(CLOCK_SKEW_US) {
        return Err(CheckpointFailure::AnchoredInFuture);
    }
    Ok(checkpoint_hash(cp))
}

/// Verify a whole chain from genesis; returns the head checkpoint hash.
/// Any tampered, reordered, dropped or replayed checkpoint fails closed.
pub fn verify_chain(
    secret: &[u8],
    chain: &[AuditCheckpoint],
    now_us: i64,
) -> Result<String, CheckpointFailure> {
    if chain.is_empty() {
        return Err(CheckpointFailure::Malformed);
    }
    let mut prev_hash = GENESIS_PREV_HASH.to_string();
    let mut prev_sequence = -1i64;
    for cp in chain {
        prev_hash = verify_checkpoint(secret, cp, &prev_hash, prev_sequence, now_us)?;
        prev_sequence = cp.sequence;
    }
    Ok(prev_hash)
}

// ------------------------------------------------- Ed25519 (v2)

/// One Ed25519-signed audit checkpoint as presented to the verifier.
/// `signature_hex` is 128 lowercase hex chars (64 bytes); the signer's
/// public key is *not* part of the record's trust — verifiers pin it
/// out of band, so a record cannot nominate its own key.
#[derive(Debug, Clone, Copy)]
pub struct Ed25519AuditCheckpoint<'a> {
    pub anchor_id: &'a str,
    pub signer_id: &'a str,
    pub sequence: i64,
    pub event_count: i64,
    pub head_hash: &'a str,
    pub prev_checkpoint_hash: &'a str,
    pub anchored_us: i64,
    pub signature_hex: &'a str,
}

fn is_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn from_hex(value: &str) -> Option<Vec<u8>> {
    if value.len() % 2 != 0 || !is_hex(value, value.len()) {
        return None;
    }
    let nibble = |b: u8| -> Option<u8> {
        match b {
            b'0'..=b'9' => Some(b - b'0'),
            b'a'..=b'f' => Some(b - b'a' + 10),
            _ => None,
        }
    };
    let bytes = value.as_bytes();
    let mut out = Vec::with_capacity(value.len() / 2);
    let mut i = 0;
    while i < bytes.len() {
        out.push((nibble(bytes[i])? << 4) | nibble(bytes[i + 1])?);
        i += 2;
    }
    Some(out)
}

fn validate_shape_ed25519(cp: &Ed25519AuditCheckpoint) -> Result<(), CheckpointFailure> {
    if !clean_field(cp.anchor_id, 128)
        || !clean_field(cp.signer_id, 128)
        || cp.sequence < 0
        || cp.event_count != cp.sequence + 1
        || !is_hex64(cp.head_hash)
        || !is_hex64(cp.prev_checkpoint_hash)
        || cp.anchored_us <= 0
    {
        return Err(CheckpointFailure::Malformed);
    }
    Ok(())
}

pub fn checkpoint_message_ed25519(cp: &Ed25519AuditCheckpoint) -> String {
    format!(
        "osiris.audit-checkpoint.v2-ed25519|{}|{}|{}|{}|{}|{}|{}",
        cp.anchor_id,
        cp.signer_id,
        cp.sequence,
        cp.event_count,
        cp.head_hash,
        cp.prev_checkpoint_hash,
        cp.anchored_us
    )
}

/// Hash that the *next* v2 checkpoint chains to. The v2 domain
/// separator keeps v1 and v2 chains from ever linking into each other.
pub fn checkpoint_hash_ed25519(cp: &Ed25519AuditCheckpoint) -> String {
    to_hex(&sha256(checkpoint_message_ed25519(cp).as_bytes()))
}

/// Sign one v2 checkpoint. The seed must come from Rust custody
/// ([`crate::key_custody::read_secret_file`]); it is never accepted
/// from Python. Returns `(public_key_hex, signature_hex)`.
pub fn sign_checkpoint_ed25519(
    seed: &[u8; 32],
    cp: &Ed25519AuditCheckpoint,
) -> Result<(String, String), CheckpointFailure> {
    validate_shape_ed25519(cp)?;
    let key = SigningKey::from_bytes(seed);
    let signature = key.sign(checkpoint_message_ed25519(cp).as_bytes());
    Ok((
        to_hex(&key.verifying_key().to_bytes()),
        to_hex(&signature.to_bytes()),
    ))
}

/// Verify-before-trust for v2: shape, signer identity, then the
/// Ed25519 signature against the caller-pinned public key, and only
/// then chain link, monotonicity and freshness. `verifying_key_hex`
/// and `expected_signer_id` come from operator configuration, never
/// from the checkpoint record itself; a malformed pinned key is
/// `TrustNotConfigured`, not a pass. Returns the checkpoint hash.
pub fn verify_checkpoint_ed25519(
    verifying_key_hex: &str,
    expected_signer_id: &str,
    cp: &Ed25519AuditCheckpoint,
    expected_prev_hash: &str,
    prev_sequence: i64,
    now_us: i64,
) -> Result<String, CheckpointFailure> {
    if !clean_field(expected_signer_id, 128) {
        return Err(CheckpointFailure::TrustNotConfigured);
    }
    let key_raw = from_hex(verifying_key_hex)
        .filter(|raw| raw.len() == 32)
        .ok_or(CheckpointFailure::TrustNotConfigured)?;
    let key_bytes: [u8; 32] = key_raw
        .try_into()
        .map_err(|_| CheckpointFailure::TrustNotConfigured)?;
    // Reject non-canonical / small-order (weak) pinned keys up front:
    // a weak key would make signatures forgeable, so it is a
    // configuration failure, not merely an invalid signature.
    let verifying_key = VerifyingKey::from_bytes(&key_bytes)
        .map_err(|_| CheckpointFailure::TrustNotConfigured)?;
    if verifying_key.is_weak() {
        return Err(CheckpointFailure::TrustNotConfigured);
    }
    validate_shape_ed25519(cp)?;
    if cp.signer_id != expected_signer_id {
        // Role/signer confusion: another signer's (even validly
        // signed) checkpoint is not this anchor's evidence.
        return Err(CheckpointFailure::SignerMismatch);
    }
    if !is_hex(cp.signature_hex, 128) {
        return Err(CheckpointFailure::Malformed);
    }
    let sig_raw = from_hex(cp.signature_hex).ok_or(CheckpointFailure::Malformed)?;
    let sig_bytes: [u8; 64] = sig_raw
        .try_into()
        .map_err(|_| CheckpointFailure::Malformed)?;
    let signature = Signature::from_bytes(&sig_bytes);
    // verify_strict rejects small-order A/R components (malleability).
    if verifying_key
        .verify_strict(checkpoint_message_ed25519(cp).as_bytes(), &signature)
        .is_err()
    {
        return Err(CheckpointFailure::SignatureInvalid);
    }
    // Signature valid: fields may now be believed.
    if !constant_time_eq(cp.prev_checkpoint_hash.as_bytes(), expected_prev_hash.as_bytes()) {
        return Err(CheckpointFailure::ChainLinkMismatch);
    }
    if cp.sequence <= prev_sequence {
        return Err(CheckpointFailure::SequenceNotMonotonic);
    }
    if cp.anchored_us > now_us.saturating_add(CLOCK_SKEW_US) {
        return Err(CheckpointFailure::AnchoredInFuture);
    }
    Ok(checkpoint_hash_ed25519(cp))
}

/// Verify a whole v2 chain from genesis; returns the head checkpoint
/// hash. Any tampered, reordered, dropped or replayed checkpoint
/// fails closed.
pub fn verify_chain_ed25519(
    verifying_key_hex: &str,
    expected_signer_id: &str,
    chain: &[Ed25519AuditCheckpoint],
    now_us: i64,
) -> Result<String, CheckpointFailure> {
    if chain.is_empty() {
        return Err(CheckpointFailure::Malformed);
    }
    let mut prev_hash = GENESIS_PREV_HASH.to_string();
    let mut prev_sequence = -1i64;
    for cp in chain {
        prev_hash = verify_checkpoint_ed25519(
            verifying_key_hex,
            expected_signer_id,
            cp,
            &prev_hash,
            prev_sequence,
            now_us,
        )?;
        prev_sequence = cp.sequence;
    }
    Ok(prev_hash)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &[u8] = b"p1-test-secret-0123456789abcdef";
    const NOW: i64 = 1_800_000_100_000_000;

    fn unsigned<'a>(sequence: i64, prev: &'a str, head: &'a str) -> AuditCheckpoint<'a> {
        AuditCheckpoint {
            anchor_id: "anchor-1",
            sequence,
            event_count: sequence + 1,
            head_hash: head,
            prev_checkpoint_hash: prev,
            anchored_us: 1_800_000_000_000_000,
            signature: "",
        }
    }

    fn signed<'a>(
        sequence: i64,
        prev: &'a str,
        head: &'a str,
        sig: &'a str,
    ) -> AuditCheckpoint<'a> {
        let mut cp = unsigned(sequence, prev, head);
        cp.signature = sig;
        cp
    }

    #[test]
    fn golden_vector_matches_python() {
        // Computed independently with Python hmac/hashlib; the Python
        // suite pins the same vector (test_p1_trust_records.py).
        let head = "ab".repeat(32);
        let cp = unsigned(41, GENESIS_PREV_HASH, &head);
        assert_eq!(
            sign_checkpoint(SECRET, &cp).unwrap(),
            "1e24dc49d2211f840618c07a3d702165e402eb70a540403dc33ab0d142e97f3a"
        );
        assert_eq!(
            checkpoint_hash(&cp),
            "173262e434e97768a44dfd05bc05111a8cebb0a20d51ee56b2aab5c0b7aa4167"
        );
    }

    #[test]
    fn chain_verifies_and_tampering_fails() {
        let head1 = "ab".repeat(32);
        let head2 = "cd".repeat(32);
        let sig1 = sign_checkpoint(SECRET, &unsigned(41, GENESIS_PREV_HASH, &head1)).unwrap();
        let cp1 = signed(41, GENESIS_PREV_HASH, &head1, &sig1);
        let hash1 = checkpoint_hash(&cp1);
        let sig2 = sign_checkpoint(SECRET, &unsigned(99, &hash1, &head2)).unwrap();
        let cp2 = signed(99, &hash1, &head2, &sig2);
        assert!(verify_chain(SECRET, &[cp1, cp2], NOW).is_ok());

        // Tampered head hash after signing.
        let evil_head = "ef".repeat(32);
        let tampered = signed(99, &hash1, &evil_head, &sig2);
        assert_eq!(
            verify_chain(SECRET, &[cp1, tampered], NOW),
            Err(CheckpointFailure::SignatureInvalid)
        );
        // Dropped first checkpoint: chain link breaks.
        assert_eq!(
            verify_chain(SECRET, &[cp2], NOW),
            Err(CheckpointFailure::ChainLinkMismatch)
        );
        // Replayed older checkpoint: sequence not monotonic.
        assert_eq!(
            verify_chain(SECRET, &[cp1, cp2, cp1], NOW),
            Err(CheckpointFailure::ChainLinkMismatch)
        );
        // Wrong secret / short secret fail closed.
        assert_eq!(
            verify_chain(b"another-secret-0123456789abcdef", &[cp1], NOW),
            Err(CheckpointFailure::SignatureInvalid)
        );
        assert_eq!(
            verify_chain(b"short", &[cp1], NOW),
            Err(CheckpointFailure::TrustNotConfigured)
        );
    }

    #[test]
    fn malformed_and_future_rejected() {
        let head = "ab".repeat(32);
        let mut bad = unsigned(41, GENESIS_PREV_HASH, &head);
        bad.event_count = 7;
        assert_eq!(
            sign_checkpoint(SECRET, &bad),
            Err(CheckpointFailure::Malformed)
        );
        let sig = sign_checkpoint(SECRET, &unsigned(41, GENESIS_PREV_HASH, &head)).unwrap();
        let cp = signed(41, GENESIS_PREV_HASH, &head, &sig);
        assert_eq!(
            verify_checkpoint(SECRET, &cp, GENESIS_PREV_HASH, -1, 1_700_000_000_000_000),
            Err(CheckpointFailure::AnchoredInFuture)
        );
        assert_eq!(
            verify_chain(SECRET, &[], NOW),
            Err(CheckpointFailure::Malformed)
        );
    }

    // RFC 8032 TEST 1 seed; synthetic fixture only, never a real key.
    const ED_SEED: [u8; 32] = [
        0x9d, 0x61, 0xb1, 0x9d, 0xef, 0xfd, 0x5a, 0x60, 0xba, 0x84, 0x4a, 0xf4, 0x92, 0xec, 0x2c,
        0xc4, 0x44, 0x49, 0xc5, 0x69, 0x7b, 0x32, 0x69, 0x19, 0x70, 0x3b, 0xac, 0x03, 0x1c, 0xae,
        0x7f, 0x60,
    ];
    const ED_PUBLIC_KEY: &str =
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a";
    const SIGNER: &str = "audit-signer-1";

    fn unsigned_ed<'a>(
        sequence: i64,
        prev: &'a str,
        head: &'a str,
    ) -> Ed25519AuditCheckpoint<'a> {
        Ed25519AuditCheckpoint {
            anchor_id: "anchor-1",
            signer_id: SIGNER,
            sequence,
            event_count: sequence + 1,
            head_hash: head,
            prev_checkpoint_hash: prev,
            anchored_us: 1_800_000_000_000_000,
            signature_hex: "",
        }
    }

    fn signed_ed<'a>(
        sequence: i64,
        prev: &'a str,
        head: &'a str,
        sig: &'a str,
    ) -> Ed25519AuditCheckpoint<'a> {
        let mut cp = unsigned_ed(sequence, prev, head);
        cp.signature_hex = sig;
        cp
    }

    #[test]
    fn ed25519_golden_vector_matches_independent_python() {
        // Signature computed independently with the RFC 8032 reference
        // implementation in Python; the Python suite pins the same
        // vector (test_audit_checkpoint_ed25519.py). Deterministic
        // Ed25519 pins the canonical encoding byte-for-byte.
        let head = "ab".repeat(32);
        let cp = unsigned_ed(41, GENESIS_PREV_HASH, &head);
        let (public_key, signature) = sign_checkpoint_ed25519(&ED_SEED, &cp).unwrap();
        assert_eq!(public_key, ED_PUBLIC_KEY);
        assert_eq!(
            signature,
            "c0ccd342ff5a517db0330f6fb977adc928413d2e89e6e9ea8fa4120c6679f068173f5b489856609b4d3b1c8ea1bd4a42e976b543a58f6ff8a6cd98cb3b14ce0b"
        );
        assert_eq!(
            checkpoint_hash_ed25519(&cp),
            "918089c0ee7c12686a94845058522f1050f23f98c04361e720efe0db4492e34e"
        );
        let signed = signed_ed(41, GENESIS_PREV_HASH, &head, &signature);
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &signed,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Ok(checkpoint_hash_ed25519(&signed))
        );
    }

    #[test]
    fn ed25519_chain_verifies_and_tampering_fails() {
        let head1 = "ab".repeat(32);
        let head2 = "cd".repeat(32);
        let (_, sig1) =
            sign_checkpoint_ed25519(&ED_SEED, &unsigned_ed(41, GENESIS_PREV_HASH, &head1))
                .unwrap();
        let cp1 = signed_ed(41, GENESIS_PREV_HASH, &head1, &sig1);
        let hash1 = checkpoint_hash_ed25519(&cp1);
        let (_, sig2) =
            sign_checkpoint_ed25519(&ED_SEED, &unsigned_ed(99, &hash1, &head2)).unwrap();
        let cp2 = signed_ed(99, &hash1, &head2, &sig2);
        assert!(verify_chain_ed25519(ED_PUBLIC_KEY, SIGNER, &[cp1, cp2], NOW).is_ok());

        // Every signed field tampered after signing fails the signature.
        let evil_head = "ef".repeat(32);
        for tampered in [
            signed_ed(99, &hash1, &evil_head, &sig2),
            {
                let mut c = cp2;
                c.anchor_id = "anchor-2";
                c
            },
            {
                let mut c = cp2;
                c.anchored_us += 1;
                c
            },
            {
                let mut c = cp2;
                c.sequence = 100;
                c.event_count = 101;
                c
            },
        ] {
            assert_eq!(
                verify_chain_ed25519(ED_PUBLIC_KEY, SIGNER, &[cp1, tampered], NOW),
                Err(CheckpointFailure::SignatureInvalid)
            );
        }
        // Dropped first checkpoint / replayed older checkpoint.
        assert_eq!(
            verify_chain_ed25519(ED_PUBLIC_KEY, SIGNER, &[cp2], NOW),
            Err(CheckpointFailure::ChainLinkMismatch)
        );
        assert_eq!(
            verify_chain_ed25519(ED_PUBLIC_KEY, SIGNER, &[cp1, cp2, cp1], NOW),
            Err(CheckpointFailure::ChainLinkMismatch)
        );
        assert_eq!(
            verify_checkpoint_ed25519(ED_PUBLIC_KEY, SIGNER, &cp2, &hash1, 99, NOW),
            Err(CheckpointFailure::SequenceNotMonotonic)
        );
        // Future-anchored checkpoint.
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &cp1,
                GENESIS_PREV_HASH,
                -1,
                1_700_000_000_000_000
            ),
            Err(CheckpointFailure::AnchoredInFuture)
        );
        assert_eq!(
            verify_chain_ed25519(ED_PUBLIC_KEY, SIGNER, &[], NOW),
            Err(CheckpointFailure::Malformed)
        );
    }

    #[test]
    fn ed25519_signer_key_and_algorithm_confusion_fail_closed() {
        let head = "ab".repeat(32);
        let (_, sig) =
            sign_checkpoint_ed25519(&ED_SEED, &unsigned_ed(41, GENESIS_PREV_HASH, &head))
                .unwrap();
        let cp = signed_ed(41, GENESIS_PREV_HASH, &head, &sig);

        // Signer confusion: record claims another signer.
        let mut other_signer = cp;
        other_signer.signer_id = "audit-signer-2";
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &other_signer,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Err(CheckpointFailure::SignerMismatch)
        );
        // Verifier configured for a different signer than the record.
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                "audit-signer-2",
                &cp,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Err(CheckpointFailure::SignerMismatch)
        );
        // A different keypair signing the identical record (same
        // signer_id claim) fails against the pinned public key.
        let (_, foreign_sig) =
            sign_checkpoint_ed25519(&[7u8; 32], &unsigned_ed(41, GENESIS_PREV_HASH, &head))
                .unwrap();
        let foreign = signed_ed(41, GENESIS_PREV_HASH, &head, &foreign_sig);
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &foreign,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Err(CheckpointFailure::SignatureInvalid)
        );
        // Algorithm confusion: the v1 HMAC signature (64 hex) and a
        // doubled HMAC (128 hex) are never valid v2 evidence.
        let hmac_sig = sign_checkpoint(SECRET, &unsigned(41, GENESIS_PREV_HASH, &head)).unwrap();
        let as_v2 = signed_ed(41, GENESIS_PREV_HASH, &head, &hmac_sig);
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &as_v2,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Err(CheckpointFailure::Malformed)
        );
        let doubled = format!("{hmac_sig}{hmac_sig}");
        let as_v2 = signed_ed(41, GENESIS_PREV_HASH, &head, &doubled);
        assert_eq!(
            verify_checkpoint_ed25519(
                ED_PUBLIC_KEY,
                SIGNER,
                &as_v2,
                GENESIS_PREV_HASH,
                -1,
                NOW
            ),
            Err(CheckpointFailure::SignatureInvalid)
        );
        // Malformed / unconfigured pinned key fails closed, never passes.
        for bad_key in ["", "zz", &"ab".repeat(16), &"00".repeat(32)] {
            assert_eq!(
                verify_checkpoint_ed25519(bad_key, SIGNER, &cp, GENESIS_PREV_HASH, -1, NOW),
                Err(CheckpointFailure::TrustNotConfigured),
                "key {bad_key:?}"
            );
        }
        // Separator-bearing signer/anchor fields can never be signed.
        let mut bad = unsigned_ed(41, GENESIS_PREV_HASH, &head);
        bad.signer_id = "a|b";
        assert_eq!(
            sign_checkpoint_ed25519(&ED_SEED, &bad),
            Err(CheckpointFailure::Malformed)
        );
    }
}
