//! Signer/verifier for the `osiris.paper-signal.v2` HMAC contract.
//!
//! This is the p2p-node side of the contract whose verifier lives in
//! quant-api (`osiris_api.paper_integration`) and whose canonical form is
//! also implemented in the web app (`apps/web/src/paperSignal.ts`). All
//! three must reproduce `tests/contracts/paper_signal_v2.json` byte-for-
//! byte; see `docs/PAPER_SIGNAL_CONTRACT.md`.
//!
//! Paper-only: a valid signature attests an observation for the paper
//! risk gate. It never authorizes live trading
//! (`live_trading_authorized=false` on the quant-api side).
//!
//! The pre-v2 unversioned format (no `schema` field, canonical message
//! without the schema prefix) is rejected fail-closed; there is no
//! legacy fallback.
//!
//! `verify` alone is only the signature check. Callers accepting
//! observations must also enforce freshness and single-use, exactly as
//! the quant-api endpoint does: use `verify_at` for the freshness
//! window and `ReplayGuard::verify_and_claim` for both. Neither this
//! library nor the quant-api endpoint consults the ingestion or
//! paper-execution kill switch, and the trusted-peer allowlist lives
//! only in quant-api; those remain caller/operator responsibilities.

use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

pub const PAPER_SIGNAL_SCHEMA: &str = "osiris.paper-signal.v2";
pub const MIN_SECRET_CHARS: usize = 16;
/// Magnitude cap keeping the fixed 8-decimal canonical form identical in
/// Python, Rust and JavaScript (JS `toFixed` goes exponential at 1e21).
pub const MAX_MAGNITUDE: f64 = 1e15;
/// 2100-01-01T00:00:00Z.
pub const MAX_OBSERVED_AT: u64 = 4_102_444_800;
/// Freshness window, boundaries inclusive; mirrored by the quant-api
/// endpoint (`is_fresh`) and pinned by the conformance vectors.
pub const MAX_OBSERVATION_AGE_SECONDS: u64 = 30;
pub const MAX_OBSERVATION_FUTURE_SECONDS: u64 = 5;
/// Replay-cache entry lifetime: freshness window plus future skew.
pub const REPLAY_EXPIRY_SECONDS: u64 =
    MAX_OBSERVATION_AGE_SECONDS + MAX_OBSERVATION_FUTURE_SECONDS;
/// Live-signature capacity of the replay cache; full means fail closed.
pub const MAX_SEEN_SIGNATURES: usize = 10_000;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PaperSignal {
    pub schema: String,
    pub peer_id: String,
    pub instrument: String,
    pub observed_at: u64,
    pub price: f64,
    pub signal: f64,
    pub quantity: f64,
    #[serde(default)]
    pub current_position_notional: f64,
    #[serde(default)]
    pub daily_pnl: f64,
    pub signature: String,
}

fn valid_id(value: &str, max_len: usize) -> bool {
    // '|' is the canonical-message separator; it (and whitespace/control
    // characters) can never appear inside a signed string field.
    !value.is_empty()
        && value.len() <= max_len
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'))
}

fn canonical_number(value: f64) -> String {
    // Fixed 8-decimal formatting rounds half-to-even on the exact
    // binary value in both Rust and Python (e.g. 1/512 = 0.001953125
    // canonicalizes to 0.00195312); the rounding_tie_half_even vector
    // pins this. JavaScript toFixed rounds ties up instead.
    // Normalize -0.0: Rust/Python would format "-0.00000000" while
    // JavaScript emits "0.00000000", which would split the contract.
    // A tiny negative that rounds to zero keeps its sign
    // ("-0.00000000") on every side; only exact -0.0 is normalized.
    let value = if value == 0.0 { 0.0 } else { value };
    format!("{value:.8}")
}

