//! Rust-side validation of a receipt -> paper-order claim (paper-only).
//!
//! `claim_receipt_paper_order` in quant-api was a Python-only decision:
//! Python validated the claim material and Python decided whether the
//! claim could proceed, with Rust only verifying the upstream delivery
//! receipt. This module moves the claim *decision check* to Rust:
//! quant-api proposes the full claim material, Rust re-validates every
//! field (identifiers, peer separation, canonical amounts, approved
//! status, BUY/SELL side, receipt freshness, paper-only flags), checks
//! the material is bound by its claim digest, and decides new vs
//! identical-replay vs conflict against any existing claim it is shown.
//!
//! Honest limits, unchanged by this module:
//! - The claim digest is unkeyed SHA-256 (same class as the existing
//!   receipt-intent trace digests). It catches tampered/mismatched
//!   material -- a field changed after the digest was computed -- not a
//!   fully compromised Python process that recomputes it. Keyed/asymmetric
//!   approval tokens are the Phase 1/2 work in
//!   `docs/RUST_MIGRATION_MAP.md`.
//! - Atomic one-receipt-one-order enforcement stays with the SQLite
//!   `BEGIN IMMEDIATE` claim insert in quant-api, which is the replay
//!   arbiter under concurrency. Rust decides eligibility; it does not
//!   replace that transaction, and a Rust "new" verdict is not an order
//!   approval and never authorizes live trading.

use serde::Deserialize;
use sha2::{Digest, Sha256};

pub const CLAIM_SCHEMA: &str = "osiris.receipt-claim.v1";
const MAX_IDENTIFIER_LEN: usize = 256;
const MAX_OBSERVATION_KEY_LEN: usize = 512;
const MAX_AGE_LIMIT_SECONDS: i64 = 86_400;
/// Canonical amounts are decimal strings; an unbounded digit string is
/// not a plausible paper quantity/price/fee and only forces downstream
/// big-decimal work. 64 chars is far beyond f64/Decimal paper precision.
const MAX_AMOUNT_LEN: usize = 64;

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExistingClaim {
    pub paper_order_trace_id: String,
    pub fingerprint: String,
}

/// Full claim material proposed by Python. Field set is exact: an
/// unexpected field (e.g. a client-supplied `verified` flag) is rejected
/// at decode time by `deny_unknown_fields`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReceiptClaim {
    pub schema: String,
    pub event_id: String,
    pub paper_order_trace_id: String,
    pub message_id: String,
    pub sender_peer_id: String,
    pub recipient_peer_id: String,
    pub envelope_sha256: String,
    pub strategy_id: String,
    pub observation_key: String,
    pub side: String,
    pub quantity: String,
    pub price: String,
    pub fee: String,
    pub intent_status: String,
    pub fingerprint: String,
    pub accepted_at: i64,
    pub now: i64,
    pub max_age_seconds: i64,
    pub live_execution: bool,
    pub broker_order_submitted: bool,
    pub claim_digest: String,
    pub existing_claim: Option<ExistingClaim>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClaimDecision {
    /// No existing claim shown: eligible for the atomic SQLite claim.
    New,
    /// Existing claim is byte-identical: crash-recovery/replay no-op.
    IdenticalReplay,
    /// Existing claim differs: one receipt, one submitted-order attempt.
    Conflict,
}

impl ClaimDecision {
    pub fn as_str(self) -> &'static str {
        match self {
            ClaimDecision::New => "new",
            ClaimDecision::IdenticalReplay => "identical_replay",
            ClaimDecision::Conflict => "conflict",
        }
    }
}

/// Replay/conflict decision, mirroring the SQLite claim semantics:
/// identical trace+fingerprint replays, anything else conflicts.
pub fn decide_claim(
    existing: Option<&ExistingClaim>,
    paper_order_trace_id: &str,
    fingerprint: &str,
) -> ClaimDecision {
    match existing {
        None => ClaimDecision::New,
        Some(claim)
            if claim.paper_order_trace_id == paper_order_trace_id
                && claim.fingerprint == fingerprint =>
        {
            ClaimDecision::IdenticalReplay
        }
        Some(_) => ClaimDecision::Conflict,
    }
}

