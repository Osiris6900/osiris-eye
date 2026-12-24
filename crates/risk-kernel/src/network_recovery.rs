//! Network verification & recovery primitives, fail-closed.
//!
//! This module was previously dead code: it was not declared in `lib.rs`
//! and depended on `serde`, which the crate does not declare, so it never
//! compiled. It is now wired in, std-only. Fixes versus the dead version:
//! `outage_ms` (milliseconds) was compared against an age in seconds, so
//! a 60s outage threshold actually fired after ~16.7 hours; future
//! `last_seen` values underflowed u64 (panic in debug, wrap in release);
//! `recover()` fabricated a Healthy record with zero latency without any
//! probe; quarantined/unreachable peers with a recent timestamp read as
//! healthy; and history trimming was O(n) per record.
use std::collections::VecDeque;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq)]
pub enum PeerStatus {
    Healthy,
    Degraded,
    Unreachable,
    Quarantined,
}

#[derive(Debug, Clone)]
pub struct NetworkHealthRecord {
    pub peer_id: String,
    /// Epoch seconds.
    pub last_seen: u64,
    pub latency_ms: f64,
    pub status: PeerStatus,
}

pub struct NetworkRecoveryManager {
    pub history: VecDeque<NetworkHealthRecord>,
    pub max: usize,
    /// Outage threshold in milliseconds (compared against age in ms).
    pub outage_ms: u64,
}

const MAX_HISTORY: usize = 100_000;
const MAX_PEER_ID_LEN: usize = 128;
/// Records timestamped further than this into the future are untrusted.
const MAX_FUTURE_SKEW_SECS: u64 = 300;
/// Ceiling on caller-configured outage threshold: an unbounded
/// `outage_ms` (e.g. u64::MAX from the stdin protocol) suppressed
/// every outage verdict forever.
const MAX_OUTAGE_MS: u64 = 7 * 24 * 60 * 60 * 1000;

fn now_secs() -> Option<u64> {
    SystemTime::now().duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs())
}

impl NetworkRecoveryManager {
    pub fn new(max: usize, outage_ms: u64) -> Self {
        Self { history: VecDeque::new(), max: max.min(MAX_HISTORY), outage_ms }
    }

    /// Record a health observation. Malformed records (empty/oversized
    /// peer id, non-finite or negative latency, future-dated beyond
    /// clock-skew allowance) are dropped, never stored as evidence of
    /// health. Returns whether the record was stored.
    pub fn record(&mut self, r: NetworkHealthRecord) -> bool {
        self.record_at(r, now_secs())
    }

    /// [`Self::record`] at a caller-supplied time (epoch seconds), so
    /// the `risk-primitives-verify` binary is deterministic. `None`
    /// (broken clock) stores nothing.
    pub fn record_at(&mut self, r: NetworkHealthRecord, now: Option<u64>) -> bool {
        if self.max == 0
            || r.peer_id.is_empty()
            || r.peer_id.len() > MAX_PEER_ID_LEN
            || !r.latency_ms.is_finite()
            || r.latency_ms < 0.0
        {
            return false;
        }
        let Some(now) = now else { return false };
        if r.last_seen > now.saturating_add(MAX_FUTURE_SKEW_SECS) {
            return false;
        }
        self.history.push_back(r);
        while self.history.len() > self.max {
            self.history.pop_front();
        }
        true
    }

    pub fn detect_outage(&self, peer: &str) -> bool {
        self.detect_outage_at(peer, now_secs())
    }

    /// [`Self::detect_outage`] at a caller-supplied time (epoch
    /// seconds); see [`Self::record_at`].
    pub fn detect_outage_at(&self, peer: &str, now: Option<u64>) -> bool {
        // No evidence, a broken clock, or an unconfigured threshold all
        // read as outage (fail-closed), never as healthy.
        let Some(now) = now else { return true };
        if self.outage_ms == 0 || self.outage_ms > MAX_OUTAGE_MS {
            return true;
        }
        match self.history.iter().rev().find(|h| h.peer_id == peer) {
            None => true,
            Some(h) => {
                if matches!(h.status, PeerStatus::Unreachable | PeerStatus::Quarantined) {
                    return true;
                }
                // Future-dated evidence is untrusted, not "just seen".
                if h.last_seen > now.saturating_add(MAX_FUTURE_SKEW_SECS) {
                    return true;
                }
                let age_ms = now.saturating_sub(h.last_seen).saturating_mul(1000);
                age_ms > self.outage_ms
            }
        }
    }

