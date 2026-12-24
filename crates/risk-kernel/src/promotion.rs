//! Rust verification of model promotion / deployment approvals.
//!
//! Python proposes promotions (Ed25519 custody bundle in
//! `control_plane.models` / `custody`); this module is the independent
//! Rust vote at the trust boundary. It re-verifies, fail-closed:
//! separation of duties (independent reviewer != author), expiry and
//! maximum lifetime, hash binding to the exact artifact being promoted,
//! and an HMAC signature over the canonical approval record. Only the
//! labelled non-live stages `shadow`, `canary` and `rollback` exist here;
//! there is no live stage and a valid verdict never authorizes live
//! deployment or live trading (`live_trading_authorized` stays false).
//! Shadow/canary/rollback are labels for paper evaluation stages only.
//!
//! Canonical signed form (byte-identical to Python
//! `osiris_api.p1_rust_bridge.promotion_message`):
//! `osiris.promotion-approval.v1|model_id|artifact_sha256|author|reviewer|stage|issued_us|expires_us`

use crate::attestation::{hmac_sha256, CLOCK_SKEW_US, MIN_SECRET_LEN};

/// Maximum approval lifetime: 7 days, matching deployment release TTL.
pub const MAX_PROMOTION_LIFETIME_US: i64 = 7 * 24 * 3600 * 1_000_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PromotionStage {
    Shadow,
    Canary,
    Rollback,
}

