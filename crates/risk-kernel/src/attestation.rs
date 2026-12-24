//! Rust mirror of the Python integration-gate HMAC attestation verifier
//! (`services/quant-api/src/osiris_api/integration_gate.py`, see
//! `docs/INTEGRATION_GATE_EVIDENCE.md`).
//!
//! Paper-only and fail-closed: this module only *verifies* evidence. It
//! never authorizes live trading (`live_trading_authorized` stays false in
//! the Python gate) and it does not submit or route orders.
//!
//! Canonical signed form, byte-identical to Python
//! `attestation_message`:
//! `osiris.integration-gate.v2|role|actor|subject|artifact_sha256|issued_us|expires_us`
//! with epoch-microsecond UTC timestamps. Callers supply epoch
//! microseconds directly; the timezone-aware-datetime requirement is a
//! Python parse-layer concern with no Rust analogue here.
//!
//! SHA-256/HMAC are implemented in-crate so the risk kernel keeps its
//! zero-dependency property (no new crates to audit or pin). Correctness
//! is pinned by the shared golden vectors in
//! `tests/integration_gate_attestation_vectors.csv`, which the Python
//! test suite consumes too, plus NIST/RFC 4231 known-answer tests below.
//! Prefer an audited crypto crate if this kernel ever takes dependencies.

use std::collections::HashMap;
use std::sync::Mutex;

/// Clock-skew allowance for `issued_at`, matching Python
/// `CLOCK_SKEW_SECONDS = 5.0`.
pub const CLOCK_SKEW_US: i64 = 5_000_000;
/// Minimum HMAC secret length, matching the Python gate's
/// `trust_not_configured` rule (`len(secret) < 16`). Python counts
/// characters; secrets are expected to be ASCII, and Rust counts bytes,
/// which is stricter-or-equal for non-ASCII input.
pub const MIN_SECRET_LEN: usize = 16;
/// Cap on remembered single-use signatures, matching Python
/// `_MAX_SEEN_SIGNATURES`. A registry full of live signatures fails
/// closed (new claims are refused).
pub const MAX_SEEN_SIGNATURES: usize = 10_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    Observation,
    License,
    ModelApproval,
    RiskApproval,
}

impl Role {
    pub fn as_str(self) -> &'static str {
        match self {
            Role::Observation => "observation",
            Role::License => "license",
            Role::ModelApproval => "model_approval",
            Role::RiskApproval => "risk_approval",
        }
    }

    pub fn from_str(value: &str) -> Option<Role> {
        match value {
            "observation" => Some(Role::Observation),
            "license" => Some(Role::License),
            "model_approval" => Some(Role::ModelApproval),
            "risk_approval" => Some(Role::RiskApproval),
            _ => None,
        }
    }

    /// Maximum issued->expires lifetime, matching Python
    /// `_MAX_ATTESTATION_LIFETIME` (600s observation, 86400s others).
    pub fn max_lifetime_us(self) -> i64 {
        match self {
            Role::Observation => 600_000_000,
            _ => 86_400_000_000,
        }
    }
}

/// One attestation as presented by a caller. Field limits mirror the
/// Python pydantic model: actor 1..=128 chars, subject 1..=256 chars,
/// `artifact_sha256`/`signature` lowercase hex64.
#[derive(Debug, Clone, Copy)]
pub struct Attestation<'a> {
    pub role: Role,
    pub actor: &'a str,
    pub subject: &'a str,
    pub artifact_sha256: &'a str,
    pub issued_us: i64,
    pub expires_us: i64,
    pub signature: &'a str,
}

/// A verification failure. `code()` returns the exact reason string the
/// Python gate emits, prefixed with the *expected* role.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AttestationFailure {
    /// Field limits/hex shape violated; Python rejects this at parse
    /// time (HTTP 422) before the gate runs.
    Malformed(Role),
    /// Secret missing or shorter than `MIN_SECRET_LEN`; Python gate
    /// reason `trust_not_configured`, signature not checked.
    TrustNotConfigured,
    RoleMismatch(Role),
    SubjectMismatch(Role),
    ActorUntrusted(Role),
    ArtifactHashMismatch(Role),
    LifetimeInvalid(Role),
    IssuedInFuture(Role),
    Expired(Role),
    SignatureInvalid(Role),
}

