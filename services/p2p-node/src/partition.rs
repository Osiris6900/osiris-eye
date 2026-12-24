//! Partition, NAT/relay, and reservation-liveness policy primitives.
//!
//! These close gaps left by the earlier convergence/relay work:
//!
//! * [`PartitionMonitor`]: the quorum fence in `convergence` renewed its
//!   lease from a static voter list, so a leader partitioned into a
//!   minority renewed forever and the lease never fenced it. The monitor
//!   feeds *currently reachable* voters into renewal: a minority side
//!   stops renewing after a bounded grace window, its lease expires, and
//!   writes fail closed (split-brain prevention). Healing (majority
//!   reachable again) clears the minority clock.
//! * [`NatStatusTracker`]: autonat status was log-only. A stable
//!   `Private` verdict with no active relay reservation now yields an
//!   explicit ensure-reservation action; flap damping keeps a single
//!   probe result from churning relay state. A reservation is kept as
//!   fallback even when the node looks public -- dropping it on one
//!   probe would strand inbound peers if the verdict was wrong.
//! * [`RelayReservationTracker`]: an accepted reservation was trusted
//!   forever while the relay connection stayed up. The tracker records
//!   acceptance/renewal times and reports reservations that have gone
//!   stale (no renewal inside the window) so the caller can drop the
//!   listener and re-request instead of advertising a dead circuit.
//!
//! Everything here is process-local policy over caller-supplied
//! observations. It is same-host/overlay wiring only:
//! `independent_hosts_verified=false`, paper-only,
//! `live_trading_authorized=false`. Nothing here is independent-host
//! acceptance evidence.

use std::collections::HashMap;

/// Reachability verdict for the local node within its cluster.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PartitionState {
    /// A strict majority of the cluster is currently reachable.
    Majority,
    /// Minority reachable, but still inside the grace window (brief
    /// reconnect churn must not fence a healthy leader).
    MinorityGrace { since_ms: u64 },
    /// Minority reachable for at least the grace window: stop renewing
    /// the writer lease so it expires and writes fail closed.
    MinorityFenced { since_ms: u64 },
}

/// Majority-reachability monitor with minority grace hysteresis.
#[derive(Debug)]
pub struct PartitionMonitor {
    cluster_size: usize,
    quorum: usize,
    grace_ms: u64,
    minority_since_ms: Option<u64>,
}

impl PartitionMonitor {
    pub fn new(cluster_size: usize, grace_ms: u64) -> Result<Self, &'static str> {
        if cluster_size == 0 || cluster_size > 1024 {
            return Err("invalid_cluster_size");
        }
        if grace_ms > 3_600_000 {
            return Err("invalid_grace_ms");
        }
        Ok(Self {
            cluster_size,
            quorum: cluster_size / 2 + 1,
            grace_ms,
            minority_since_ms: None,
        })
    }

    pub fn quorum(&self) -> usize {
        self.quorum
    }

    /// Observe how many distinct configured voters (including self) are
    /// reachable right now. Callers must pass a distinct count; extra
    /// reachable non-voters never inflate it.
    pub fn observe(&mut self, reachable_voters: usize, now_ms: u64) -> PartitionState {
        // More reachable voters than the cluster has is impossible input
        // (double-counted or unconfigured peers); it cannot prove a
        // majority, so it takes the minority path instead of clearing
        // the fence.
        if reachable_voters >= self.quorum && reachable_voters <= self.cluster_size {
            self.minority_since_ms = None;
            return PartitionState::Majority;
        }
        let since = *self.minority_since_ms.get_or_insert(now_ms);
        // Clock rollback (now before the minority start) makes the
        // elapsed grace unknowable; saturating_sub would read it as
        // zero and extend grace indefinitely. Fail fenced.
        if now_ms < since || now_ms - since >= self.grace_ms {
            PartitionState::MinorityFenced { since_ms: since }
        } else {
            PartitionState::MinorityGrace { since_ms: since }
        }
    }

    /// True only in the fenced state; grace still permits renewal so a
    /// transient disconnect shorter than the grace window is invisible.
    pub fn is_fenced(&self, now_ms: u64) -> bool {
        match self.minority_since_ms {
            Some(since) => now_ms < since || now_ms - since >= self.grace_ms,
            None => false,
        }
    }
}

