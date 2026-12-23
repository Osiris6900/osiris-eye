//! Bounded, opt-in gossip publication of ShadowNetwork advisory alerts.
//!
//! PAPER-ONLY: an advisory is an observation for logging/dashboard use. It
//! carries no order instruction, and receivers must never turn one into a
//! trade. Publication is off unless the operator enables it in `main.rs`;
//! this module only defines the wire envelope and its fail-closed checks.
//!
//! Safety bounds, all enforced on decode (untrusted peer input):
//! - frame size cap, exact schema, unknown fields rejected;
//! - `publisher_peer_id` must equal the gossipsub-authenticated source, so
//!   a peer cannot attribute an advisory to another peer (the frame itself
//!   is signed by gossipsub Strict validation in the node);
//! - short freshness window (issued/expires), so captured frames cannot be
//!   replayed later;
//! - the embedded `Alert` must pass `Alert::validate` (paper-only, bounded
//!   symbol/message/contributors, synthetic labelling).
//!
//! `AdvisoryPublishGate` bounds outbound rate; `AdvisoryDedup` bounds the
//! receiver-side replay/log cache. Neither grows without bound.

use crate::spec_events::Alert;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::time::{Duration, Instant};

pub const SHADOW_ADVISORY_TOPIC: &str = "osiris/shadow-advisories/1";
pub const SHADOW_ADVISORY_SCHEMA: &str = "osiris.shadow_advisory.v1";
pub const MAX_SHADOW_ADVISORY_BYTES: usize = 2048;
/// Maximum lifetime of one advisory frame, in seconds.
pub const MAX_SHADOW_ADVISORY_TTL_SECS: u64 = 120;
/// Clock-skew allowance for `issued_at` in the future.
pub const SHADOW_ADVISORY_MAX_SKEW_SECS: u64 = 30;
/// Outbound cap: advisories per publish window.
pub const MAX_ADVISORIES_PER_WINDOW: u32 = 30;
pub const ADVISORY_PUBLISH_WINDOW: Duration = Duration::from_secs(60);
/// Receiver dedup cache cap (entries); expired entries prune first.
pub const MAX_ADVISORY_DEDUP_ENTRIES: usize = 1024;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ShadowAdvisory {
    pub schema: String,
    pub publisher_peer_id: String,
    pub issued_at: u64,
    pub expires_at: u64,
    pub alert: Alert,
}

impl ShadowAdvisory {
    pub fn new(alert: Alert, publisher_peer_id: &str, issued_at: u64) -> Result<Self, String> {
        let advisory = Self {
            schema: SHADOW_ADVISORY_SCHEMA.to_string(),
            publisher_peer_id: publisher_peer_id.to_string(),
            issued_at,
            expires_at: issued_at.saturating_add(MAX_SHADOW_ADVISORY_TTL_SECS),
            alert,
        };
        advisory.validate(publisher_peer_id, issued_at)?;
        Ok(advisory)
    }

    /// Validate against the gossipsub-authenticated source and local time.
    pub fn validate(&self, authenticated_source: &str, now_secs: u64) -> Result<(), String> {
        if self.schema != SHADOW_ADVISORY_SCHEMA {
            return Err("shadow_advisory_schema_mismatch".into());
        }
        if self.publisher_peer_id.is_empty()
            || self.publisher_peer_id.len() > 128
            || self.publisher_peer_id != authenticated_source
        {
            return Err("shadow_advisory_publisher_mismatch".into());
        }
        if self.issued_at > now_secs.saturating_add(SHADOW_ADVISORY_MAX_SKEW_SECS) {
            return Err("shadow_advisory_issued_in_future".into());
        }
        if self.expires_at <= now_secs
            || self.expires_at <= self.issued_at
            || self.expires_at - self.issued_at > MAX_SHADOW_ADVISORY_TTL_SECS
            || now_secs.saturating_sub(self.issued_at) > MAX_SHADOW_ADVISORY_TTL_SECS
        {
            return Err("shadow_advisory_expired_or_ttl_too_long".into());
        }
        self.alert.validate()
    }
}

/// Encode one alert for gossip publication. Fails closed on an invalid
/// alert or an oversized frame; never truncates.
pub fn encode_shadow_advisory(
    alert: &Alert,
    publisher_peer_id: &str,
    issued_at: u64,
) -> Result<Vec<u8>, String> {
    let advisory = ShadowAdvisory::new(alert.clone(), publisher_peer_id, issued_at)?;
    let bytes = serde_json::to_vec(&advisory).map_err(|_| "shadow_advisory_encode_failed")?;
    if bytes.len() > MAX_SHADOW_ADVISORY_BYTES {
        return Err("shadow_advisory_too_large".into());
    }
    Ok(bytes)
}