impl PaperSignal {
    /// Fail-closed field validation mirroring the quant-api model.
    pub fn validate(&self) -> Result<(), &'static str> {
        self.validate_fields()?;
        if self.signature.len() != 64
            || !self
                .signature
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Err("invalid_signature_format");
        }
        Ok(())
    }

    fn validate_fields(&self) -> Result<(), &'static str> {
        if self.schema != PAPER_SIGNAL_SCHEMA {
            return Err("unsupported_schema");
        }
        if !valid_id(&self.peer_id, 128) {
            return Err("invalid_peer_id");
        }
        if !valid_id(&self.instrument, 64) {
            return Err("invalid_instrument");
        }
        if self.observed_at > MAX_OBSERVED_AT {
            return Err("invalid_observed_at");
        }
        let finite = [
            self.price,
            self.signal,
            self.quantity,
            self.current_position_notional,
            self.daily_pnl,
        ]
        .iter()
        .all(|v| v.is_finite());
        if !finite
            || self.price <= 0.0
            || self.price > MAX_MAGNITUDE
            || !(-1.0..=1.0).contains(&self.signal)
            || self.quantity <= 0.0
            || self.quantity > MAX_MAGNITUDE
            || self.current_position_notional < 0.0
            || self.current_position_notional > MAX_MAGNITUDE
            || self.daily_pnl.abs() > MAX_MAGNITUDE
        {
            return Err("invalid_numeric_field");
        }
        Ok(())
    }

    /// Canonical v2 message. Every risk-relevant field is signed,
    /// including quantity, current_position_notional and daily_pnl.
    pub fn canonical_message(&self) -> Result<String, &'static str> {
        // The signature is not part of the canonical message; a signer
        // must be able to canonicalize (and sign) before a signature
        // exists. Full validation including signature format is
        // `validate`, and `verify` checks the format explicitly.
        self.validate_fields()?;
        Ok(format!(
            "{}|{}|{}|{}|{}|{}|{}|{}|{}",
            PAPER_SIGNAL_SCHEMA,
            self.peer_id,
            self.instrument,
            self.observed_at,
            canonical_number(self.price),
            canonical_number(self.signal),
            canonical_number(self.quantity),
            canonical_number(self.current_position_notional),
            canonical_number(self.daily_pnl),
        ))
    }

    /// Signer side; refuses weak secrets fail-closed. The secret length
    /// is counted in characters on every side of the contract.
    pub fn sign(&self, secret: &str) -> Result<String, &'static str> {
        if secret.chars().count() < MIN_SECRET_CHARS {
            return Err("weak_secret");
        }
        let message = self.canonical_message()?;
        Ok(hex_lower(&hmac_sha256(secret.as_bytes(), message.as_bytes())))
    }

    /// Verifier side; constant-time signature comparison. Signature
    /// only: no freshness, replay, allowlist or kill-switch check.
    pub fn verify(&self, secret: &str) -> bool {
        if self.validate().is_err() {
            return false;
        }
        match self.sign(secret) {
            Ok(expected) => constant_time_eq(expected.as_bytes(), self.signature.as_bytes()),
            Err(_) => false,
        }
    }

    /// Freshness window, boundaries inclusive: at most 30s old, at
    /// most 5s in the future. Mirrors quant-api `is_fresh`.
    pub fn is_fresh(&self, now: u64) -> bool {
        let skew = i128::from(now) - i128::from(self.observed_at);
        skew <= i128::from(MAX_OBSERVATION_AGE_SECONDS)
            && skew >= -i128::from(MAX_OBSERVATION_FUTURE_SECONDS)
    }

    /// Signature plus freshness, the minimum a verifier accepting
    /// observations must check (single-use needs `ReplayGuard`).
    pub fn verify_at(&self, secret: &str, now: u64) -> bool {
        self.verify(secret) && self.is_fresh(now)
    }
}

/// Single-use guard mirroring the quant-api replay cache exactly:
/// expired entries are purged, a live duplicate is rejected, and a
/// cache full of live signatures fails closed. Per-process state; a
/// multi-worker deployment needs shared storage or one worker, same
/// caveat as quant-api.
#[derive(Debug)]
pub struct ReplayGuard {
    seen: HashMap<String, u64>,
    capacity: usize,
}

impl Default for ReplayGuard {
    fn default() -> Self {
        Self::new()
    }
}

impl ReplayGuard {
    pub fn new() -> Self {
        Self::with_capacity(MAX_SEEN_SIGNATURES)
    }

    pub fn with_capacity(capacity: usize) -> Self {
        ReplayGuard {
            seen: HashMap::new(),
            // A caller capacity above the named bound would defeat
            // it; clamp instead of trusting the unbounded value.
            capacity: capacity.min(MAX_SEEN_SIGNATURES),
        }
    }

