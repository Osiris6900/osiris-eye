//! Push the current peer-metrics snapshot to the local health listener.
//!
//! The snapshot is whatever `PeerMetrics` recorded. This does not create
//! counters, and it does not wait for the health interval.

use crate::peer_metrics::{PeerMetric, PeerMetrics};
use tokio::sync::watch;

pub fn publish_snapshot(tx: &watch::Sender<Vec<PeerMetric>>, metrics: &PeerMetrics) {
    tx.send_replace(metrics.snapshot());
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};

    #[tokio::test]
    async fn an_event_is_visible_without_waiting_for_a_health_tick() {
        let mut metrics = PeerMetrics::default();
        let (tx, rx) = watch::channel(metrics.snapshot());
        assert!(rx.borrow().is_empty());
        let now = Instant::now();
        metrics.connected("12D3KooWAdminPeerMetricsExamp1e");
        metrics.sent("12D3KooWAdminPeerMetricsExamp1e", "one", now);
        assert!(rx.borrow().is_empty(), "recording alone must not pretend the listener was updated");
        publish_snapshot(&tx, &metrics);
        let published = rx.borrow().clone();
        assert_eq!(published.len(), 1);
        assert!(published[0].connected);
        assert_eq!(published[0].published_messages, 1);
        metrics.verified_receipt(
            "12D3KooWAdminPeerMetricsExamp1e",
            "one",
            now + Duration::from_millis(75),
        );
        publish_snapshot(&tx, &metrics);
        let after_receipt = rx.borrow().clone();
        assert_eq!(after_receipt[0].cryptographically_verified_receipts, 1);
        assert_eq!(after_receipt[0].latency_history[0].receipt_latency_ms, 75);
    }
}