/// Decode and validate one untrusted advisory frame.
pub fn decode_shadow_advisory(
    data: &[u8],
    authenticated_source: &str,
    now_secs: u64,
) -> Result<ShadowAdvisory, String> {
    if data.is_empty() || data.len() > MAX_SHADOW_ADVISORY_BYTES {
        return Err("shadow_advisory_size_invalid".into());
    }
    let advisory: ShadowAdvisory =
        serde_json::from_slice(data).map_err(|_| "shadow_advisory_malformed")?;
    advisory.validate(authenticated_source, now_secs)?;
    Ok(advisory)
}

/// Fixed-window outbound rate gate. Bounded state: two scalars.
#[derive(Debug)]
pub struct AdvisoryPublishGate {
    window_started: Instant,
    published_in_window: u32,
}

impl AdvisoryPublishGate {
    pub fn new(now: Instant) -> Self {
        Self { window_started: now, published_in_window: 0 }
    }

    pub fn allow(&mut self, now: Instant) -> bool {
        if now.saturating_duration_since(self.window_started) >= ADVISORY_PUBLISH_WINDOW {
            self.window_started = now;
            self.published_in_window = 0;
        }
        if self.published_in_window >= MAX_ADVISORIES_PER_WINDOW {
            return false;
        }
        self.published_in_window += 1;
        true
    }
}

/// Bounded receiver-side dedup: the same frame (by digest) is surfaced at
/// most once while fresh. At capacity, expired entries prune first; a new
/// frame is then dropped rather than growing memory without bound.
#[derive(Debug, Default)]
pub struct AdvisoryDedup {
    seen: HashMap<[u8; 32], u64>, // frame digest -> expires_at
}

impl AdvisoryDedup {
    /// Returns true the first time a fresh frame is seen.
    pub fn first_seen(&mut self, data: &[u8], expires_at: u64, now_secs: u64) -> bool {
        let digest: [u8; 32] = Sha256::digest(data).into();
        if self.seen.contains_key(&digest) {
            return false;
        }
        if self.seen.len() >= MAX_ADVISORY_DEDUP_ENTRIES {
            self.seen.retain(|_, expiry| *expiry > now_secs);
            if self.seen.len() >= MAX_ADVISORY_DEDUP_ENTRIES {
                return false;
            }
        }
        self.seen.insert(digest, expires_at);
        true
    }

    pub fn len(&self) -> usize {
        self.seen.len()
    }

    pub fn is_empty(&self) -> bool {
        self.seen.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::spec_events::Severity;

    fn alert() -> Alert {
        Alert::new(
            Severity::Warning,
            "BTCUSDT",
            "paper-only alert: gap",
            vec!["oracle".into()],
            false,
        )
    }

    #[test]
    fn round_trip_paper_only() {
        let bytes = encode_shadow_advisory(&alert(), "peer-a", 1_000).unwrap();
        assert!(bytes.len() <= MAX_SHADOW_ADVISORY_BYTES);
        let decoded = decode_shadow_advisory(&bytes, "peer-a", 1_010).unwrap();
        assert_eq!(decoded.alert.symbol, "BTCUSDT");
        assert!(decoded.alert.paper_only && !decoded.alert.live_trading_authorized);
    }

    #[test]
    fn rejects_spoofed_publisher_expired_and_live_claims() {
        let bytes = encode_shadow_advisory(&alert(), "peer-a", 1_000).unwrap();
        // Another peer cannot re-attribute the frame to itself or to peer-a.
        assert!(decode_shadow_advisory(&bytes, "peer-b", 1_010).is_err());
        // Replay after expiry fails closed.
        assert!(decode_shadow_advisory(&bytes, "peer-a", 1_121).is_err());
        // Issued far in the future fails closed.
        assert!(decode_shadow_advisory(&bytes, "peer-a", 900).is_err());

        let mut live = alert();
        live.live_trading_authorized = true;
        assert!(encode_shadow_advisory(&live, "peer-a", 1_000).is_err());

        // Unknown fields and oversized frames are rejected, not ignored.
        let mut value: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        value["order"] = serde_json::json!("buy");
        let forged = serde_json::to_vec(&value).unwrap();
        assert!(decode_shadow_advisory(&forged, "peer-a", 1_010).is_err());
        assert!(decode_shadow_advisory(&vec![b'x'; MAX_SHADOW_ADVISORY_BYTES + 1], "peer-a", 1_010).is_err());
        assert!(decode_shadow_advisory(b"{}", "peer-a", 1_010).is_err());
    }

    #[test]
    fn publish_gate_and_dedup_are_bounded() {
        let now = Instant::now();
        let mut gate = AdvisoryPublishGate::new(now);
        for _ in 0..MAX_ADVISORIES_PER_WINDOW {
            assert!(gate.allow(now));
        }
        assert!(!gate.allow(now));
        assert!(gate.allow(now + ADVISORY_PUBLISH_WINDOW));

        let mut dedup = AdvisoryDedup::default();
        assert!(dedup.first_seen(b"frame", 2_000, 1_000));
        assert!(!dedup.first_seen(b"frame", 2_000, 1_000));
        assert_eq!(dedup.len(), 1);
    }
}
