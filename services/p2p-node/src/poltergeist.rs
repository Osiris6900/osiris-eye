//! Auditable jittered health heartbeat with SHA-256 integrity fingerprints.
//! Not anti-forensics, self-modifying code, or an identity rotation protocol.
//! Outbound/logged headers go through `header_hygiene` (credential
//! redaction + injection rejection); hygiene only, no identity spoofing.
use osiris_p2p_node::env_config::optional_env;
use osiris_p2p_node::header_hygiene::{headers_are_clean, sanitize_headers};
use sha2::{Digest, Sha256};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

fn fingerprint(seed: &[u8], cycle: u64) -> String {
    let mut hasher = Sha256::new();
    hasher.update(seed);
    hasher.update(cycle.to_be_bytes());
    format!("{:x}", hasher.finalize())
}

fn interval_secs(cycle: u64) -> u64 {
    // Bounded deterministic jitter, useful for avoiding synchronized heartbeats.
    5 + cycle.wrapping_mul(0x9E3779B97F4A7C15).rotate_right(29) % 10
}

/// Diagnostic headers for a heartbeat, sanitised before logging/sending.
/// Any credential-bearing header a caller adds is redacted by hygiene.
fn diagnostic_headers(cycle: u64) -> Vec<(String, String)> {
    let cycle = cycle.to_string();
    sanitize_headers([
        ("User-Agent", "osiris-poltergeist"),
        ("X-Heartbeat-Cycle", cycle.as_str()),
        ("Accept", "application/json"),
    ])
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("OSIRIS Poltergeist: auditable heartbeat / diagnostics");
    let mut cycle = 0_u64;
    // A set-but-non-Unicode seed must not silently become the
    // well-known default fingerprint seed.
    let seed = optional_env("OSIRIS_HEARTBEAT_SEED")?
        .unwrap_or_else(|| "osiris-local-diagnostic".to_string());
    loop {
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH)
            .map(|elapsed| elapsed.as_secs()).unwrap_or_default();
        let headers = diagnostic_headers(cycle);
        println!("heartbeat cycle={cycle} timestamp={timestamp} fingerprint={} headers_clean={}",
            &fingerprint(seed.as_bytes(), cycle)[..16],
            headers_are_clean(headers.iter().map(|(n, v)| (n.as_str(), v.as_str()))));
        let wait = Duration::from_secs(interval_secs(cycle));
        cycle = cycle.wrapping_add(1);
        tokio::select! {
            _ = tokio::signal::ctrl_c() => { println!("heartbeat stopped"); return Ok(()); }
            _ = tokio::time::sleep(wait) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn diagnostic_headers_pass_hygiene() {
        let headers = diagnostic_headers(3);
        assert!(headers_are_clean(headers.iter().map(|(n, v)| (n.as_str(), v.as_str()))));
        assert!(headers.iter().all(|(n, _)| n == &n.to_ascii_lowercase()));
    }
    #[test]
    fn fingerprint_changes_by_cycle_and_seed() {
        assert_eq!(fingerprint(b"seed", 1), fingerprint(b"seed", 1));
        assert_ne!(fingerprint(b"seed", 1), fingerprint(b"seed", 2));
        assert_ne!(fingerprint(b"seed", 1), fingerprint(b"other", 1));
    }
    #[test]
    fn heartbeat_jitter_is_bounded() {
        for cycle in 0..1000 {
            assert!((5..15).contains(&interval_secs(cycle)));
        }
    }
}
