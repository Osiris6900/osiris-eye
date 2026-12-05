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
        if self.instrument.trim().is_empty() || self.instrument.len() > 64 {
            return Err("invalid_instrument");
        }
        if self.provider.trim().is_empty() || self.provider.len() > 64 {
            return Err("invalid_provider");
        }
        if self.observed_at.trim().is_empty() || self.observed_at.len() > 40 {
            return Err("invalid_observed_at");
        }
        observation_policy::validate_timestamp(&self.observed_at, 0, None)?;
        if self.payload.len() > 1_048_576 {
            return Err("payload_too_large");
        }
        let digest = self.payload_sha256.as_bytes();
        if digest.len() != 64 || !digest.iter().all(u8::is_ascii_hexdigit) {
            return Err("invalid_payload_sha256");
        }
        let actual = format!("{:x}", Sha256::digest(self.payload.as_bytes()));
        if !actual.eq_ignore_ascii_case(&self.payload_sha256) {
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