    /// Claim a signature until `expires_at` (epoch seconds). Returns
    /// false for a live duplicate or a full cache, both fail-closed.
    /// An already-expired claim also fails: succeeding would store
    /// an entry the next claim purges, re-admitting the same
    /// signature instead of consuming it exactly once. Empty or
    /// oversized signatures are never stored, so per-entry memory
    /// stays bounded whatever the caller passes.
    pub fn claim(&mut self, signature: &str, expires_at: u64, now: u64) -> bool {
        if signature.is_empty() || signature.len() > 128 || expires_at <= now {
            return false;
        }
        self.seen.retain(|_, expiry| *expiry > now);
        if self.seen.contains_key(signature) {
            return false;
        }
        if self.seen.len() >= self.capacity {
            return false;
        }
        self.seen.insert(signature.to_owned(), expires_at);
        true
    }

    /// Full acceptance check in the quant-api endpoint's order and
    /// with its reason strings: signature, then freshness, then the
    /// single-use claim. A stale or badly signed observation does not
    /// consume its signature; a claimed one stays consumed even if a
    /// later risk check rejects it.
    pub fn verify_and_claim(
        &mut self,
        signal: &PaperSignal,
        secret: &str,
        now: u64,
    ) -> Result<(), &'static str> {
        if !signal.verify(secret) {
            return Err("invalid_observation_signature");
        }
        if !signal.is_fresh(now) {
            return Err("stale_or_future_observation");
        }
        // observed_at is validated <= MAX_OBSERVED_AT by verify(), so
        // this cannot overflow.
        let expires_at = signal.observed_at + REPLAY_EXPIRY_SECONDS;
        if !self.claim(&signal.signature, expires_at, now) {
            return Err("observation_replayed");
        }
        Ok(())
    }
}

/// Canonical `osiris.observation.v3` artifact form the quant-api
/// integration gate recomputes: source, instrument and both timestamps
/// (epoch microseconds, UTC) are bound into the digest. The pre-v3 form
/// bound no instrument and is rejected fail-closed by the gate; there is
/// no legacy fallback. Golden vectors:
/// `tests/contracts/observation_artifact_v3.json`.
pub fn observation_artifact_message(
    source: &str,
    instrument: &str,
    event_time_us: i64,
    available_at_us: i64,
    price: f64,
) -> Result<String, &'static str> {
    if !valid_id(source, 128) {
        return Err("invalid_source");
    }
    if !valid_id(instrument, 64) {
        return Err("invalid_instrument");
    }
    if !price.is_finite() || price <= 0.0 || price > MAX_MAGNITUDE {
        return Err("invalid_price");
    }
    Ok(format!(
        "osiris.observation.v3|{source}|{instrument}|{event_time_us}|{available_at_us}|{}",
        canonical_number(price)
    ))
}

pub fn observation_artifact_hash(
    source: &str,
    instrument: &str,
    event_time_us: i64,
    available_at_us: i64,
    price: f64,
) -> Result<String, &'static str> {
    let message =
        observation_artifact_message(source, instrument, event_time_us, available_at_us, price)?;
    Ok(hex_lower(&Sha256::digest(message.as_bytes())))
}

/// Canonical `osiris.paper-intent.v3` artifact form (instrument-bound).
pub fn intent_artifact_message(
    model_id: &str,
    instrument: &str,
    quantity: f64,
    max_notional: f64,
) -> Result<String, &'static str> {
    if !valid_id(model_id, 256) {
        return Err("invalid_model_id");
    }
    if !valid_id(instrument, 64) {
        return Err("invalid_instrument");
    }
    if !quantity.is_finite()
        || quantity <= 0.0
        || quantity > MAX_MAGNITUDE
        || !max_notional.is_finite()
        || max_notional <= 0.0
        || max_notional > MAX_MAGNITUDE
    {
        return Err("invalid_numeric_field");
    }
    Ok(format!(
        "osiris.paper-intent.v3|{model_id}|{instrument}|{}|{}",
        canonical_number(quantity),
        canonical_number(max_notional)
    ))
}