impl AttestationFailure {
    pub fn code(self) -> String {
        match self {
            AttestationFailure::TrustNotConfigured => "trust_not_configured".to_string(),
            AttestationFailure::Malformed(r) => format!("{}_evidence_malformed", r.as_str()),
            AttestationFailure::RoleMismatch(r) => {
                format!("{}_evidence_role_mismatch", r.as_str())
            }
            AttestationFailure::SubjectMismatch(r) => {
                format!("{}_evidence_subject_mismatch", r.as_str())
            }
            AttestationFailure::ActorUntrusted(r) => format!("{}_actor_untrusted", r.as_str()),
            AttestationFailure::ArtifactHashMismatch(r) => {
                format!("{}_artifact_hash_mismatch", r.as_str())
            }
            AttestationFailure::LifetimeInvalid(r) => {
                format!("{}_evidence_lifetime_invalid", r.as_str())
            }
            AttestationFailure::IssuedInFuture(r) => {
                format!("{}_evidence_issued_in_future", r.as_str())
            }
            AttestationFailure::Expired(r) => format!("{}_evidence_expired", r.as_str()),
            AttestationFailure::SignatureInvalid(r) => {
                format!("{}_evidence_signature_invalid", r.as_str())
            }
        }
    }
}

fn is_hex64(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Mirror of Python `_reject_separator`: `|` is the canonical-message
/// separator, so an actor/subject/source/instrument/model_id containing
/// it makes signed field boundaries ambiguous (`a|b` + `c` signs
/// identically to `a` + `b|c`). Control characters (ord < 32 or 127,
/// exactly Python's rule) are rejected for the same reason.
fn has_separator_or_control(value: &str) -> bool {
    value
        .chars()
        .any(|c| c == '|' || (c as u32) < 32 || (c as u32) == 127)
}

fn well_formed(att: &Attestation) -> bool {
    let actor_len = att.actor.chars().count();
    let subject_len = att.subject.chars().count();
    (1..=128).contains(&actor_len)
        && (1..=256).contains(&subject_len)
        && !has_separator_or_control(att.actor)
        && !has_separator_or_control(att.subject)
        && is_hex64(att.artifact_sha256)
        && is_hex64(att.signature)
}

/// Canonical signed form; byte-identical to Python `attestation_message`.
pub fn attestation_message(att: &Attestation) -> String {
    format!(
        "osiris.integration-gate.v2|{}|{}|{}|{}|{}|{}",
        att.role.as_str(),
        att.actor,
        att.subject,
        att.artifact_sha256,
        att.issued_us,
        att.expires_us
    )
}

/// Signer helper for trusted actors; the gate only verifies. Mirrors
/// Python `attestation_signature`.
pub fn attestation_signature(secret: &[u8], att: &Attestation) -> String {
    to_hex(&hmac_sha256(secret, attestation_message(att).as_bytes()))
}

/// Hash an observation attestation must bind to (server-recomputed).
/// Mirrors Python `observation_artifact_hash`. Returns `None` for a
/// non-finite or non-positive price (Python rejects those at parse) and
/// for an empty or separator/control-bearing source/instrument (Python
/// rejects those at parse; the digest fields are `|`-joined, so field
/// boundaries must stay unambiguous).
pub fn observation_artifact_hash(
    source: &str,
    instrument: &str,
    event_us: i64,
    available_us: i64,
    price: f64,
) -> Option<String> {
    if !price.is_finite()
        || price <= 0.0
        || source.is_empty()
        || instrument.is_empty()
        || has_separator_or_control(source)
        || has_separator_or_control(instrument)
    {
        return None;
    }
    let msg = format!(
        "osiris.observation.v3|{source}|{instrument}|{event_us}|{available_us}|{price:.8}"
    );
    Some(to_hex(&sha256(msg.as_bytes())))
}

/// Hash a risk attestation must bind to (server-recomputed). Mirrors
/// Python `intent_artifact_hash`. Returns `None` for non-finite or
/// non-positive quantity/max_notional and for an empty or
/// separator/control-bearing model_id/instrument (see
/// `observation_artifact_hash`).
pub fn intent_artifact_hash(
    model_id: &str,
    instrument: &str,
    quantity: f64,
    max_notional: f64,
) -> Option<String> {
    if !quantity.is_finite()
        || quantity <= 0.0
        || !max_notional.is_finite()
        || max_notional <= 0.0
        || model_id.is_empty()
        || instrument.is_empty()
        || has_separator_or_control(model_id)
        || has_separator_or_control(instrument)
    {
        return None;
    }
    let msg = format!(
        "osiris.paper-intent.v3|{model_id}|{instrument}|{quantity:.8}|{max_notional:.8}"
    );
    Some(to_hex(&sha256(msg.as_bytes())))
}

/// Verify one attestation, mirroring Python `_check_attestation` plus the
/// gate-level secret rule. Returns every failure found, in Python's
/// order; an empty vec means the evidence is valid. `now_us` is the
/// *server* clock in epoch microseconds. `expected_artifact` is the
/// server-recomputed hash for observation/risk roles, `None` for
/// license/model roles (external artifact, not fetched).
pub fn verify_attestation(
    att: &Attestation,
    expected_role: Role,
    expected_subject: &str,
    trusted_actors: &[&str],
    secret: &[u8],
    now_us: i64,
    expected_artifact: Option<&str>,
) -> Vec<AttestationFailure> {
    if !well_formed(att) {
        return vec![AttestationFailure::Malformed(expected_role)];
    }
    let mut reasons = Vec::new();
    if secret.len() < MIN_SECRET_LEN {
        // Python gate: trust_not_configured and the signature is not
        // checked (secret blanked), but the other checks still run.
        reasons.push(AttestationFailure::TrustNotConfigured);
    }
    if att.role != expected_role {
        reasons.push(AttestationFailure::RoleMismatch(expected_role));
    }
    if att.subject != expected_subject {
        reasons.push(AttestationFailure::SubjectMismatch(expected_role));
    }
    if !trusted_actors.contains(&att.actor) {
        reasons.push(AttestationFailure::ActorUntrusted(expected_role));
    }
    if let Some(expected) = expected_artifact {
        if !constant_time_eq(att.artifact_sha256.as_bytes(), expected.as_bytes()) {
            reasons.push(AttestationFailure::ArtifactHashMismatch(expected_role));
        }
    }
    let lifetime_us = att.expires_us.saturating_sub(att.issued_us);
    if lifetime_us <= 0 || lifetime_us > expected_role.max_lifetime_us() {
        reasons.push(AttestationFailure::LifetimeInvalid(expected_role));
    }
    if att.issued_us.saturating_sub(now_us) > CLOCK_SKEW_US {
        reasons.push(AttestationFailure::IssuedInFuture(expected_role));
    }
    if att.expires_us <= now_us {
        reasons.push(AttestationFailure::Expired(expected_role));
    }
    if secret.len() >= MIN_SECRET_LEN {
        let expected = attestation_signature(secret, att);
        if !constant_time_eq(expected.as_bytes(), att.signature.as_bytes()) {
            reasons.push(AttestationFailure::SignatureInvalid(expected_role));
        }
    }
    reasons
}

/// Single-use registry for observation attestations, mirroring Python
/// `_claim_signature`. Claim only after every other check has passed, so
/// a blocked attempt does not burn evidence; concurrent replays cannot
/// both claim. Expired entries are purged on each claim.
#[derive(Default)]
pub struct SingleUseRegistry {
    seen: Mutex<HashMap<String, i64>>,
}

impl SingleUseRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Returns true exactly once per signature within its validity
    /// window; false on replay or when full of live signatures
    /// (fail closed). An already-expired claim also fails:
    /// succeeding would store an entry the next claim purges,
    /// re-admitting the same signature instead of consuming it
    /// exactly once. Empty or oversized signatures are never
    /// stored, so per-entry memory stays bounded whatever the
    /// caller passes (real claims are 64/128-char hex).
    pub fn claim(&self, signature: &str, expires_us: i64, now_us: i64) -> bool {
        if signature.is_empty() || signature.len() > 256 || expires_us <= now_us {
            return false;
        }
        let mut seen = match self.seen.lock() {
            Ok(guard) => guard,
            Err(_) => return false, // poisoned lock: fail closed
        };
        seen.retain(|_, exp| *exp > now_us);
        if seen.contains_key(signature) {
            return false;
        }
        if seen.len() >= MAX_SEEN_SIGNATURES {
            return false;
        }
        seen.insert(signature.to_string(), expires_us);
        true
    }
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

/// HMAC-SHA256 (RFC 2104) over the in-crate SHA-256.
pub fn hmac_sha256(key: &[u8], message: &[u8]) -> [u8; 32] {
    let mut key_block = [0u8; 64];
    if key.len() > 64 {
        key_block[..32].copy_from_slice(&sha256(key));
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(64 + message.len());
    inner.extend(key_block.iter().map(|b| b ^ 0x36));
    inner.extend_from_slice(message);
    let inner_hash = sha256(&inner);
    let mut outer = Vec::with_capacity(64 + 32);
    outer.extend(key_block.iter().map(|b| b ^ 0x5c));
    outer.extend_from_slice(&inner_hash);
    sha256(&outer)
}

/// SHA-256 (FIPS 180-4). Zero-dependency by design; see module docs.
pub fn sha256(input: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let bit_len = (input.len() as u64).wrapping_mul(8);
    let mut msg = Vec::with_capacity(input.len() + 72);
    msg.extend_from_slice(input);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh) =
            (h[0], h[1], h[2], h[3], h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (slot, value) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *slot = slot.wrapping_add(value);
        }
    }
    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_known_answers() {
        // FIPS 180-4 examples.
        assert_eq!(
            to_hex(&sha256(b"")),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            to_hex(&sha256(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            to_hex(&sha256(
                b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
            )),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn hmac_sha256_rfc4231() {
        // RFC 4231 test cases 1, 2 and 6 (key longer than block size).
        assert_eq!(
            to_hex(&hmac_sha256(&[0x0b; 20], b"Hi There")),
            "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7"
        );
        assert_eq!(
            to_hex(&hmac_sha256(b"Jefe", b"what do ya want for nothing?")),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
        assert_eq!(
            to_hex(&hmac_sha256(
                &[0xaa; 131],
                b"Test Using Larger Than Block-Size Key - Hash Key First"
            )),
            "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54"
        );
    }

    #[test]
    fn registry_full_of_live_signatures_fails_closed() {
        let registry = SingleUseRegistry::new();
        for i in 0..MAX_SEEN_SIGNATURES {
            assert!(registry.claim(&format!("sig-{i}"), 2_000_000, 1_000_000));
        }
        assert!(!registry.claim("one-too-many", 2_000_000, 1_000_000));
        // Once entries expire they are purged and claims succeed again.
        assert!(registry.claim("one-too-many", 4_000_000, 3_000_000));
    }

    #[test]
    fn registry_rejects_expired_and_oversized_claims() {
        let registry = SingleUseRegistry::new();
        // An already-expired claim must not succeed: the entry would
        // be purged on the next claim, re-admitting the same
        // signature (replay) instead of consuming it once.
        assert!(!registry.claim("sig", 1_000_000, 1_000_000));
        assert!(!registry.claim("sig", 999_999, 1_000_000));
        assert!(registry.claim("sig", 2_000_000, 1_000_000));
        assert!(!registry.claim("sig", 2_000_000, 1_000_000));
        // Empty/oversized signatures are never stored.
        assert!(!registry.claim("", 2_000_000, 1_000_000));
        assert!(!registry.claim(&"x".repeat(257), 2_000_000, 1_000_000));
    }

    const SECRET: &[u8] = b"attestation-vector-secret-0123456789";
    const ARTIFACT: &str =
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const ISSUED: i64 = 1_794_139_190_000_000;
    const EXPIRES: i64 = 1_794_139_440_000_000;
    const NOW: i64 = 1_794_139_200_000_000;

    fn signed<'a>(
        role: Role,
        actor: &'a str,
        subject: &'a str,
        signature: &'a str,
    ) -> Attestation<'a> {
        Attestation {
            role,
            actor,
            subject,
            artifact_sha256: ARTIFACT,
            issued_us: ISSUED,
            expires_us: EXPIRES,
            signature,
        }
    }

    #[test]
    fn separator_boundary_shift_rejected_even_with_valid_hmac() {
        // `a|b`+`c` and `a`+`b|c` produce the identical canonical
        // message and therefore the identical valid HMAC. Both must
        // fail closed as malformed; neither may verify under the
        // other's field split (Python `_reject_separator` parity).
        let left = signed(Role::License, "a|b", "c", ARTIFACT);
        let right = signed(Role::License, "a", "b|c", ARTIFACT);
        assert_eq!(attestation_message(&left), attestation_message(&right));
        let sig = attestation_signature(SECRET, &left);
        for att in [
            signed(Role::License, "a|b", "c", &sig),
            signed(Role::License, "a", "b|c", &sig),
        ] {
            let failures = verify_attestation(
                &att,
                Role::License,
                att.subject,
                &[att.actor],
                SECRET,
                NOW,
                None,
            );
            assert_eq!(failures, vec![AttestationFailure::Malformed(Role::License)]);
        }
        // Control characters in actor/subject are malformed too.
        for (actor, subject) in [("a\nb", "c"), ("a", "b\tc"), ("a\u{7f}b", "c")] {
            let att = signed(Role::License, actor, subject, &sig);
            let failures =
                verify_attestation(&att, Role::License, subject, &[actor], SECRET, NOW, None);
            assert_eq!(failures, vec![AttestationFailure::Malformed(Role::License)]);
        }
    }

    #[test]
    fn artifact_hash_separator_injection_rejected() {
        // Boundary shifting inside the `|`-joined artifact digests.
        assert_eq!(
            observation_artifact_hash("verified|peer", "BTC-USD", ISSUED, ISSUED, 100.0),
            None
        );
        assert_eq!(
            observation_artifact_hash("verified-peer", "BTC|USD", ISSUED, ISSUED, 100.0),
            None
        );
        assert_eq!(
            observation_artifact_hash("verified\npeer", "BTC-USD", ISSUED, ISSUED, 100.0),
            None
        );
        assert_eq!(observation_artifact_hash("", "BTC-USD", ISSUED, ISSUED, 100.0), None);
        assert_eq!(intent_artifact_hash("research|v1", "BTC-USD", 2.0, 300.0), None);
        assert_eq!(intent_artifact_hash("research-v1", "BTC|USD", 2.0, 300.0), None);
        assert_eq!(intent_artifact_hash("research\tv1", "BTC-USD", 2.0, 300.0), None);
        assert_eq!(intent_artifact_hash("", "BTC-USD", 2.0, 300.0), None);
        // Clean inputs still hash (golden vectors pin the exact values).
        assert!(
            observation_artifact_hash("verified-peer", "BTC-USD", ISSUED, ISSUED, 100.0).is_some()
        );
        assert!(intent_artifact_hash("research-v1", "BTC-USD", 2.0, 300.0).is_some());
    }

    #[test]
    fn role_confusion_rejected() {
        // A license attestation presented where risk approval is
        // expected: role mismatch, even though its HMAC is valid.
        let license = signed(Role::License, "licensor-1", "verified-peer", ARTIFACT);
        let sig = attestation_signature(SECRET, &license);
        let license = signed(Role::License, "licensor-1", "verified-peer", &sig);
        let failures = verify_attestation(
            &license,
            Role::RiskApproval,
            "verified-peer",
            &["licensor-1"],
            SECRET,
            NOW,
            None,
        );
        assert_eq!(
            failures,
            vec![AttestationFailure::RoleMismatch(Role::RiskApproval)]
        );
        // Flipping the role field to risk_approval while replaying the
        // license signature: the role is inside the signed message, so
        // the HMAC no longer verifies.
        let flipped = signed(Role::RiskApproval, "licensor-1", "verified-peer", &sig);
        let failures = verify_attestation(
            &flipped,
            Role::RiskApproval,
            "verified-peer",
            &["licensor-1"],
            SECRET,
            NOW,
            None,
        );
        assert_eq!(
            failures,
            vec![AttestationFailure::SignatureInvalid(Role::RiskApproval)]
        );
    }

    #[test]
    fn truncated_signature_or_artifact_rejected() {
        let base = signed(Role::License, "licensor-1", "verified-peer", ARTIFACT);
        let sig = attestation_signature(SECRET, &base);
        // Truncated signature (63 hex chars) is malformed, never a
        // prefix match.
        let att = signed(Role::License, "licensor-1", "verified-peer", &sig[..63]);
        let failures = verify_attestation(
            &att,
            Role::License,
            "verified-peer",
            &["licensor-1"],
            SECRET,
            NOW,
            None,
        );
        assert_eq!(failures, vec![AttestationFailure::Malformed(Role::License)]);
        // Truncated artifact hash is malformed even with a signature
        // computed over the truncated form.
        let mut att = signed(Role::License, "licensor-1", "verified-peer", &sig);
        att.artifact_sha256 = &ARTIFACT[..63];
        let failures = verify_attestation(
            &att,
            Role::License,
            "verified-peer",
            &["licensor-1"],
            SECRET,
            NOW,
            None,
        );
        assert_eq!(failures, vec![AttestationFailure::Malformed(Role::License)]);
        // Empty actor/subject (truncation to zero) is malformed.
        for (actor, subject) in [("", "verified-peer"), ("licensor-1", "")] {
            let att = signed(Role::License, actor, subject, &sig);
            let failures =
                verify_attestation(&att, Role::License, subject, &[actor], SECRET, NOW, None);
            assert_eq!(failures, vec![AttestationFailure::Malformed(Role::License)]);
        }
    }

    #[test]
    fn shared_attestation_vectors() {
        let vectors = include_str!("../../../tests/integration_gate_attestation_vectors.csv");
        let registry = SingleUseRegistry::new();
        let mut cases = 0;
        for line in vectors
            .lines()
            .filter(|line| !line.is_empty() && !line.starts_with('#'))
        {
            let f: Vec<&str> = line.split(',').collect();
            assert_eq!(f.len(), 16, "bad attestation vector: {line}");
            let (kind, name, expected) = (f[0], f[1], f[15]);
            match kind {
                "attestation" => {
                    let att = Attestation {
                        role: Role::from_str(f[4]).expect("att role"),
                        actor: f[5],
                        subject: f[7],
                        artifact_sha256: f[9],
                        issued_us: f[11].parse().expect("issued_us"),
                        expires_us: f[12].parse().expect("expires_us"),
                        signature: f[14],
                    };
                    let trusted: Vec<&str> = f[8].split(';').filter(|s| !s.is_empty()).collect();
                    let failures = verify_attestation(
                        &att,
                        Role::from_str(f[3]).expect("expected role"),
                        f[6],
                        &trusted,
                        f[2].as_bytes(),
                        f[13].parse().expect("now_us"),
                        if f[10] == "-" { None } else { Some(f[10]) },
                    );
                    let codes: Vec<String> = failures.iter().map(|x| x.code()).collect();
                    let want: Vec<&str> = if expected == "ok" {
                        Vec::new()
                    } else {
                        expected.split(';').collect()
                    };
                    assert_eq!(codes, want, "vector {name}: {line}");
                }
                "observation_artifact" => {
                    let hash = observation_artifact_hash(
                        f[5],
                        f[6],
                        f[11].parse().expect("event_us"),
                        f[12].parse().expect("available_us"),
                        f[14].parse().expect("price"),
                    );
                    // "rejected" = separator/control input must fail
                    // closed (None here, ValueError in Python).
                    let want = if expected == "rejected" {
                        None
                    } else {
                        Some(expected)
                    };
                    assert_eq!(hash.as_deref(), want, "vector {name}");
                }
                "intent_artifact" => {
                    let hash = intent_artifact_hash(
                        f[7],
                        f[6],
                        f[9].parse().expect("quantity"),
                        f[10].parse().expect("max_notional"),
                    );
                    let want = if expected == "rejected" {
                        None
                    } else {
                        Some(expected)
                    };
                    assert_eq!(hash.as_deref(), want, "vector {name}");
                }
                "claim" => {
                    let claimed = registry.claim(
                        f[14],
                        f[12].parse().expect("expires_us"),
                        f[13].parse().expect("now_us"),
                    );
                    assert_eq!(
                        if claimed { "claimed" } else { "rejected" },
                        expected,
                        "vector {name}"
                    );
                }
                other => panic!("bad vector kind {other}: {line}"),
            }
            cases += 1;
        }
        assert!(cases >= 30, "attestation fixture unexpectedly incomplete");
    }
}