fn identifier(value: &str, limit: usize) -> bool {
    !value.is_empty()
        && value.len() <= limit
        && value.bytes().all(|byte| (33..=126).contains(&byte))
}

fn hex64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// Canonical amount, same rules as quant-api `_amount`: no sign, no
/// leading zeros, no trailing fractional zero, at most one dot.
fn canonical_amount(value: &str, positive: bool) -> bool {
    if value.is_empty() || value.len() > MAX_AMOUNT_LEN || value.starts_with('+') {
        return false;
    }
    if !value.bytes().all(|byte| byte.is_ascii_digit() || byte == b'.') {
        return false;
    }
    if value.matches('.').count() > 1 {
        return false;
    }
    let (whole, fraction) = match value.split_once('.') {
        Some((whole, fraction)) => (whole, Some(fraction)),
        None => (value, None),
    };
    if whole.is_empty() || (whole != "0" && whole.starts_with('0')) {
        return false;
    }
    if let Some(fraction) = fraction {
        if fraction.is_empty() || fraction.ends_with('0') {
            return false;
        }
    }
    !(positive && value == "0")
}

/// SHA-256 over the fixed-order `key=value` material lines. Python's
/// `receipt_claim_digest` implements the identical encoding; any field
/// changed after the digest was computed fails this check.
pub fn claim_digest(claim: &ReceiptClaim) -> String {
    let lines = [
        CLAIM_SCHEMA.to_string(),
        format!("event_id={}", claim.event_id),
        format!("paper_order_trace_id={}", claim.paper_order_trace_id),
        format!("message_id={}", claim.message_id),
        format!("sender_peer_id={}", claim.sender_peer_id),
        format!("recipient_peer_id={}", claim.recipient_peer_id),
        format!("envelope_sha256={}", claim.envelope_sha256),
        format!("strategy_id={}", claim.strategy_id),
        format!("observation_key={}", claim.observation_key),
        format!("side={}", claim.side),
        format!("quantity={}", claim.quantity),
        format!("price={}", claim.price),
        format!("fee={}", claim.fee),
        format!("intent_status={}", claim.intent_status),
        format!("fingerprint={}", claim.fingerprint),
        format!("accepted_at={}", claim.accepted_at),
        format!("now={}", claim.now),
        format!("max_age_seconds={}", claim.max_age_seconds),
        format!("live_execution={}", claim.live_execution),
        format!("broker_order_submitted={}", claim.broker_order_submitted),
    ];
    let mut hasher = Sha256::new();
    hasher.update(lines.join("\n").as_bytes());
    hasher
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// Validate proposed claim material and decide new/replay/conflict.
/// Every rejection is a static reason string; nothing is echoed back.
pub fn validate_claim(claim: &ReceiptClaim) -> Result<ClaimDecision, &'static str> {
    if claim.schema != CLAIM_SCHEMA {
        return Err("receipt_claim_schema_invalid");
    }
    if claim.live_execution || claim.broker_order_submitted {
        return Err("receipt_claim_live_refused");
    }
    for value in [
        &claim.event_id,
        &claim.paper_order_trace_id,
        &claim.message_id,
        &claim.sender_peer_id,
        &claim.recipient_peer_id,
        &claim.strategy_id,
    ] {
        if !identifier(value, MAX_IDENTIFIER_LEN) {
            return Err("receipt_claim_identifier_invalid");
        }
    }
    if !identifier(&claim.observation_key, MAX_OBSERVATION_KEY_LEN) {
        return Err("receipt_claim_identifier_invalid");
    }
    if claim.sender_peer_id == claim.recipient_peer_id {
        return Err("receipt_claim_peer_conflict");
    }
    if !hex64(&claim.envelope_sha256) || !hex64(&claim.fingerprint) {
        return Err("receipt_claim_digest_invalid");
    }
    // Only an approved BUY/SELL intent may claim a submitted paper order.
    // A risk block, a hold, or a HOLD side submits nothing and must never
    // consume the receipt.
    if claim.intent_status != "PAPER_INTENT_APPROVED" {
        return Err("receipt_claim_status_invalid");
    }
    if claim.side != "BUY" && claim.side != "SELL" {
        return Err("receipt_claim_side_invalid");
    }
    if !canonical_amount(&claim.quantity, true)
        || !canonical_amount(&claim.price, true)
        || !canonical_amount(&claim.fee, false)
    {
        return Err("receipt_claim_amount_invalid");
    }
    if claim.accepted_at < 0
        || claim.now < 0
        || !(1..=MAX_AGE_LIMIT_SECONDS).contains(&claim.max_age_seconds)
        || claim.accepted_at > claim.now
        || claim.now - claim.accepted_at > claim.max_age_seconds
    {
        return Err("receipt_claim_not_current");
    }
    if !hex64(&claim.claim_digest) || claim_digest(claim) != claim.claim_digest {
        return Err("receipt_claim_tampered");
    }
    let decision = decide_claim(
        claim.existing_claim.as_ref(),
        &claim.paper_order_trace_id,
        &claim.fingerprint,
    );
    if decision == ClaimDecision::Conflict {
        return Err("receipt_order_already_claimed");
    }
    Ok(decision)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn valid_claim() -> ReceiptClaim {
        let mut claim = ReceiptClaim {
            schema: CLAIM_SCHEMA.to_string(),
            event_id: "event-1".to_string(),
            paper_order_trace_id: "receipt-paper-abc".to_string(),
            message_id: "msg-1".to_string(),
            sender_peer_id: "peer-sender".to_string(),
            recipient_peer_id: "peer-recipient".to_string(),
            envelope_sha256: "a".repeat(64),
            strategy_id: "strategy-1".to_string(),
            observation_key: "provider:BTC:0123".to_string(),
            side: "BUY".to_string(),
            quantity: "1.5".to_string(),
            price: "100.25".to_string(),
            fee: "0".to_string(),
            intent_status: "PAPER_INTENT_APPROVED".to_string(),
            fingerprint: "b".repeat(64),
            accepted_at: 1_000,
            now: 1_100,
            max_age_seconds: 300,
            live_execution: false,
            broker_order_submitted: false,
            claim_digest: String::new(),
            existing_claim: None,
        };
        claim.claim_digest = claim_digest(&claim);
        claim
    }

    #[test]
    fn valid_claim_is_new() {
        assert_eq!(validate_claim(&valid_claim()), Ok(ClaimDecision::New));
    }

    #[test]
    fn identical_existing_claim_replays() {
        let mut claim = valid_claim();
        claim.existing_claim = Some(ExistingClaim {
            paper_order_trace_id: claim.paper_order_trace_id.clone(),
            fingerprint: claim.fingerprint.clone(),
        });
        assert_eq!(
            validate_claim(&claim),
            Ok(ClaimDecision::IdenticalReplay)
        );
    }

    #[test]
    fn different_existing_claim_conflicts() {
        // Replay under a different strategy/trace, or same trace with
        // different economics (fingerprint), must fail closed.
        for existing in [
            ExistingClaim {
                paper_order_trace_id: "receipt-paper-other".to_string(),
                fingerprint: "b".repeat(64),
            },
            ExistingClaim {
                paper_order_trace_id: "receipt-paper-abc".to_string(),
                fingerprint: "c".repeat(64),
            },
        ] {
            let mut claim = valid_claim();
            claim.existing_claim = Some(existing);
            assert_eq!(
                validate_claim(&claim),
                Err("receipt_order_already_claimed")
            );
        }
    }

    #[test]
    fn tampered_material_fails_digest() {
        // Any field changed after the digest was computed is rejected,
        // including economics, peers, fingerprint and the clock window.
        let mutations: Vec<fn(&mut ReceiptClaim)> = vec![
            |c| c.quantity = "2".to_string(),
            |c| c.price = "1".to_string(),
            |c| c.side = "SELL".to_string(),
            |c| c.recipient_peer_id = "peer-other".to_string(),
            |c| c.fingerprint = "c".repeat(64),
            |c| c.envelope_sha256 = "d".repeat(64),
            |c| c.now = 1_050,
            |c| c.max_age_seconds = 86_400,
        ];
        for mutate in mutations {
            let mut claim = valid_claim();
            mutate(&mut claim);
            assert_eq!(validate_claim(&claim), Err("receipt_claim_tampered"));
        }
    }

    #[test]
    fn blocked_hold_and_live_claims_refused() {
        for status in ["BLOCKED_BY_RISK", "PAPER_HOLD"] {
            let mut claim = valid_claim();
            claim.intent_status = status.to_string();
            claim.claim_digest = claim_digest(&claim);
            assert_eq!(
                validate_claim(&claim),
                Err("receipt_claim_status_invalid")
            );
        }
        let mut claim = valid_claim();
        claim.side = "HOLD".to_string();
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_side_invalid"));

        let mut claim = valid_claim();
        claim.live_execution = true;
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_live_refused"));
    }

    #[test]
    fn stale_future_and_self_receipt_refused() {
        let mut claim = valid_claim();
        claim.now = claim.accepted_at + claim.max_age_seconds + 1;
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_not_current"));

        let mut claim = valid_claim();
        claim.accepted_at = claim.now + 1;
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_not_current"));

        let mut claim = valid_claim();
        claim.recipient_peer_id = claim.sender_peer_id.clone();
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_peer_conflict"));
    }

    #[test]
    fn noncanonical_amounts_refused() {
        for quantity in ["0", "01", "1.50", "+1", "1.", ".5", "1e3", ""] {
            let mut claim = valid_claim();
            claim.quantity = quantity.to_string();
            claim.claim_digest = claim_digest(&claim);
            assert_eq!(
                validate_claim(&claim),
                Err("receipt_claim_amount_invalid"),
                "quantity {quantity:?}"
            );
        }
    }

    #[test]
    fn oversized_amount_refused_even_when_canonical() {
        // A 65-digit canonical quantity is not a plausible paper amount;
        // accepting it only forces downstream big-decimal work.
        let mut claim = valid_claim();
        claim.quantity = "1".repeat(MAX_AMOUNT_LEN + 1);
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_amount_invalid"));
        let mut claim = valid_claim();
        claim.price = format!("0.{}1", "0".repeat(MAX_AMOUNT_LEN));
        claim.claim_digest = claim_digest(&claim);
        assert_eq!(validate_claim(&claim), Err("receipt_claim_amount_invalid"));
    }

    #[test]
    fn unknown_fields_rejected_at_decode() {
        let mut value = serde_json::to_value(valid_claim_json()).unwrap();
        value["verified"] = serde_json::json!(true);
        assert!(serde_json::from_value::<ReceiptClaim>(value).is_err());
    }

    fn valid_claim_json() -> serde_json::Value {
        let claim = valid_claim();
        serde_json::json!({
            "schema": claim.schema,
            "event_id": claim.event_id,
            "paper_order_trace_id": claim.paper_order_trace_id,
            "message_id": claim.message_id,
            "sender_peer_id": claim.sender_peer_id,
            "recipient_peer_id": claim.recipient_peer_id,
            "envelope_sha256": claim.envelope_sha256,
            "strategy_id": claim.strategy_id,
            "observation_key": claim.observation_key,
            "side": claim.side,
            "quantity": claim.quantity,
            "price": claim.price,
            "fee": claim.fee,
            "intent_status": claim.intent_status,
            "fingerprint": claim.fingerprint,
            "accepted_at": claim.accepted_at,
            "now": claim.now,
            "max_age_seconds": claim.max_age_seconds,
            "live_execution": claim.live_execution,
            "broker_order_submitted": claim.broker_order_submitted,
            "claim_digest": claim.claim_digest,
            "existing_claim": null,
        })
    }
}