    /// Record the outcome of an actual recovery probe. Health is never
    /// fabricated: only a successful probe (`probe_ok`) records Healthy;
    /// a failed probe records Unreachable. Returns whether stored.
    pub fn recover(&mut self, peer: &str, probe_ok: bool, latency_ms: f64) -> bool {
        let Some(now) = now_secs() else { return false };
        self.record(NetworkHealthRecord {
            peer_id: peer.into(),
            last_seen: now,
            latency_ms,
            status: if probe_ok { PeerStatus::Healthy } else { PeerStatus::Unreachable },
        })
    }
}

#[cfg(test)]
mod t {
    use super::*;

    fn rec(peer: &str, last_seen: u64, status: PeerStatus) -> NetworkHealthRecord {
        NetworkHealthRecord { peer_id: peer.into(), last_seen, latency_ms: 5.0, status }
    }

    #[test]
    fn outage() {
        let m = NetworkRecoveryManager::new(10, 60_000);
        assert!(m.detect_outage("x"));
    }

    #[test]
    fn outage_threshold_is_milliseconds_not_seconds() {
        let mut m = NetworkRecoveryManager::new(10, 60_000);
        assert!(m.record_at(rec("p", 1_000, PeerStatus::Healthy), Some(1_000)));
        assert!(!m.detect_outage_at("p", Some(1_059)));
        // 61 seconds later exceeds a 60_000 ms threshold. The dead code
        // compared 61 > 60_000 and reported healthy for ~16.7 hours.
        assert!(m.detect_outage_at("p", Some(1_061)));
    }

    #[test]
    fn future_last_seen_fails_closed_without_panic() {
        let mut m = NetworkRecoveryManager::new(10, 60_000);
        assert!(!m.record_at(rec("p", u64::MAX, PeerStatus::Healthy), Some(1_000)));
        assert!(m.detect_outage_at("p", Some(1_000)));
        assert!(m.detect_outage_at("p", None));
    }

    #[test]
    fn quarantined_peer_is_outage_despite_recent_timestamp() {
        let mut m = NetworkRecoveryManager::new(10, 60_000);
        assert!(m.record_at(rec("p", 1_000, PeerStatus::Quarantined), Some(1_000)));
        assert!(m.detect_outage_at("p", Some(1_001)));
    }

    #[test]
    fn failed_probe_does_not_fabricate_health() {
        let mut m = NetworkRecoveryManager::new(10, 60_000);
        assert!(m.recover("p", false, 0.0));
        assert!(m.detect_outage("p"));
        assert!(m.recover("p", true, 3.0));
        assert!(!m.detect_outage("p"));
    }

    #[test]
    fn unbounded_outage_threshold_cannot_suppress_outage() {
        // u64::MAX outage_ms (stdin protocol) read every peer healthy.
        let mut m = NetworkRecoveryManager::new(10, u64::MAX);
        assert!(m.record_at(rec("p", 1_000, PeerStatus::Healthy), Some(1_000)));
        assert!(m.detect_outage_at("p", Some(1_001)));
        let mut m = NetworkRecoveryManager::new(10, MAX_OUTAGE_MS + 1);
        assert!(m.record_at(rec("p", 1_000, PeerStatus::Healthy), Some(1_000)));
        assert!(m.detect_outage_at("p", Some(1_001)));
    }

    #[test]
    fn malformed_records_are_dropped() {
        let mut m = NetworkRecoveryManager::new(10, 60_000);
        let mut bad = rec("p", 1_000, PeerStatus::Healthy);
        bad.latency_ms = f64::NAN;
        assert!(!m.record_at(bad, Some(1_000)));
        assert!(m.history.is_empty());
        assert!(m.detect_outage_at("p", Some(1_000)));
    }
}