/// Autonat-style reachability verdict for this node's listen addresses.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NatStatus {
    Public,
    Private,
    Unknown,
}

/// What the node should do about relay reservations for a NAT verdict.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NatRelayAction {
    /// Private (stable) and no active reservation: obtain one, via a
    /// configured relay or, failing that, a connected bootstrap peer.
    EnsureRelayReservation,
    /// Private with a live reservation, or public with one kept as
    /// fallback: hold current state.
    HoldRelayFallback,
    /// Public and no reservation needed for inbound reachability.
    DirectPreferred,
    /// No stable verdict yet: keep probing, change nothing.
    ProbeNat,
}

/// Flap-damped NAT verdict tracker.
///
/// A verdict becomes *stable* after `stable_observations` consecutive
/// identical observations, so one stray autonat probe neither triggers
/// reservation churn nor drops the relay fallback.
#[derive(Debug)]
pub struct NatStatusTracker {
    stable_observations: u32,
    candidate: NatStatus,
    candidate_count: u32,
    stable: NatStatus,
}

impl NatStatusTracker {
    pub fn new(stable_observations: u32) -> Self {
        Self {
            // Clamp, not just floor: an unbounded requirement would never
            // stabilise, so a private node would never ensure a relay.
            stable_observations: stable_observations.clamp(1, 64),
            candidate: NatStatus::Unknown,
            candidate_count: 0,
            stable: NatStatus::Unknown,
        }
    }

    pub fn stable_status(&self) -> NatStatus {
        self.stable
    }

    /// Feed one autonat observation; returns the relay action for the
    /// resulting stable verdict.
    pub fn observe(
        &mut self,
        status: NatStatus,
        active_reservations: usize,
    ) -> NatRelayAction {
        if status == self.candidate {
            self.candidate_count = self.candidate_count.saturating_add(1);
        } else {
            self.candidate = status;
            self.candidate_count = 1;
        }
        if self.candidate_count >= self.stable_observations {
            self.stable = self.candidate;
        }
        self.action(active_reservations)
    }

    pub fn action(&self, active_reservations: usize) -> NatRelayAction {
        match self.stable {
            NatStatus::Private if active_reservations == 0 => {
                NatRelayAction::EnsureRelayReservation
            }
            NatStatus::Private => NatRelayAction::HoldRelayFallback,
            NatStatus::Public if active_reservations > 0 => {
                NatRelayAction::HoldRelayFallback
            }
            NatStatus::Public => NatRelayAction::DirectPreferred,
            NatStatus::Unknown => NatRelayAction::ProbeNat,
        }
    }
}

/// Liveness tracker for accepted relay reservations.
///
/// libp2p's relay client auto-renews reservations; if no acceptance or
/// renewal is seen inside `stale_after_ms` while we still believe the
/// reservation is active, the circuit is presumed dead (relay restarted
/// or silently dropped it) and must be re-requested rather than
/// advertised. Bounded capacity, fail-closed on overflow.
#[derive(Debug)]
pub struct RelayReservationTracker {
    capacity: usize,
    stale_after_ms: u64,
    last_confirmed_ms: HashMap<String, u64>,
}

