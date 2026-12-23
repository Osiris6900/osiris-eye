//! Plaintext observation frame used when recipient E2EE is off.
//!
//! Parsing rejects an oversized frame before `serde_json` allocates the
//! payload string. A successful parse is not provider truth, peer trust, or
//! permission to trade.

use crate::observation_policy;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::time::{SystemTime, UNIX_EPOCH};

/// Matches the core node's GossipSub `max_transmit_size`.
pub const MAX_OBSERVATION_BYTES: usize = 2 * 1024 * 1024;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ObservationEnvelope {
    pub schema: String,
    pub instrument: String,
    pub observed_at: String,
    pub provider: String,
    pub payload_sha256: String,
    pub payload: String,
}

impl ObservationEnvelope {
    pub fn validate(&self) -> Result<(), &'static str> {
        if self.schema != "osiris.observation.v1" {
            return Err("unsupported_schema");
        }
        // Control characters (including newlines) in free-text fields are
        // log-forging material for every downstream consumer that prints
        // them; no legitimate instrument or provider name contains them.
        if self.instrument.trim().is_empty() || self.instrument.len() > 64
            || self.instrument.chars().any(char::is_control)
        {
            return Err("invalid_instrument");
        }
        if self.provider.trim().is_empty() || self.provider.len() > 64
            || self.provider.chars().any(char::is_control)
        {
            return Err("invalid_provider");
        }
        if self.observed_at.trim().is_empty() || self.observed_at.len() > 40 {
            return Err("invalid_observed_at");
        }
        observation_policy::validate_timestamp(&self.observed_at, 0, None)?;
        if self.payload.len() > 1_048_576 {
            return Err("payload_too_large");
        }
        // Canonical digest form is lowercase hex on every side of the
        // contract: Python ingestion rejects uppercase, and record keys
        // embed the declared digest, so accepting uppercase here would
        // let one payload mint two identities and then be dropped at
        // ingestion. Reject non-canonical case fail-closed.
        let digest = self.payload_sha256.as_bytes();
        if digest.len() != 64
            || !digest
                .iter()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(b))
        {
            return Err("invalid_payload_sha256");
        }
        let actual = format!("{:x}", Sha256::digest(self.payload.as_bytes()));
        if actual != self.payload_sha256 {
            return Err("payload_hash_mismatch");
        }
        Ok(())
    }

    pub fn validate_for_network(&self, max_age: Option<u64>) -> Result<(), &'static str> {
        self.validate()?;
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| "invalid_system_clock")?
            .as_secs();
        observation_policy::validate_timestamp(&self.observed_at, now, max_age)
    }
}

/// Parse and validate before any durable replay admission. Rejected market
/// observations must not consume the finite replay journal.
pub fn parse_observation(
    data: &[u8],
    max_age: Option<u64>,
) -> Result<ObservationEnvelope, &'static str> {
    if data.len() > MAX_OBSERVATION_BYTES {
        return Err("observation_too_large");
    }
    let observation: ObservationEnvelope =
        serde_json::from_slice(data).map_err(|_| "invalid_json")?;
    observation.validate_for_network(max_age)?;
    Ok(observation)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn envelope(payload_sha256: String) -> ObservationEnvelope {
        ObservationEnvelope {
            schema: "osiris.observation.v1".into(),
            instrument: "BTC-USD".into(),
            observed_at: "2026-11-03T00:00:00Z".into(),
            provider: "coinbase-public".into(),
            payload_sha256,
            payload: "mid=101.25".into(),
        }
    }

    #[test]
    fn control_characters_in_free_text_fields_are_rejected() {
        let digest = format!("{:x}", Sha256::digest(b"mid=101.25"));
        let mut forged = envelope(digest.clone());
        forged.instrument = "BTC-USD\nobservation_received peer=victim".into();
        assert_eq!(forged.validate(), Err("invalid_instrument"));
        let mut forged = envelope(digest);
        forged.provider = "coinbase\u{1b}[2K".into();
        assert_eq!(forged.validate(), Err("invalid_provider"));
    }

    #[test]
    fn payload_digest_must_be_canonical_lowercase_hex() {
        let digest = format!("{:x}", Sha256::digest(b"mid=101.25"));
        assert!(envelope(digest.clone()).validate().is_ok());
        // Uppercase hex is the same digest bytes but not the canonical
        // contract form Python ingestion accepts; reject fail-closed.
        assert_eq!(
            envelope(digest.to_uppercase()).validate(),
            Err("invalid_payload_sha256")
        );
        assert_eq!(
            envelope("0".repeat(64)).validate(),
            Err("payload_hash_mismatch")
        );
    }
}
