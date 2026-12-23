//! Bounded metrics sourced from admitted Noise connections and verified receipts.
//! Receipt latency is end-to-end admission acknowledgement, not a ping RTT.
use serde::Serialize;
use std::collections::{HashMap, VecDeque};
use std::time::Instant;

#[derive(Clone, Debug, Serialize)]
pub struct LatencySample {
    pub elapsed_ms: u64,
    pub receipt_latency_ms: u64,
}

#[derive(Clone, Debug, Serialize)]
pub struct PeerMetric {
    pub peer_id: String,
    pub connected: bool,
    pub connections: u64,
    pub disconnects: u64,
    pub published_messages: u64,
    pub cryptographically_verified_receipts: u64,
    pub unconfirmed_timeouts: u64,
    pub latency_history: VecDeque<LatencySample>,
}

pub struct PeerMetrics {
    started: Instant,
    peers: HashMap<String, PeerMetric>,
    pending: HashMap<(String, String), Instant>,
}

impl Default for PeerMetrics {
    fn default() -> Self {
        Self { started: Instant::now(), peers: HashMap::new(), pending: HashMap::new() }
    }
}

fn valid_token(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && !value
            .chars()
            .any(|ch| ch.is_control() || ch.is_whitespace() || crate::is_format_char(ch))
}

impl PeerMetrics {
    fn peer(&mut self, peer: &str) -> Option<&mut PeerMetric> {
        if !valid_token(peer) { return None; }
        if !self.peers.contains_key(peer) && self.peers.len() >= 256 {
            // Churn must not saturate the table forever: evict one
            // disconnected peer (deterministically, smallest id) and its
            // pending sends. Connected peers are never evicted; if all
            // 256 are connected the new peer is simply not recorded.
            let evict = self.peers.values()
                .filter(|metric| !metric.connected)
                .map(|metric| metric.peer_id.clone())
                .min()?;
            self.peers.remove(&evict);
            self.pending.retain(|(pending_peer, _), _| pending_peer != &evict);
        }
        Some(self.peers.entry(peer.to_owned()).or_insert_with(|| PeerMetric {
            peer_id: peer.to_owned(), connected: false, connections: 0, disconnects: 0,
            published_messages: 0, cryptographically_verified_receipts: 0,
            unconfirmed_timeouts: 0, latency_history: VecDeque::new(),
        }))
    }
    pub fn connected(&mut self, peer: &str) {
        if let Some(metric) = self.peer(peer) {
            metric.connected = true; metric.connections = metric.connections.saturating_add(1);
        }
    }
    pub fn disconnected(&mut self, peer: &str) {
        if !valid_token(peer) { return; }
        if let Some(metric) = self.peers.get_mut(peer) {
            metric.connected = false; metric.disconnects = metric.disconnects.saturating_add(1);
        }
    }
    pub fn sent(&mut self, peer: &str, message_id: &str, now: Instant) {
        if !valid_token(peer) || !valid_token(message_id) { return; }
        let key = (peer.to_owned(), message_id.to_owned());
        if self.pending.contains_key(&key) || self.pending.len() >= 2048 { return; }
        if let Some(metric) = self.peer(peer) {
            metric.published_messages = metric.published_messages.saturating_add(1);
            self.pending.insert(key, now);
        }
    }
    pub fn verified_receipt(&mut self, peer: &str, message_id: &str, now: Instant) {
        if !valid_token(peer) || !valid_token(message_id) { return; }
        let key = (peer.to_owned(), message_id.to_owned());
        let Some(latency) = self.pending.get(&key).and_then(|sent| now.checked_duration_since(*sent)) else {
            return;
        };
        self.pending.remove(&key);
        let elapsed = u64::try_from(now.saturating_duration_since(self.started).as_millis())
            .unwrap_or(u64::MAX);
        if let Some(metric) = self.peers.get_mut(peer) {
            metric.cryptographically_verified_receipts = metric.cryptographically_verified_receipts.saturating_add(1);
            if metric.latency_history.len() == 60 { metric.latency_history.pop_front(); }
            metric.latency_history.push_back(LatencySample {
                elapsed_ms: elapsed,
                receipt_latency_ms: u64::try_from(latency.as_millis()).unwrap_or(u64::MAX),
            });
        }
    }
    pub fn timeout(&mut self, peer: &str, message_id: &str) {
        if !valid_token(peer) || !valid_token(message_id) { return; }
        if self.pending.remove(&(peer.to_owned(), message_id.to_owned())).is_some() {
            if let Some(metric) = self.peers.get_mut(peer) { metric.unconfirmed_timeouts = metric.unconfirmed_timeouts.saturating_add(1); }
        }
    }
    pub fn snapshot(&self) -> Vec<PeerMetric> {
        let mut result: Vec<PeerMetric> = self.peers.values().cloned().collect();
        result.sort_by(|a, b| a.peer_id.cmp(&b.peer_id)); result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn test_repeated_connection_events() {
        let mut metrics = PeerMetrics::default();
        metrics.connected("peer-a");
        assert!(metrics.peers["peer-a"].connected);
        assert_eq!(metrics.peers["peer-a"].connections, 1);

        metrics.disconnected("peer-a");
        assert!(!metrics.peers["peer-a"].connected);
        assert_eq!(metrics.peers["peer-a"].disconnects, 1);

        metrics.connected("peer-a");
        assert!(metrics.peers["peer-a"].connected);
        assert_eq!(metrics.peers["peer-a"].connections, 2);

        let peer = metrics.snapshot().pop().unwrap();
        assert_eq!(peer.disconnects, 1);
        assert_eq!(peer.connections, 2);
    }
    #[test]
    fn receipts_require_a_pending_send_and_do_not_double_count() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        metrics.connected("peer-a");
        metrics.verified_receipt("peer-a", "unsolicited", now);
        metrics.sent("peer-a", "one", now);
        metrics.verified_receipt("peer-a", "one", now + Duration::from_millis(75));
        metrics.verified_receipt("peer-a", "one", now + Duration::from_millis(76));
        metrics.disconnected("peer-a");
        let peer = metrics.snapshot().pop().unwrap();
        assert_eq!(peer.cryptographically_verified_receipts, 1);
        assert_eq!(peer.latency_history[0].receipt_latency_ms, 75);
        assert_eq!(peer.disconnects, 1); assert!(!peer.connected);
    }
    #[test]
    fn histories_and_pending_maps_are_bounded() {
        let mut metrics = PeerMetrics::default(); let now = Instant::now();
        for i in 0..100 { metrics.sent("a", &i.to_string(), now); metrics.verified_receipt("a", &i.to_string(), now); }
        assert_eq!(metrics.snapshot()[0].latency_history.len(), 60);
        for i in 0..3000 { metrics.sent("a", &format!("pending-{i}"), now); }
        assert_eq!(metrics.pending.len(), 2048);
    }