impl RelayReservationTracker {
    pub fn new(capacity: usize, stale_after_ms: u64) -> Result<Self, &'static str> {
        // Bounded capacity and staleness window: capacity was silently
        // floored at 1 but unbounded above (table growth), and a huge
        // stale_after_ms would trust a dead reservation effectively
        // forever, defeating the liveness check this tracker exists for.
        if capacity == 0 || capacity > 4096 {
            return Err("invalid_reservation_capacity");
        }
        if stale_after_ms == 0 || stale_after_ms > 7 * 24 * 60 * 60 * 1000 {
            return Err("invalid_stale_after_ms");
        }
        Ok(Self {
            capacity,
            stale_after_ms,
            last_confirmed_ms: HashMap::new(),
        })
    }

    /// Record an acceptance or renewal confirmation for `relay_peer`.
    pub fn confirm(&mut self, relay_peer: &str, now_ms: u64) -> Result<(), &'static str> {
        if relay_peer.is_empty() || relay_peer.len() > 256 {
            return Err("invalid_relay_peer");
        }
        if !self.last_confirmed_ms.contains_key(relay_peer)
            && self.last_confirmed_ms.len() >= self.capacity
        {
            return Err("reservation_table_full");
        }
        self.last_confirmed_ms.insert(relay_peer.to_owned(), now_ms);
        Ok(())
    }

    pub fn forget(&mut self, relay_peer: &str) {
        self.last_confirmed_ms.remove(relay_peer);
    }

    pub fn is_active(&self, relay_peer: &str, now_ms: u64) -> bool {
        match self.last_confirmed_ms.get(relay_peer) {
            // Future-dated confirmation / clock rollback: saturating_sub
            // read it as age zero, so a u64::MAX confirmation stayed
            // active forever. Not yet confirmed at `now_ms` = inactive.
            Some(confirmed) => {
                now_ms >= *confirmed && now_ms - *confirmed < self.stale_after_ms
            }
            None => false,
        }
    }

    pub fn active_count(&self, now_ms: u64) -> usize {
        self.last_confirmed_ms
            .values()
            .filter(|confirmed| {
                now_ms >= **confirmed && now_ms - **confirmed < self.stale_after_ms
            })
            .count()
    }

    /// Remove and return every reservation gone stale at `now_ms`, in
    /// sorted order for deterministic caller behaviour.
    pub fn expire_stale(&mut self, now_ms: u64) -> Vec<String> {
        let mut stale: Vec<String> = self
            .last_confirmed_ms
            .iter()
            .filter(|(_, confirmed)| {
                now_ms < **confirmed || now_ms - **confirmed >= self.stale_after_ms
            })
            .map(|(peer, _)| peer.clone())
            .collect();
        stale.sort();
        for peer in &stale {
            self.last_confirmed_ms.remove(peer);
        }
        stale
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn minority_fences_only_after_grace_and_heals_on_majority() {
        let mut monitor = PartitionMonitor::new(5, 15_000).unwrap();
        assert_eq!(monitor.quorum(), 3);
        assert_eq!(monitor.observe(5, 0), PartitionState::Majority);
        // Partition into a 2-of-5 minority: grace first, then fenced.
        assert_eq!(
            monitor.observe(2, 10_000),
            PartitionState::MinorityGrace { since_ms: 10_000 }
        );
        assert!(!monitor.is_fenced(24_999));
        assert_eq!(
            monitor.observe(2, 25_000),
            PartitionState::MinorityFenced { since_ms: 10_000 }
        );
        assert!(monitor.is_fenced(25_000));
        // Heal: majority reachable clears the minority clock entirely.
        assert_eq!(monitor.observe(3, 26_000), PartitionState::Majority);
        assert!(!monitor.is_fenced(1_000_000));
        // A later brief dip starts a fresh grace window, not the old one.
        assert_eq!(
            monitor.observe(1, 30_000),
            PartitionState::MinorityGrace { since_ms: 30_000 }
        );
    }

    #[test]
    fn single_node_cluster_is_always_majority() {
        let mut monitor = PartitionMonitor::new(1, 0).unwrap();
        assert_eq!(monitor.observe(1, 0), PartitionState::Majority);
        assert_eq!(PartitionMonitor::new(0, 0).map(|_| ()), Err("invalid_cluster_size"));
    }

    #[test]
    fn nat_action_needs_stable_private_and_keeps_fallback_when_public() {
        let mut tracker = NatStatusTracker::new(2);
        // One private probe is not stable yet.
        assert_eq!(tracker.observe(NatStatus::Private, 0), NatRelayAction::ProbeNat);
        assert_eq!(
            tracker.observe(NatStatus::Private, 0),
            NatRelayAction::EnsureRelayReservation
        );
        // Reservation obtained: hold it.
        assert_eq!(tracker.action(1), NatRelayAction::HoldRelayFallback);
        // Flapping public once does not drop the fallback...
        assert_eq!(tracker.observe(NatStatus::Public, 1), NatRelayAction::HoldRelayFallback);
        // ...and even a stable public verdict keeps it as fallback.
        assert_eq!(tracker.observe(NatStatus::Public, 1), NatRelayAction::HoldRelayFallback);
        assert_eq!(tracker.action(0), NatRelayAction::DirectPreferred);
    }

    #[test]
    fn reservation_goes_stale_without_renewal_and_renews_cleanly() {
        let mut tracker = RelayReservationTracker::new(2, 75 * 60 * 1000).unwrap();
        tracker.confirm("relay-a", 0).unwrap();
        tracker.confirm("relay-b", 0).unwrap();
        assert_eq!(tracker.confirm("relay-c", 0), Err("reservation_table_full"));
        // Renewal refreshes only that relay.
        tracker.confirm("relay-a", 70 * 60 * 1000).unwrap();
        assert_eq!(tracker.active_count(76 * 60 * 1000), 1);
        assert!(!tracker.is_active("relay-b", 76 * 60 * 1000));
        assert_eq!(tracker.expire_stale(76 * 60 * 1000), vec!["relay-b".to_owned()]);
        // Expiry frees capacity for a replacement relay.
        tracker.confirm("relay-c", 76 * 60 * 1000).unwrap();
        tracker.forget("relay-a");
        assert_eq!(tracker.active_count(76 * 60 * 1000), 1);
    }
    #[test]
    fn impossible_reachable_count_cannot_clear_the_fence() {
        let mut monitor = PartitionMonitor::new(5, 15_000).unwrap();
        assert_eq!(monitor.observe(2, 0), PartitionState::MinorityGrace { since_ms: 0 });
        // 6 reachable in a 5-node cluster is impossible input, not proof
        // of majority: the minority clock keeps running to the fence.
        assert_eq!(
            monitor.observe(6, 20_000),
            PartitionState::MinorityFenced { since_ms: 0 }
        );
        assert_eq!(monitor.observe(5, 21_000), PartitionState::Majority);
    }

    #[test]
    fn tracker_config_bounds_fail_closed() {
        assert_eq!(
            RelayReservationTracker::new(0, 1000).map(|_| ()),
            Err("invalid_reservation_capacity")
        );
        assert_eq!(
            RelayReservationTracker::new(usize::MAX, 1000).map(|_| ()),
            Err("invalid_reservation_capacity")
        );
        assert_eq!(
            RelayReservationTracker::new(64, u64::MAX).map(|_| ()),
            Err("invalid_stale_after_ms")
        );
        assert!(RelayReservationTracker::new(64, 75 * 60 * 1000).is_ok());
        // An absurd stability requirement clamps so a private node can
        // still eventually ensure a relay reservation.
        let mut tracker = NatStatusTracker::new(u32::MAX);
        let mut action = NatRelayAction::ProbeNat;
        for _ in 0..64 {
            action = tracker.observe(NatStatus::Private, 0);
        }
        assert_eq!(action, NatRelayAction::EnsureRelayReservation);
    }

    #[test]
    fn clock_rollback_fails_closed_not_age_zero() {
        // Minority start in the future relative to now (rollback):
        // grace must not read as freshly started forever.
        let mut monitor = PartitionMonitor::new(5, 15_000).unwrap();
        assert_eq!(
            monitor.observe(2, 100_000),
            PartitionState::MinorityGrace { since_ms: 100_000 }
        );
        assert!(monitor.is_fenced(50_000));
        assert_eq!(
            monitor.observe(2, 50_000),
            PartitionState::MinorityFenced { since_ms: 100_000 }
        );
        // Future-dated reservation confirmation is not active now and
        // expires instead of staying active until u64::MAX.
        let mut tracker = RelayReservationTracker::new(4, 60_000).unwrap();
        tracker.confirm("relay-a", u64::MAX).unwrap();
        assert!(!tracker.is_active("relay-a", 1_000));
        assert_eq!(tracker.active_count(1_000), 0);
        assert_eq!(tracker.expire_stale(1_000), vec!["relay-a".to_string()]);
        tracker.confirm("relay-b", 10_000).unwrap();
        assert!(!tracker.is_active("relay-b", 9_999));
        assert!(tracker.is_active("relay-b", 10_000));
    }
}
