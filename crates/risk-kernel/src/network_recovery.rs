//! PR #503: Network verification & recovery fixes.
use serde::{Deserialize, Serialize};
use std::time::{SystemTime, UNIX_EPOCH};
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub enum PeerStatus { Healthy, Degraded, Unreachable, Quarantined }
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NetworkHealthRecord { pub peer_id: String, pub last_seen: u64, pub latency_ms: f64, pub status: PeerStatus }
pub struct NetworkRecoveryManager { pub history: Vec<NetworkHealthRecord>, pub max: usize, pub outage_ms: u64 }
impl NetworkRecoveryManager {
    pub fn new(max: usize, outage_ms: u64) -> Self { Self { history: vec![], max, outage_ms } }
    pub fn record(&mut self, r: NetworkHealthRecord) { self.history.push(r); if self.history.len() > self.max { self.history.remove(0); } }
    pub fn detect_outage(&self, peer: &str) -> bool {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        match self.history.iter().filter(|h| h.peer_id == peer).last() {
            None => true,
            Some(h) => (now - h.last_seen) > self.outage_ms,
        }
    }
    pub fn recover(&mut self, peer: &str) {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        self.record(NetworkHealthRecord { peer_id: peer.into(), last_seen: now, latency_ms: 0.0, status: PeerStatus::Healthy });
    }
}
#[cfg(test)] mod t { use super::*;
    #[test] fn outage() { let m = NetworkRecoveryManager::new(10, 60); assert!(m.detect_outage("x")); } }
