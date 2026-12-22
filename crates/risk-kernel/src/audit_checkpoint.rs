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
//! Signing primitive: this crate is deliberately zero-dependency, so it
//! reuses the in-crate HMAC-SHA256 from [`crate::attestation`] (pinned by
//! RFC 4231 vectors) instead of adding an Ed25519 crate. Ed25519 lives in
//! `services/p2p-node`; if this kernel ever takes dependencies, prefer an
//! audited asymmetric crate so verifiers need not hold the signing secret.
//! Until then the secret must stay operator-held and off the journal host
//! for the anchor to mean anything — a checkpoint verified with a secret
//! stored beside the journal proves integrity against accidents, not
//! against a privileged rewriter. Paper-only: a valid checkpoint never
//! authorizes live trading.
//!
//! Canonical signed form (byte-identical to Python
//! `osiris_api.audit_checkpoint_signing.checkpoint_message`):
//! `osiris.audit-checkpoint.v1|anchor_id|sequence|event_count|head_hash|prev_checkpoint_hash|anchored_us`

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
}