pub fn intent_artifact_hash(
    model_id: &str,
    instrument: &str,
    quantity: f64,
    max_notional: f64,
) -> Result<String, &'static str> {
    let message = intent_artifact_message(model_id, instrument, quantity, max_notional)?;
    Ok(hex_lower(&Sha256::digest(message.as_bytes())))
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// HMAC-SHA256 (RFC 2104) over the existing `sha2` dependency; adding an
/// `hmac` crate for one contract was not worth a new supply-chain entry.
fn hmac_sha256(key: &[u8], message: &[u8]) -> [u8; 32] {
    const BLOCK: usize = 64;
    let mut key_block = [0u8; BLOCK];
    if key.len() > BLOCK {
        key_block[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    // key_block and both pads are secret-derived; zeroize them on drop
    // instead of leaving plain copies in freed heap/stack slots.
    let key_block = zeroize::Zeroizing::new(key_block);
    let mut inner = Sha256::new();
    inner.update(zeroize::Zeroizing::new(
        key_block.iter().map(|b| b ^ 0x36).collect::<Vec<_>>(),
    ).as_slice());
    inner.update(message);
    let inner_hash = inner.finalize();
    let mut outer = Sha256::new();
    outer.update(zeroize::Zeroizing::new(
        key_block.iter().map(|b| b ^ 0x5c).collect::<Vec<_>>(),
    ).as_slice());
    outer.update(inner_hash);
    outer.finalize().into()
}

#[cfg(test)]
mod tests {
    use super::*;

    const VECTORS: &str = include_str!("../../../tests/contracts/paper_signal_v2.json");

    fn vectors() -> serde_json::Value {
        serde_json::from_str(VECTORS).expect("golden vectors parse")
    }

    fn signal_from(fields: &serde_json::Value, signature: &str) -> PaperSignal {
        let mut object = fields.as_object().expect("fields object").clone();
        object.insert(
            "schema".into(),
            serde_json::Value::String(PAPER_SIGNAL_SCHEMA.into()),
        );
        object.insert(
            "signature".into(),
            serde_json::Value::String(signature.into()),
        );
        serde_json::from_value(serde_json::Value::Object(object)).expect("signal parses")
    }

    #[test]
    fn hmac_sha256_matches_rfc4231() {
        // RFC 4231 test case 1.
        let digest = hmac_sha256(&[0x0b; 20], b"Hi There");
        assert_eq!(
            hex_lower(&digest),
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
        );
        // RFC 4231 test case 6: key longer than the block size.
        let digest = hmac_sha256(
            &[0xaa; 131],
            b"Test Using Larger Than Block-Size Key - Hash Key First",
        );
        assert_eq!(
            hex_lower(&digest),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"
        );
    }

    #[test]
    fn golden_vectors_match_canonical_message_and_signature() {
        let doc = vectors();
        assert_eq!(doc["schema"], PAPER_SIGNAL_SCHEMA);
        let secret = doc["secret"].as_str().expect("secret");
        let cases = doc["vectors"].as_array().expect("vectors");
        assert!(cases.len() >= 4);
        for case in cases {
            let signature = case["signature"].as_str().expect("signature");
            let signal = signal_from(&case["fields"], signature);
            assert_eq!(
                signal.canonical_message().expect("canonical"),
                case["canonical_message"].as_str().expect("message"),
                "{}",
                case["name"]
            );
            assert_eq!(signal.sign(secret).expect("sign"), signature, "{}", case["name"]);
            assert!(signal.verify(secret), "{}", case["name"]);
        }
    }

    #[test]
    fn every_signed_field_tamper_breaks_verification() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let case = &doc["vectors"][0];
        let signature = case["signature"].as_str().expect("signature");
        let base = signal_from(&case["fields"], signature);
        let mut tampered = Vec::new();
        let mut s = base.clone();
        s.peer_id = "peer-b".into();
        tampered.push(s);
        let mut s = base.clone();
        s.instrument = "ETH-USD".into();
        tampered.push(s);
        let mut s = base.clone();
        s.observed_at += 1;
        tampered.push(s);
        let mut s = base.clone();
        s.price += 0.00000001;
        tampered.push(s);
        let mut s = base.clone();
        s.signal += 0.00000001;
        tampered.push(s);
        let mut s = base.clone();
        s.quantity += 0.00000001;
        tampered.push(s);
        let mut s = base.clone();
        s.current_position_notional += 0.00000001;
        tampered.push(s);
        let mut s = base.clone();
        s.daily_pnl += 0.00000001;
        tampered.push(s);
        for signal in tampered {
            assert!(!signal.verify(secret));
        }
    }

    #[test]
    fn legacy_unversioned_format_is_rejected() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let case = &doc["vectors"][0];
        // Pre-v2 payload: no schema field at all -> parse failure.
        let mut object = case["fields"].as_object().expect("fields").clone();
        object.insert(
            "signature".into(),
            serde_json::Value::String(case["signature"].as_str().unwrap().into()),
        );
        assert!(serde_json::from_value::<PaperSignal>(serde_json::Value::Object(
            object.clone()
        ))
        .is_err());
        // Old/wrong schema values are not negotiated down.
        for schema in ["osiris.paper-signal.v1", "osiris.observation.v1", ""] {
            let mut signal = signal_from(&case["fields"], case["signature"].as_str().unwrap());
            signal.schema = schema.into();
            assert_eq!(signal.validate(), Err("unsupported_schema"));
            assert!(!signal.verify(secret));
        }
        // Signature over the pre-v2 canonical message (no schema prefix)
        // must not verify under v2. Legacy signature for the basic vector
        // fields under the vector secret, computed independently.
        let legacy = signal_from(
            &case["fields"],
            "55890b3e7c6685aadd7d594c9bd8a2b2bd0a4ec4f6cd619d0dc5115ac5f2233e",
        );
        assert!(!legacy.verify(secret));
        // Unknown (unsigned) fields are rejected, not ignored.
        object.insert("schema".into(), PAPER_SIGNAL_SCHEMA.into());
        object.insert("live_trading".into(), serde_json::Value::Bool(true));
        assert!(serde_json::from_value::<PaperSignal>(serde_json::Value::Object(object)).is_err());
    }

    #[test]
    fn observation_artifact_v3_golden_vectors_bind_metadata() {
        let doc: serde_json::Value = serde_json::from_str(include_str!(
            "../../../tests/contracts/observation_artifact_v3.json"
        ))
        .expect("artifact vectors parse");
        assert_eq!(doc["schema"], "osiris.observation.v3");
        // Epoch microseconds are read back out of the canonical message
        // fields the Python side signed, so both sides agree on inputs.
        for case in doc["observation_vectors"].as_array().expect("vectors") {
            let f = &case["fields"];
            let parts: Vec<&str> = case["canonical_message"]
                .as_str()
                .expect("message")
                .split('|')
                .collect();
            let event_us: i64 = parts[3].parse().expect("event us");
            let avail_us: i64 = parts[4].parse().expect("avail us");
            let price = f["price"].as_f64().expect("price");
            assert_eq!(
                observation_artifact_message(
                    f["source"].as_str().unwrap(),
                    f["instrument"].as_str().unwrap(),
                    event_us,
                    avail_us,
                    price,
                )
                .expect("canonical"),
                case["canonical_message"].as_str().unwrap(),
                "{}",
                case["name"]
            );
            assert_eq!(
                observation_artifact_hash(
                    f["source"].as_str().unwrap(),
                    f["instrument"].as_str().unwrap(),
                    event_us,
                    avail_us,
                    price,
                )
                .expect("hash"),
                case["sha256"].as_str().unwrap(),
                "{}",
                case["name"]
            );
            // Metadata tamper changes the digest; separator injection and
            // the pre-v3 (instrument-less) form never reproduce it.
            let other = observation_artifact_hash(
                f["source"].as_str().unwrap(),
                "OTHER-USD",
                event_us,
                avail_us,
                price,
            )
            .expect("hash");
            assert_ne!(other, case["sha256"].as_str().unwrap());
            assert!(observation_artifact_hash(
                "a|b",
                f["instrument"].as_str().unwrap(),
                event_us,
                avail_us,
                price,
            )
            .is_err());
        }
        for case in doc["intent_vectors"].as_array().expect("vectors") {
            let f = &case["fields"];
            assert_eq!(
                intent_artifact_hash(
                    f["model_id"].as_str().unwrap(),
                    f["instrument"].as_str().unwrap(),
                    f["quantity"].as_f64().unwrap(),
                    f["max_notional"].as_f64().unwrap(),
                )
                .expect("hash"),
                case["sha256"].as_str().unwrap(),
                "{}",
                case["name"]
            );
        }
    }

    #[test]
    fn signer_does_not_require_a_dummy_signature() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let case = &doc["vectors"][0];
        let mut unsigned = signal_from(&case["fields"], "");
        assert_eq!(unsigned.validate(), Err("invalid_signature_format"));
        assert!(unsigned.canonical_message().is_ok());
        unsigned.signature = unsigned.sign(secret).expect("sign unsigned signal");
        assert_eq!(unsigned.signature, case["signature"].as_str().unwrap());
        assert!(unsigned.verify(secret));
    }

    #[test]
    fn weak_secret_separator_injection_and_bounds_fail_closed() {
        let doc = vectors();
        let case = &doc["vectors"][0];
        let signal = signal_from(&case["fields"], case["signature"].as_str().unwrap());
        assert_eq!(signal.sign(&"x".repeat(15)), Err("weak_secret"));
        assert!(signal.sign(&"x".repeat(16)).is_ok());
        assert!(!signal.verify(&"x".repeat(15)));
        for mutate in [
            |s: &mut PaperSignal| s.peer_id = "peer-a|BTC-USD".into(),
            |s: &mut PaperSignal| s.instrument = "BTC|USD".into(),
            |s: &mut PaperSignal| s.price = 1e16,
            |s: &mut PaperSignal| s.quantity = f64::NAN,
            |s: &mut PaperSignal| s.daily_pnl = -1e16,
            |s: &mut PaperSignal| s.observed_at = MAX_OBSERVED_AT + 1,
            |s: &mut PaperSignal| s.signature = "A".repeat(64),
        ] {
            let mut bad = signal.clone();
            mutate(&mut bad);
            assert!(bad.validate().is_err());
            assert!(!bad.verify(doc["secret"].as_str().unwrap()));
        }
    }
    #[test]
    fn negative_vectors_are_rejected_fail_closed() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let cases = doc["negative_vectors"].as_array().expect("negative vectors");
        assert!(cases.len() >= 30);
        for case in cases {
            // Either the payload does not parse/validate, or signature
            // verification fails; it must never verify.
            if let Ok(signal) =
                serde_json::from_value::<PaperSignal>(case["payload"].clone())
            {
                assert!(!signal.verify(secret), "{}", case["name"]);
            }
        }
    }

    #[test]
    fn secret_length_counts_code_points() {
        let doc = vectors();
        let case = &doc["vectors"][0];
        let signal = signal_from(&case["fields"], case["signature"].as_str().unwrap());
        for vector in doc["secret_vectors"].as_array().expect("secret vectors") {
            let secret = vector["secret"].as_str().expect("secret");
            assert_eq!(
                signal.sign(secret).is_ok(),
                vector["valid"].as_bool().expect("valid"),
                "{}",
                vector["name"]
            );
            if !vector["valid"].as_bool().unwrap() {
                assert!(!signal.verify(secret), "{}", vector["name"]);
            }
        }
    }

    #[test]
    fn freshness_vectors_match_verify_at_boundaries() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        for case in doc["freshness_vectors"].as_array().expect("freshness") {
            let signal: PaperSignal =
                serde_json::from_value(case["payload"].clone()).expect("signal parses");
            let now = case["now"].as_u64().expect("now");
            // Every freshness payload is validly signed; only the
            // window decides.
            assert!(signal.verify(secret), "{}", case["name"]);
            assert_eq!(
                signal.is_fresh(now),
                case["expected_fresh"].as_bool().expect("expected"),
                "{}",
                case["name"]
            );
            assert_eq!(
                signal.verify_at(secret, now),
                case["expected_fresh"].as_bool().unwrap(),
                "{}",
                case["name"]
            );
        }
    }

    #[test]
    fn replay_guard_is_single_use_and_fails_closed_when_full() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let case = &doc["freshness_vectors"][0];
        let signal: PaperSignal =
            serde_json::from_value(case["payload"].clone()).expect("signal parses");
        let now = case["now"].as_u64().expect("now");

        let mut guard = ReplayGuard::new();
        assert_eq!(guard.verify_and_claim(&signal, secret, now), Ok(()));
        // Second submission inside the window is a replay.
        assert_eq!(
            guard.verify_and_claim(&signal, secret, now),
            Err("observation_replayed")
        );
        // After the window it is stale, not fresh again: expiry of the
        // replay entry never resurrects an old observation.
        assert_eq!(
            guard.verify_and_claim(&signal, secret, now + REPLAY_EXPIRY_SECONDS + 1),
            Err("stale_or_future_observation")
        );

        // A badly signed or stale observation does not consume its
        // signature for a later valid submission.
        let mut guard = ReplayGuard::new();
        let mut bad = signal.clone();
        bad.quantity = 50.0;
        assert_eq!(
            guard.verify_and_claim(&bad, secret, now),
            Err("invalid_observation_signature")
        );
        assert_eq!(
            guard.verify_and_claim(&signal, secret, now + 31),
            Err("stale_or_future_observation")
        );
        assert_eq!(guard.verify_and_claim(&signal, secret, now), Ok(()));

        // Full of live signatures: fail closed, but expired entries
        // are purged so capacity recovers.
        let mut guard = ReplayGuard::with_capacity(2);
        assert!(guard.claim("a", now + 35, now));
        assert!(guard.claim("b", now + 35, now));
        assert!(!guard.claim("c", now + 35, now));
        assert!(!guard.claim("a", now + 35, now));
        assert!(guard.claim("c", now + 71, now + 36));
    }

    #[test]
    fn replay_claim_rejects_expired_oversized_and_unbounded_capacity() {
        let now = 1_000_000;
        let mut guard = ReplayGuard::new();
        // An already-expired claim must not succeed: the entry would
        // be purged on the next claim, re-admitting the same
        // signature (replay) instead of consuming it once.
        assert!(!guard.claim("sig", now, now));
        assert!(!guard.claim("sig", now - 1, now));
        assert!(guard.claim("sig", now + 35, now));
        assert!(!guard.claim("sig", now + 35, now));
        // Empty/oversized signatures are never stored (per-entry
        // memory stays bounded regardless of caller input).
        assert!(!guard.claim("", now + 35, now));
        assert!(!guard.claim(&"x".repeat(129), now + 35, now));
        // Caller capacity cannot defeat the named bound.
        let mut guard = ReplayGuard::with_capacity(usize::MAX);
        for i in 0..MAX_SEEN_SIGNATURES {
            assert!(guard.claim(&format!("sig-{i}"), now + 35, now));
        }
        assert!(!guard.claim("one-too-many", now + 35, now));
    }

    #[test]
    fn non_finite_and_duplicate_fields_fail_closed() {
        let doc = vectors();
        let secret = doc["secret"].as_str().expect("secret");
        let case = &doc["vectors"][0];
        let base = signal_from(&case["fields"], case["signature"].as_str().unwrap());
        // NaN/Infinity cannot appear in the strict-JSON vectors file.
        for mutate in [
            |s: &mut PaperSignal| s.price = f64::INFINITY,
            |s: &mut PaperSignal| s.signal = f64::NAN,
            |s: &mut PaperSignal| s.quantity = f64::NEG_INFINITY,
            |s: &mut PaperSignal| s.current_position_notional = f64::NAN,
            |s: &mut PaperSignal| s.daily_pnl = f64::INFINITY,
        ] {
            let mut bad = base.clone();
            mutate(&mut bad);
            assert!(bad.validate().is_err());
            assert!(!bad.verify(secret));
            assert!(bad.sign(secret).is_err());
        }
        // Duplicate JSON keys are a parse error here. (Python's JSON
        // layer keeps the last value instead; see the contract doc's
        // known-divergences note.)
        let duplicated = format!(
            concat!(
                "{{\"schema\":\"{}\",\"peer_id\":\"peer-a\",",
                "\"peer_id\":\"peer-b\",\"instrument\":\"BTC-USD\",",
                "\"observed_at\":1767225600,\"price\":100.0,\"signal\":0.8,",
                "\"quantity\":1.0,\"signature\":\"{}\"}}"
            ),
            PAPER_SIGNAL_SCHEMA,
            case["signature"].as_str().unwrap()
        );
        assert!(serde_json::from_str::<PaperSignal>(&duplicated).is_err());
    }
}