    #[test]
    fn test_duplicate_timeouts() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        metrics.connected("peer-a");
        metrics.timeout("peer-a", "one");
        assert_eq!(metrics.peers["peer-a"].unconfirmed_timeouts, 0);
        metrics.sent("peer-a", "one", now);
        metrics.timeout("peer-a", "one");
        assert_eq!(metrics.peers["peer-a"].unconfirmed_timeouts, 1);
        metrics.timeout("peer-a", "one");
        assert_eq!(metrics.peers["peer-a"].unconfirmed_timeouts, 1);
    }

    #[test]
    fn test_late_receipts() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        metrics.connected("peer-a");
        metrics.sent("peer-a", "one", now);
        assert_eq!(metrics.peers["peer-a"].published_messages, 1);
        metrics.verified_receipt("peer-a", "one", now + Duration::from_secs(60));
        let peer = metrics.snapshot().pop().unwrap();
        assert_eq!(peer.cryptographically_verified_receipts, 1);
        assert_eq!(peer.latency_history[0].receipt_latency_ms, 60_000);
    }

    #[test]
    fn out_of_order_receipt_leaves_send_pending() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        metrics.connected("peer-a");
        metrics.sent("peer-a", "one", now + Duration::from_millis(10));
        metrics.verified_receipt("peer-a", "one", now);
        assert_eq!(metrics.peers["peer-a"].cryptographically_verified_receipts, 0);
        assert!(metrics.peers["peer-a"].latency_history.is_empty());
        metrics.verified_receipt("peer-a", "one", now + Duration::from_millis(20));
        let peer = metrics.snapshot().pop().unwrap();
        assert_eq!(peer.cryptographically_verified_receipts, 1);
        assert_eq!(peer.latency_history[0].receipt_latency_ms, 10);
    }

    #[test]
    fn empty_and_forging_ids_are_not_recorded() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        metrics.connected("");
        metrics.connected("peer\nforged=1");
        metrics.connected("peer\u{202e}x");
        metrics.sent("peer-a", "", now);
        metrics.sent("peer-a", "msg id", now);
        metrics.verified_receipt(&"x".repeat(10_000), "one", now);
        metrics.timeout("peer-a", &"y".repeat(10_000));
        assert!(metrics.snapshot().is_empty());
        assert!(metrics.pending.is_empty());
    }

    #[test]
    fn disconnected_peer_is_evicted_so_churn_cannot_saturate_table() {
        let mut metrics = PeerMetrics::default();
        let now = Instant::now();
        for i in 0..256 {
            metrics.connected(&format!("peer-{i:03}"));
        }
        // All connected: a new peer is not recorded, none is evicted.
        metrics.connected("peer-new");
        assert_eq!(metrics.snapshot().len(), 256);
        assert!(metrics.snapshot().iter().all(|m| m.peer_id != "peer-new"));
        // Disconnect one (with a pending send), then a new peer takes
        // the slot and the evicted peer's pending send is dropped.
        metrics.sent("peer-000", "one", now);
        metrics.disconnected("peer-000");
        metrics.connected("peer-new");
        let snapshot = metrics.snapshot();
        assert_eq!(snapshot.len(), 256);
        assert!(snapshot.iter().any(|m| m.peer_id == "peer-new" && m.connected));
        assert!(snapshot.iter().all(|m| m.peer_id != "peer-000"));
        assert!(metrics.pending.is_empty());
    }
}