impl PromotionStage {
    pub fn as_str(self) -> &'static str {
        match self {
            PromotionStage::Shadow => "shadow",
            PromotionStage::Canary => "canary",
            PromotionStage::Rollback => "rollback",
        }
    }

    /// Only labelled non-live stages parse; `live`/`production`/anything
    /// else is rejected, never mapped to a deployable stage.
    pub fn from_str(value: &str) -> Option<PromotionStage> {
        match value {
            "shadow" => Some(PromotionStage::Shadow),
            "canary" => Some(PromotionStage::Canary),
            "rollback" => Some(PromotionStage::Rollback),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct PromotionApproval<'a> {
    pub model_id: &'a str,
    pub artifact_sha256: &'a str,
    pub author: &'a str,
    pub reviewer: &'a str,
    pub stage: PromotionStage,
    pub issued_us: i64,
    pub expires_us: i64,
    pub signature: &'a str,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PromotionFailure {
    Malformed,
    TrustNotConfigured,
    SelfApproval,
    ArtifactHashMismatch,
    LifetimeInvalid,
    IssuedInFuture,
    Expired,
    SignatureInvalid,
}

impl PromotionFailure {
    pub fn code(self) -> &'static str {
        match self {
            PromotionFailure::Malformed => "promotion_approval_malformed",
            PromotionFailure::TrustNotConfigured => "trust_not_configured",
            PromotionFailure::SelfApproval => "promotion_self_approval_refused",
            PromotionFailure::ArtifactHashMismatch => "promotion_artifact_hash_mismatch",
            PromotionFailure::LifetimeInvalid => "promotion_lifetime_invalid",
            PromotionFailure::IssuedInFuture => "promotion_issued_in_future",
            PromotionFailure::Expired => "promotion_approval_expired",
            PromotionFailure::SignatureInvalid => "promotion_signature_invalid",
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
        && value == value.trim()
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

pub fn promotion_message(ap: &PromotionApproval) -> String {
    format!(
        "osiris.promotion-approval.v1|{}|{}|{}|{}|{}|{}|{}",
        ap.model_id,
        ap.artifact_sha256,
        ap.author,
        ap.reviewer,
        ap.stage.as_str(),
        ap.issued_us,
        ap.expires_us
    )
}

pub fn sign_promotion(
    secret: &[u8],
    ap: &PromotionApproval,
) -> Result<String, PromotionFailure> {
    if secret.len() < MIN_SECRET_LEN {
        return Err(PromotionFailure::TrustNotConfigured);
    }
    validate_shape(ap)?;
    Ok(to_hex(&hmac_sha256(
        secret,
        promotion_message(ap).as_bytes(),
    )))
}

fn validate_shape(ap: &PromotionApproval) -> Result<(), PromotionFailure> {
    if !clean_field(ap.model_id, 128)
        || !clean_field(ap.author, 128)
        || !clean_field(ap.reviewer, 128)
        || !is_hex64(ap.artifact_sha256)
    {
        return Err(PromotionFailure::Malformed);
    }
    Ok(())
}

/// Verify an approval against the artifact hash the caller is about to
/// promote. Signature is checked before any field is trusted for the
/// binding/expiry decisions that follow it in program order only where
/// the value compared comes from the caller, not the record.
pub fn verify_promotion(
    secret: &[u8],
    ap: &PromotionApproval,
    expected_artifact_sha256: &str,
    now_us: i64,
) -> Result<PromotionStage, PromotionFailure> {
    if secret.len() < MIN_SECRET_LEN {
        return Err(PromotionFailure::TrustNotConfigured);
    }
    validate_shape(ap)?;
    if !is_hex64(ap.signature) || !is_hex64(expected_artifact_sha256) {
        return Err(PromotionFailure::Malformed);
    }
    let expected_sig = sign_promotion(secret, ap)?;
    if !constant_time_eq(expected_sig.as_bytes(), ap.signature.as_bytes()) {
        return Err(PromotionFailure::SignatureInvalid);
    }
    // Signature valid: record fields may now be believed.
    if ap.author.eq_ignore_ascii_case(ap.reviewer) {
        return Err(PromotionFailure::SelfApproval);
    }
    if !constant_time_eq(
        ap.artifact_sha256.as_bytes(),
        expected_artifact_sha256.as_bytes(),
    ) {
        return Err(PromotionFailure::ArtifactHashMismatch);
    }
    // Checked subtraction: expires=i64::MAX with a negative issued_us
    // overflowed (panic in debug, wrap in release) and could slip past
    // the lifetime bound. Untrusted timestamps must never panic here.
    let lifetime_ok = ap
        .expires_us
        .checked_sub(ap.issued_us)
        .is_some_and(|lifetime| lifetime > 0 && lifetime <= MAX_PROMOTION_LIFETIME_US);
    if !lifetime_ok {
        return Err(PromotionFailure::LifetimeInvalid);
    }
    if ap.issued_us > now_us.saturating_add(CLOCK_SKEW_US) {
        return Err(PromotionFailure::IssuedInFuture);
    }
    if now_us >= ap.expires_us {
        return Err(PromotionFailure::Expired);
    }
    Ok(ap.stage)
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &[u8] = b"p1-test-secret-0123456789abcdef";
    const ISSUED: i64 = 1_800_000_000_000_000;
    const EXPIRES: i64 = 1_800_086_400_000_000; // +1 day
    const NOW: i64 = 1_800_000_100_000_000;

    fn approval<'a>(artifact: &'a str, author: &'a str, reviewer: &'a str) -> PromotionApproval<'a> {
        PromotionApproval {
            model_id: "ridge-promo",
            artifact_sha256: artifact,
            author,
            reviewer,
            stage: PromotionStage::Shadow,
            issued_us: ISSUED,
            expires_us: EXPIRES,
            signature: "",
        }
    }

    #[test]
    fn golden_vector_matches_python() {
        let artifact = "cd".repeat(32);
        let ap = approval(&artifact, "model-author", "independent-reviewer");
        assert_eq!(
            sign_promotion(SECRET, &ap).unwrap(),
            "df94828ccf9fa4719d167f6c60c05f86468b7986d656e9e8f08b6bd610ca7f4a"
        );
    }

    #[test]
    fn valid_shadow_canary_rollback_only() {
        let artifact = "cd".repeat(32);
        for stage in [
            PromotionStage::Shadow,
            PromotionStage::Canary,
            PromotionStage::Rollback,
        ] {
            let mut ap = approval(&artifact, "model-author", "independent-reviewer");
            ap.stage = stage;
            let sig = sign_promotion(SECRET, &ap).unwrap();
            ap.signature = &sig;
            assert_eq!(verify_promotion(SECRET, &ap, &artifact, NOW), Ok(stage));
        }
        assert_eq!(PromotionStage::from_str("live"), None);
        assert_eq!(PromotionStage::from_str("production"), None);
    }

    #[test]
    fn self_approval_expired_and_hash_mismatch_refused() {
        let artifact = "cd".repeat(32);
        // Self-approval, even case-shifted, with a valid signature.
        let mut ap = approval(&artifact, "Model-Author", "model-author");
        let sig = sign_promotion(SECRET, &ap).unwrap();
        ap.signature = &sig;
        assert_eq!(
            verify_promotion(SECRET, &ap, &artifact, NOW),
            Err(PromotionFailure::SelfApproval)
        );
        // Expired.
        let mut ap = approval(&artifact, "model-author", "independent-reviewer");
        let sig = sign_promotion(SECRET, &ap).unwrap();
        ap.signature = &sig;
        assert_eq!(
            verify_promotion(SECRET, &ap, &artifact, EXPIRES),
            Err(PromotionFailure::Expired)
        );
        // Hash binding: approval for a different artifact.
        let other = "ef".repeat(32);
        assert_eq!(
            verify_promotion(SECRET, &ap, &other, NOW),
            Err(PromotionFailure::ArtifactHashMismatch)
        );
        // Tampered reviewer after signing.
        let mut tampered = ap;
        tampered.reviewer = "mallory";
        assert_eq!(
            verify_promotion(SECRET, &tampered, &artifact, NOW),
            Err(PromotionFailure::SignatureInvalid)
        );
        // Over-long lifetime.
        let mut ap = approval(&artifact, "model-author", "independent-reviewer");
        ap.expires_us = ISSUED + MAX_PROMOTION_LIFETIME_US + 1;
        let sig = sign_promotion(SECRET, &ap).unwrap();
        ap.signature = &sig;
        assert_eq!(
            verify_promotion(SECRET, &ap, &artifact, NOW),
            Err(PromotionFailure::LifetimeInvalid)
        );
        // Extreme timestamps must reject, never overflow/panic.
        let mut ap = approval(&artifact, "model-author", "independent-reviewer");
        ap.issued_us = i64::MIN;
        ap.expires_us = i64::MAX;
        let sig = sign_promotion(SECRET, &ap).unwrap();
        ap.signature = &sig;
        assert_eq!(
            verify_promotion(SECRET, &ap, &artifact, NOW),
            Err(PromotionFailure::LifetimeInvalid)
        );
    }
}
