//! Convergence primitives wired into the verified-receipt gossip path.
//!
//! Rust mirror of the Python primitives in
//! `research_lab/network_convergence.py` (PR #729, #397/#398/#375/#378),
//! placed at the Rust trust boundary: only receipts whose signature this
//! process has already verified reach [`ConvergenceGate::admit_verified_receipt`].
//!
//! * #378 [`HybridLogicalClock`]: monotonic ordering under wall-clock
//!   regression; remote stamps beyond the skew bound are rejected instead
//!   of dragging the local clock.
//! * #398 [`IdentityBindings`]: a peer id binds to one identity-key
//!   fingerprint; rebinding, or one fingerprint claiming a second peer
//!   id, fails closed. Reputation/admission stays with `peer_trust` and
//!   the allowlist -- binding never admits.
//! * #397 [`ReceiptSyncGuard`]: NodeSync equivocation semantics for
//!   receipt events. The same `(recipient, message_id)` with the same
//!   envelope digest is a duplicate; with a different digest it is
//!   equivocation and every copy is excluded from then on, so arrival
//!   order never picks a winner. Capacity is bounded and fails closed.
//! * #375 [`QuorumFence`]: receipt commits are writes fenced by a
//!   strict-majority quorum claim and epoch fencing token. A node
//!   configured into a multi-node cluster without quorum voters cannot
//!   commit receipts. Fence state is process-local: this is same-host
//!   wiring only, not independent-host evidence
//!   (`independent_hosts_verified=false`, paper-only,
//!   `live_trading_authorized=false`).

use crate::partition::{PartitionMonitor, PartitionState};
use std::collections::{HashMap, HashSet};

/// Largest anti-entropy digest page accepted in one reconcile call.
/// Bounds the work a single (possibly hostile) peer can make us do
/// during partition-heal catch-up; callers page through the rest.
pub const MAX_SYNC_PAGE: usize = 1024;

const MAX_COUNTER: u32 = 1_000_000;
/// Python-mirror constructor caps (`network_convergence.py`): skew
/// 300_000 ms, PeerTrust `max_peers` 65_536, NodeSync capacity
/// 1_000_000. Constructors clamp instead of trusting an unbounded
/// caller value that would defeat the bound each type exists for.
pub const MAX_SKEW_MS: u64 = 300_000;
pub const MAX_IDENTITY_BINDINGS: usize = 65_536;
pub const MAX_RECEIPT_SYNC_CAPACITY: usize = 1_000_000;

fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 256
        && value.bytes().all(|byte| (0x21..=0x7e).contains(&byte))
}

fn valid_fingerprint(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

/// Monotonic hybrid logical clock for one node (#378).
#[derive(Debug)]
pub struct HybridLogicalClock {
    max_skew_ms: u64,
    physical_ms: u64,
    counter: u32,
}

impl HybridLogicalClock {
    pub fn new(max_skew_ms: u64) -> Self {
        Self { max_skew_ms: max_skew_ms.min(MAX_SKEW_MS), physical_ms: 0, counter: 0 }
    }

    fn advance(&mut self, physical_ms: u64, counter: u32) -> (u64, u32) {
        let (physical_ms, counter) = if counter > MAX_COUNTER {
            (physical_ms.saturating_add(1), 0)
        } else {
            (physical_ms, counter)
        };
        self.physical_ms = physical_ms;
        self.counter = counter;
        (physical_ms, counter)
    }

    /// Local event stamp; never goes backwards even if the wall clock does.
    pub fn tick(&mut self, wall_ms: u64) -> (u64, u32) {
        if wall_ms > self.physical_ms {
            self.advance(wall_ms, 0)
        } else {
            self.advance(self.physical_ms, self.counter.saturating_add(1))
        }
    }

    /// Merge a remote stamp. A stamp implausibly far in the future is
    /// rejected without moving the local clock.
    pub fn observe(
        &mut self,
        remote_physical_ms: u64,
        remote_counter: u32,
        wall_ms: u64,
    ) -> Result<(u64, u32), &'static str> {
        if remote_counter > MAX_COUNTER {
            return Err("invalid_remote_stamp");
        }
        if remote_physical_ms > wall_ms.saturating_add(self.max_skew_ms) {
            return Err("remote_clock_skew_exceeded");
        }
        let physical = wall_ms.max(self.physical_ms).max(remote_physical_ms);
        let counter = if physical == self.physical_ms && physical == remote_physical_ms {
            self.counter.max(remote_counter).saturating_add(1)
        } else if physical == self.physical_ms {
            self.counter.saturating_add(1)
        } else if physical == remote_physical_ms {
            remote_counter.saturating_add(1)
        } else {
            0
        };
        Ok(self.advance(physical, counter))
    }
}

/// Peer-id to identity-fingerprint binding, deny-only (#398).
#[derive(Debug)]
pub struct IdentityBindings {
    capacity: usize,
    by_peer: HashMap<String, String>,
    by_fingerprint: HashMap<String, String>,
}

impl IdentityBindings {
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.clamp(1, MAX_IDENTITY_BINDINGS),
            by_peer: HashMap::new(),
            by_fingerprint: HashMap::new(),
        }
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    /// Bind `peer_id` to `fingerprint` (SHA-256 hex of the verified
    /// identity public key). Rebinding or a Sybil-shaped second claim
    /// fails closed; the original binding is left untouched.
    pub fn bind(&mut self, peer_id: &str, fingerprint: &str) -> Result<(), &'static str> {
        if !valid_id(peer_id) {
            return Err("invalid_peer_id");
        }
        if !valid_fingerprint(fingerprint) {
            return Err("invalid_fingerprint");
        }
        if let Some(existing) = self.by_peer.get(peer_id) {
            return if existing == fingerprint {
                Ok(())
            } else {
                Err("identity_rebind")
            };
        }
        if self.by_fingerprint.contains_key(fingerprint) {
            return Err("fingerprint_already_bound");
        }
        if self.by_peer.len() >= self.capacity {
            return Err("identity_table_full");
        }
        self.by_peer.insert(peer_id.to_owned(), fingerprint.to_owned());
        self.by_fingerprint.insert(fingerprint.to_owned(), peer_id.to_owned());
        Ok(())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SyncOutcome {
    New,
    Duplicate,
}

/// NodeSync equivocation guard for verified receipt events (#397).
#[derive(Debug)]
pub struct ReceiptSyncGuard {
    capacity: usize,
    digests: HashMap<(String, String), String>,
    equivocated: HashSet<(String, String)>,
}

impl ReceiptSyncGuard {
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.clamp(1, MAX_RECEIPT_SYNC_CAPACITY),
            digests: HashMap::new(),
            equivocated: HashSet::new(),
        }
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    /// Record one verified receipt. Identical re-delivery is a duplicate
    /// (the caller may retry its commit); the same key with a different
    /// digest is equivocation and poisons the key for every copy.
    pub fn record(
        &mut self,
        recipient_peer_id: &str,
        message_id: &str,
        envelope_sha256: &str,
    ) -> Result<SyncOutcome, &'static str> {
        if !valid_id(recipient_peer_id) || !valid_id(message_id) {
            return Err("invalid_receipt_key");
        }
        if !valid_fingerprint(envelope_sha256) {
            return Err("invalid_envelope_digest");
        }
        let key = (recipient_peer_id.to_owned(), message_id.to_owned());
        if self.equivocated.contains(&key) {
            return Err("receipt_equivocation");
        }
        match self.digests.get(&key) {
            Some(existing) if existing == envelope_sha256 => Ok(SyncOutcome::Duplicate),
            Some(_) => {
                self.equivocated.insert(key);
                Err("receipt_equivocation")
            }
            None => {
                if self.digests.len() >= self.capacity {
                    return Err("sync_log_full");
                }
                self.digests.insert(key, envelope_sha256.to_owned());
                Ok(SyncOutcome::New)
            }
        }
    }

    /// One sorted page of `(recipient, message_id, envelope_sha256)`
    /// digests for anti-entropy exchange after a partition heals.
    /// Equivocated keys are excluded: they are poisoned, never offered
    /// as catch-up state. Sorting makes paging deterministic.
    pub fn digest_page(
        &self,
        offset: usize,
        limit: usize,
    ) -> Vec<(String, String, String)> {
        let limit = limit.min(MAX_SYNC_PAGE);
        let mut entries: Vec<(String, String, String)> = self
            .digests
            .iter()
            .filter(|(key, _)| !self.equivocated.contains(*key))
            .map(|((recipient, message_id), digest)| {
                (recipient.clone(), message_id.clone(), digest.clone())
            })
            .collect();
        entries.sort();
        entries.into_iter().skip(offset).take(limit).collect()
    }

    pub fn len(&self) -> usize {
        self.digests.len()
    }

    pub fn is_empty(&self) -> bool {
        self.digests.is_empty()
    }

    /// Reconcile one remote digest page against local state (partition
    /// recovery / multi-node sync). Returns the keys the caller should
    /// request from the peer (present remotely, missing locally) and
    /// the keys that equivocated across the partition (same key,
    /// different digest): those are poisoned locally so neither copy
    /// can ever commit, exactly as in [`Self::record`]. Arrival order
    /// never picks a winner. The whole page is validated before any
    /// state changes, so a malformed page fails closed untouched.
    pub fn reconcile_page(
        &mut self,
        remote: &[(String, String, String)],
    ) -> Result<SyncPlan, &'static str> {
        if remote.len() > MAX_SYNC_PAGE {
            return Err("sync_page_too_large");
        }
        for (recipient, message_id, digest) in remote {
            if !valid_id(recipient) || !valid_id(message_id) {
                return Err("invalid_receipt_key");
            }
            if !valid_fingerprint(digest) {
                return Err("invalid_envelope_digest");
            }
        }
        // The equivocated set must stay bounded like `digests`: a peer
        // could otherwise poison unbounded invented keys, one page at
        // a time, growing memory without limit (and pre-blocking
        // future verified receipts for those keys). Pre-scan the keys
        // this page would newly poison; if they would exceed capacity
        // the whole page fails closed with no state change, exactly
        // like a malformed page. (`record` may still poison a key it
        // already holds in `digests`, so the set is bounded by twice
        // capacity overall.)
        {
            let mut first_seen: HashMap<(String, String), &str> = HashMap::new();
            let mut would_poison: HashSet<(String, String)> = HashSet::new();
            for (recipient, message_id, digest) in remote {
                let key = (recipient.clone(), message_id.clone());
                match first_seen.get(&key) {
                    Some(first) if *first != digest.as_str() => {
                        would_poison.insert(key);
                    }
                    Some(_) => {}
                    None => {
                        first_seen.insert(key.clone(), digest.as_str());
                        if let Some(existing) = self.digests.get(&key) {
                            if existing != digest {
                                would_poison.insert(key);
                            }
                        }
                    }
                }
            }
            let new_poisons = would_poison
                .iter()
                .filter(|key| !self.equivocated.contains(*key))
                .count();
            if self.equivocated.len() + new_poisons > self.capacity {
                return Err("sync_log_full");
            }
        }
        let mut plan = SyncPlan::default();
        // Track the digest first seen per key *within this page*: the
        // same key carrying two different digests in one page is
        // equivocation, not a duplicate. Skipping repeats sight-unseen
        // (the previous behaviour) let a forked copy hide behind the
        // first entry and escape poisoning.
        let mut seen: HashMap<(String, String), String> = HashMap::new();
        for (recipient, message_id, digest) in remote {
            let key = (recipient.clone(), message_id.clone());
            if let Some(first_digest) = seen.get(&key) {
                if first_digest != digest && !self.equivocated.contains(&key) {
                    self.equivocated.insert(key.clone());
                    plan.request_missing.retain(|missing| missing != &key);
                    plan.equivocated.push(key);
                }
                continue;
            }
            seen.insert(key.clone(), digest.clone());
            if self.equivocated.contains(&key) {
                plan.equivocated.push(key);
                continue;
            }
            match self.digests.get(&key) {
                Some(existing) if existing == digest => plan.already_have += 1,
                Some(_) => {
                    self.equivocated.insert(key.clone());
                    plan.equivocated.push(key);
                }
                None => plan.request_missing.push(key),
            }
        }
        plan.request_missing.sort();
        plan.equivocated.sort();
        Ok(plan)
    }
}

/// Result of one anti-entropy reconcile page; see
/// [`ReceiptSyncGuard::reconcile_page`].
#[derive(Debug, Default, PartialEq, Eq)]
pub struct SyncPlan {
    /// Keys to request from the peer (bounded by the page size).
    pub request_missing: Vec<(String, String)>,
    /// Keys poisoned by cross-partition equivocation; excluded forever.
    pub equivocated: Vec<(String, String)>,
    /// Keys already present locally with the identical digest.
    pub already_have: usize,
}

/// Strict-majority quorum claim with epoch fencing (#375).
#[derive(Debug)]
pub struct QuorumFence {
    cluster_size: usize,
    quorum: usize,
    lease_ms: u64,
    epoch: u64,
    leader: Option<String>,
    lease_until_ms: u64,
    split_brain: bool,
}

impl QuorumFence {
    pub fn new(cluster_size: usize, lease_ms: u64) -> Result<Self, &'static str> {
        if cluster_size == 0 || cluster_size > 1024 {
            return Err("invalid_cluster_size");
        }
        if lease_ms == 0 || lease_ms > 3_600_000 {
            return Err("invalid_lease_ms");
        }
        Ok(Self {
            cluster_size,
            quorum: cluster_size / 2 + 1,
            lease_ms,
            epoch: 0,
            leader: None,
            lease_until_ms: 0,
            split_brain: false,
        })
    }

    /// Claim (or renew) leadership. Needs distinct voters forming a
    /// strict majority and an epoch at least as new as any seen; a
    /// second leader in the same epoch fences both sides. The leader
    /// must itself be one of the voters, and the distinct voter set
    /// cannot exceed the cluster size: a leader nobody voted for, or
    /// more voters than the cluster has members (unconfigured or
    /// double-counted peers), is impossible input, not a quorum --
    /// e.g. voter config naming only other peers must fence the
    /// local node, never let it commit as an unelected leader.
    pub fn claim(
        &mut self,
        leader_id: &str,
        epoch: u64,
        voters: &[String],
        now_ms: u64,
    ) -> Result<u64, &'static str> {
        if !valid_id(leader_id) || epoch == 0 {
            return Err("invalid_claim");
        }
        if voters.len() > 1024 {
            return Err("invalid_voter_set");
        }
        let distinct: HashSet<&str> = voters.iter().map(String::as_str).collect();
        if distinct.iter().any(|voter| !valid_id(voter)) {
            return Err("invalid_voter");
        }
        if distinct.len() > self.cluster_size {
            return Err("invalid_voter_set");
        }
        if !distinct.contains(leader_id) {
            return Err("leader_not_voter");
        }
        if distinct.len() < self.quorum {
            return Err("no_quorum");
        }
        if epoch < self.epoch {
            return Err("stale_epoch");
        }
        if epoch == self.epoch && self.split_brain {
            // Split brain fences BOTH sides: the incumbent re-claiming
            // the same epoch must not clear the fence unilaterally.
            // Only a higher-epoch quorum claim resolves it.
            return Err("split_brain_fenced");
        }
        if epoch == self.epoch {
            match &self.leader {
                Some(current) if current != leader_id => {
                    self.split_brain = true;
                    return Err("split_brain_detected");
                }
                Some(_) if !self.split_brain => {
                    self.lease_until_ms = now_ms.saturating_add(self.lease_ms);
                    return Ok(epoch);
                }
                _ => {}
            }
        }
        self.epoch = epoch;
        self.leader = Some(leader_id.to_owned());
        self.split_brain = false;
        self.lease_until_ms = now_ms.saturating_add(self.lease_ms);
        Ok(epoch)
    }

    /// Fencing check for one write under `fencing_token`.
    pub fn check_write(
        &self,
        leader_id: &str,
        fencing_token: u64,
        now_ms: u64,
    ) -> Result<(), &'static str> {
        if self.split_brain {
            return Err("split_brain_fenced");
        }
        match &self.leader {
            None => Err("no_leader"),
            Some(current) if current != leader_id => Err("not_leader"),
            Some(_) if fencing_token != self.epoch => Err("stale_fencing_token"),
            Some(_) if now_ms >= self.lease_until_ms => Err("lease_expired"),
            Some(_) => Ok(()),
        }
    }
}

/// All four primitives composed for the verified-receipt commit path.
///
/// The gate is process-local (same-host only). A single-node deployment
/// is `cluster_size=1` with the local peer as sole voter; configuring a
/// larger cluster without quorum voters fails closed at claim time and
/// every receipt commit is then rejected until the operator fixes the
/// configuration -- it never silently degrades to single-writer.
#[derive(Debug)]
pub struct ConvergenceGate {
    clock: HybridLogicalClock,
    bindings: IdentityBindings,
    sync: ReceiptSyncGuard,
    fence: QuorumFence,
    partition: PartitionMonitor,
    leader_id: String,
    epoch: u64,
    voters: Vec<String>,
}

impl ConvergenceGate {
    pub fn new(
        leader_id: String,
        cluster_size: usize,
        epoch: u64,
        voters: Vec<String>,
        now_ms: u64,
    ) -> Result<Self, &'static str> {
        let mut gate = Self {
            // Matches the receipt freshness window's future-skew bound.
            clock: HybridLogicalClock::new(30_000),
            bindings: IdentityBindings::new(4096),
            sync: ReceiptSyncGuard::new(100_000),
            fence: QuorumFence::new(cluster_size, 60_000)?,
            // Grace well under the 60s lease: brief reconnect churn is
            // invisible, a real minority partition stops renewing in
            // time for the lease to fence it.
            partition: PartitionMonitor::new(cluster_size, 15_000)?,
            leader_id,
            epoch,
            voters,
        };
        gate.renew(now_ms)?;
        Ok(gate)
    }

    /// Renew the writer lease; called on the receipt tick. Failure
    /// leaves the fence to expire, after which commits fail closed.
    ///
    /// This form assumes every configured voter is reachable and is
    /// only correct for single-node/same-host wiring. Multi-node
    /// callers must use [`Self::renew_with_reachability`] so a
    /// partitioned minority cannot renew itself forever.
    pub fn renew(&mut self, now_ms: u64) -> Result<u64, &'static str> {
        self.fence.claim(&self.leader_id, self.epoch, &self.voters, now_ms)
    }

    /// Renew only while a strict majority of the configured voters is
    /// currently reachable (split-brain prevention). `reachable_voters`
    /// is the caller's live connectivity view (self plus connected
    /// peers); non-voters and duplicates never inflate the count. A
    /// minority inside the grace window still renews (reconnect churn);
    /// past it, renewal fails with `partition_minority_fenced`, the
    /// lease expires, and commits fail closed until the partition
    /// heals. Healing alone does not resurrect a stale epoch against a
    /// higher-epoch leader elsewhere -- that still needs a new claim.
    pub fn renew_with_reachability(
        &mut self,
        now_ms: u64,
        reachable_voters: &[String],
    ) -> Result<u64, &'static str> {
        let reachable: HashSet<&str> = reachable_voters
            .iter()
            .map(String::as_str)
            .filter(|voter| self.voters.iter().any(|configured| configured == voter))
            .collect();
        match self.partition.observe(reachable.len(), now_ms) {
            PartitionState::MinorityFenced { .. } => Err("partition_minority_fenced"),
            PartitionState::Majority | PartitionState::MinorityGrace { .. } => {
                self.fence.claim(&self.leader_id, self.epoch, &self.voters, now_ms)
            }
        }
    }

    /// Anti-entropy digest page of locally committed receipts, for
    /// partition-heal catch-up exchange with a peer.
    pub fn receipt_digest_page(
        &self,
        offset: usize,
        limit: usize,
    ) -> Vec<(String, String, String)> {
        self.sync.digest_page(offset, limit)
    }

    /// Reconcile a peer's digest page; see
    /// [`ReceiptSyncGuard::reconcile_page`]. Read-only with respect to
    /// the writer fence: sync planning never admits a receipt, the
    /// requested copies still pass `admit_verified_receipt`.
    pub fn reconcile_receipt_page(
        &mut self,
        remote: &[(String, String, String)],
    ) -> Result<SyncPlan, &'static str> {
        self.sync.reconcile_page(remote)
    }

    /// Admit one signature-verified receipt to the commit path.
    ///
    /// Order matters: the quorum fence is checked first so a fenced
    /// writer records no state and the receipt stays retryable; clock,
    /// identity binding, and equivocation checks then run only on
    /// verified behaviour. `identity_fingerprint` is the SHA-256 hex
    /// of the recipient identity public key from the verified key
    /// binding, never a caller-supplied label.
    pub fn admit_verified_receipt(
        &mut self,
        recipient_peer_id: &str,
        identity_fingerprint: &str,
        message_id: &str,
        envelope_sha256: &str,
        accepted_at_secs: u64,
        now_secs: u64,
    ) -> Result<SyncOutcome, &'static str> {
        let now_ms = now_secs.saturating_mul(1000);
        self.fence.check_write(&self.leader_id, self.epoch, now_ms)?;
        self.clock
            .observe(accepted_at_secs.saturating_mul(1000), 0, now_ms)?;
        self.bindings.bind(recipient_peer_id, identity_fingerprint)?;
        self.sync.record(recipient_peer_id, message_id, envelope_sha256)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fingerprint(byte: char) -> String {
        std::iter::repeat_n(byte, 64).collect()
    }

    #[test]
    fn hlc_is_monotonic_under_wall_regression_and_rejects_future_skew() {
        let mut clock = HybridLogicalClock::new(1000);
        assert_eq!(clock.tick(5000), (5000, 0));
        assert_eq!(clock.tick(4000), (5000, 1));
        assert_eq!(clock.observe(5000, 7, 4500), Ok((5000, 8)));
        assert_eq!(clock.observe(99_000, 0, 5000), Err("remote_clock_skew_exceeded"));
        // The rejected stamp did not drag the local clock.
        assert_eq!(clock.tick(5000), (5000, 9));
    }

    #[test]
    fn constructor_bounds_match_python_mirror_caps() {
        // Skew cap 300_000 ms (Python HybridLogicalClock): an unbounded
        // skew would let a remote stamp drag the local clock arbitrarily.
        let mut clock = HybridLogicalClock::new(u64::MAX);
        assert_eq!(clock.observe(305_001, 0, 5_000), Err("remote_clock_skew_exceeded"));
        assert!(clock.observe(305_000, 0, 5_000).is_ok());
        // Capacity caps: PeerTrust max_peers 65_536, NodeSync 1_000_000.
        assert_eq!(IdentityBindings::new(usize::MAX).capacity(), 65_536);
        assert_eq!(IdentityBindings::new(0).capacity(), 1);
        assert_eq!(ReceiptSyncGuard::new(usize::MAX).capacity(), 1_000_000);
        assert_eq!(ReceiptSyncGuard::new(0).capacity(), 1);
    }

    #[test]
    fn identity_binding_rejects_rebind_and_sybil_claim() {
        let mut bindings = IdentityBindings::new(2);
        assert_eq!(bindings.bind("peer-a", &fingerprint('a')), Ok(()));
        assert_eq!(bindings.bind("peer-a", &fingerprint('a')), Ok(()));
        assert_eq!(bindings.bind("peer-a", &fingerprint('b')), Err("identity_rebind"));
        assert_eq!(
            bindings.bind("peer-b", &fingerprint('a')),
            Err("fingerprint_already_bound")
        );
        assert_eq!(bindings.bind("peer-b", &fingerprint('b')), Ok(()));
        assert_eq!(bindings.bind("peer-c", &fingerprint('c')), Err("identity_table_full"));
    }

    #[test]
    fn receipt_sync_dedupes_and_equivocation_poisons_every_copy() {
        let mut guard = ReceiptSyncGuard::new(2);
        assert_eq!(guard.record("peer-a", "m1", &fingerprint('a')), Ok(SyncOutcome::New));
        assert_eq!(
            guard.record("peer-a", "m1", &fingerprint('a')),
            Ok(SyncOutcome::Duplicate)
        );
        assert_eq!(
            guard.record("peer-a", "m1", &fingerprint('b')),
            Err("receipt_equivocation")
        );
        // Even the first copy is excluded once equivocation is seen.
        assert_eq!(
            guard.record("peer-a", "m1", &fingerprint('a')),
            Err("receipt_equivocation")
        );
        assert_eq!(guard.record("peer-a", "m2", &fingerprint('a')), Ok(SyncOutcome::New));
        assert_eq!(guard.record("peer-a", "m3", &fingerprint('a')), Err("sync_log_full"));
    }

    #[test]
    fn quorum_fence_minority_cannot_write_and_split_brain_fences_both() {
        let voters = vec!["n1".to_owned(), "n2".to_owned()];
        let mut fence = QuorumFence::new(3, 30_000).unwrap();
        assert_eq!(fence.claim("n1", 1, &voters[..1], 0), Err("no_quorum"));
        assert_eq!(fence.check_write("n1", 1, 0), Err("no_leader"));
        assert_eq!(fence.claim("n1", 1, &voters, 0), Ok(1));
        assert_eq!(fence.check_write("n1", 1, 1000), Ok(()));
        assert_eq!(fence.check_write("n1", 1, 30_000), Err("lease_expired"));
        // Same-epoch second leader: split brain fences the incumbent too.
        assert_eq!(fence.claim("n2", 1, &voters, 1000), Err("split_brain_detected"));
        assert_eq!(fence.check_write("n1", 1, 1000), Err("split_brain_fenced"));
        // The incumbent cannot clear the fence by re-claiming the
        // same epoch, and neither can the challenger.
        assert_eq!(fence.claim("n1", 1, &voters, 1000), Err("split_brain_fenced"));
        assert_eq!(fence.claim("n2", 1, &voters, 1000), Err("split_brain_fenced"));
        assert_eq!(fence.check_write("n1", 1, 1000), Err("split_brain_fenced"));
        assert_eq!(fence.check_write("n2", 1, 1000), Err("split_brain_fenced"));
        // A higher-epoch quorum claim resolves it; stale tokens stay fenced.
        assert_eq!(fence.claim("n2", 2, &voters, 1000), Ok(2));
        assert_eq!(fence.check_write("n1", 1, 1000), Err("not_leader"));
        assert_eq!(fence.check_write("n2", 1, 1000), Err("stale_fencing_token"));
        assert_eq!(fence.claim("n1", 1, &voters, 1000), Err("stale_epoch"));
    }

    #[test]
    fn quorum_claim_requires_leader_membership_and_possible_voter_set() {
        // A leader outside the voter set must not claim on other
        // members' votes: env config naming only other peers as voters
        // (cluster_size=1 included) previously let the local node
        // commit receipts as a leader nobody voted for.
        let mut fence = QuorumFence::new(1, 30_000).unwrap();
        assert_eq!(
            fence.claim("local", 1, &["other".to_owned()], 0),
            Err("leader_not_voter")
        );
        assert_eq!(fence.check_write("local", 1, 0), Err("no_leader"));
        // More distinct voters than the cluster has is impossible
        // input (unconfigured/double-counted peers), not a quorum.
        let mut fence = QuorumFence::new(3, 30_000).unwrap();
        let voters: Vec<String> = ["n1", "n2", "n3", "n4"].iter().map(|s| s.to_string()).collect();
        assert_eq!(fence.claim("n1", 1, &voters, 0), Err("invalid_voter_set"));
        assert_eq!(fence.check_write("n1", 1, 0), Err("no_leader"));
        // The gate surface fails closed the same way at construction.
        assert_eq!(
            ConvergenceGate::new("local".into(), 1, 1, vec!["other".into()], 0).map(|_| ()),
            Err("leader_not_voter")
        );
    }

    #[test]
    fn gate_admits_verified_receipt_and_fails_closed_without_quorum() {
        // Multi-node cluster, minority voters: construction fails closed.
        assert_eq!(
            ConvergenceGate::new("n1".into(), 3, 1, vec!["n1".into()], 0).map(|_| ()),
            Err("no_quorum")
        );
        let mut gate =
            ConvergenceGate::new("n1".into(), 1, 1, vec!["n1".into()], 1_000_000).unwrap();
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m1", &fingerprint('b'), 1000, 1000),
            Ok(SyncOutcome::New)
        );
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m1", &fingerprint('b'), 1000, 1000),
            Ok(SyncOutcome::Duplicate)
        );
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m1", &fingerprint('c'), 1000, 1000),
            Err("receipt_equivocation")
        );
        // Future-skewed verified stamp is rejected by the HLC bound.
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m2", &fingerprint('b'), 2000, 1000),
            Err("remote_clock_skew_exceeded")
        );
        // Lease expiry fences commits until renewed.
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m3", &fingerprint('b'), 1061, 1061),
            Err("lease_expired")
        );
        gate.renew(1_061_000).unwrap();
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m3", &fingerprint('b'), 1061, 1061),
            Ok(SyncOutcome::New)
        );
    }

    #[test]
    fn anti_entropy_reconcile_requests_missing_and_poisons_equivocation() {
        let mut local = ReceiptSyncGuard::new(16);
        local.record("peer-a", "m1", &fingerprint('a')).unwrap();
        local.record("peer-a", "m2", &fingerprint('b')).unwrap();
        // Remote side of a healed partition: m1 identical, m2 forked,
        // m3 only remote.
        let remote = vec![
            ("peer-a".to_owned(), "m1".to_owned(), fingerprint('a')),
            ("peer-a".to_owned(), "m2".to_owned(), fingerprint('c')),
            ("peer-a".to_owned(), "m3".to_owned(), fingerprint('d')),
        ];
        let plan = local.reconcile_page(&remote).unwrap();
        assert_eq!(plan.already_have, 1);
        assert_eq!(plan.request_missing, vec![("peer-a".to_owned(), "m3".to_owned())]);
        assert_eq!(plan.equivocated, vec![("peer-a".to_owned(), "m2".to_owned())]);
        // Neither fork of m2 can ever commit now, and it is not offered
        // in digest pages.
        assert_eq!(local.record("peer-a", "m2", &fingerprint('b')), Err("receipt_equivocation"));
        let page = local.digest_page(0, 100);
        assert_eq!(page, vec![("peer-a".to_owned(), "m1".to_owned(), fingerprint('a'))]);
        // Malformed or oversized pages fail closed with no state change.
        let bad = vec![("peer-a".to_owned(), "m9".to_owned(), "not-hex".to_owned())];
        assert_eq!(local.reconcile_page(&bad), Err("invalid_envelope_digest"));
        let huge: Vec<_> = (0..=MAX_SYNC_PAGE)
            .map(|i| ("peer-a".to_owned(), format!("x{i}"), fingerprint('a')))
            .collect();
        assert_eq!(local.reconcile_page(&huge), Err("sync_page_too_large"));
        assert_eq!(local.len(), 2);
    }

    #[test]
    fn reconcile_poisons_intra_page_equivocation() {
        // Same key, two digests inside ONE page: the fork must not hide
        // behind the first entry. Locally missing key is poisoned and
        // never requested; locally held key is poisoned too.
        let mut local = ReceiptSyncGuard::new(16);
        local.record("peer-a", "held", &fingerprint('a')).unwrap();
        let remote = vec![
            ("peer-a".to_owned(), "missing".to_owned(), fingerprint('b')),
            ("peer-a".to_owned(), "missing".to_owned(), fingerprint('c')),
            ("peer-a".to_owned(), "held".to_owned(), fingerprint('a')),
            ("peer-a".to_owned(), "held".to_owned(), fingerprint('d')),
            // Exact repeat is still just a duplicate.
            ("peer-a".to_owned(), "other".to_owned(), fingerprint('e')),
            ("peer-a".to_owned(), "other".to_owned(), fingerprint('e')),
        ];
        let plan = local.reconcile_page(&remote).unwrap();
        assert_eq!(plan.request_missing, vec![("peer-a".to_owned(), "other".to_owned())]);
        assert_eq!(
            plan.equivocated,
            vec![
                ("peer-a".to_owned(), "held".to_owned()),
                ("peer-a".to_owned(), "missing".to_owned()),
            ]
        );
        assert_eq!(local.record("peer-a", "missing", &fingerprint('b')), Err("receipt_equivocation"));
        assert_eq!(local.record("peer-a", "held", &fingerprint('a')), Err("receipt_equivocation"));
        assert!(local.digest_page(0, 100).is_empty());
    }

    #[test]
    fn reconcile_equivocation_poisoning_is_bounded_and_atomic() {
        // Capacity 2: two invented forked keys fill the poison budget.
        let mut local = ReceiptSyncGuard::new(2);
        let fork = |id: &str| {
            vec![
                ("peer-a".to_owned(), id.to_owned(), fingerprint('a')),
                ("peer-a".to_owned(), id.to_owned(), fingerprint('b')),
            ]
        };
        assert_eq!(local.reconcile_page(&fork("x1")).unwrap().equivocated.len(), 1);
        assert_eq!(local.reconcile_page(&fork("x2")).unwrap().equivocated.len(), 1);
        // A third poison would exceed capacity: the page fails closed
        // atomically -- x3 is neither poisoned nor requested, and a
        // later verified copy of x3 still records normally.
        assert_eq!(local.reconcile_page(&fork("x3")), Err("sync_log_full"));
        assert_eq!(
            local.record("peer-a", "x3", &fingerprint('a')),
            Ok(SyncOutcome::New)
        );
        // Already-poisoned keys stay poisoned and re-reporting them
        // needs no new budget.
        assert_eq!(local.record("peer-a", "x1", &fingerprint('a')), Err("receipt_equivocation"));
        assert_eq!(local.reconcile_page(&fork("x1")).unwrap().equivocated.len(), 1);
    }

    #[test]
    fn partitioned_minority_leader_stops_renewing_and_heals() {
        let voters: Vec<String> = ["n1", "n2", "n3", "n4", "n5"].iter().map(|s| s.to_string()).collect();
        let mut gate = ConvergenceGate::new("n1".into(), 5, 1, voters.clone(), 0).unwrap();
        // Majority reachable: renews.
        gate.renew_with_reachability(10_000, &voters[..3]).unwrap();
        // Partition: only n1+n2 reachable. Grace renews, then fenced.
        gate.renew_with_reachability(20_000, &voters[..2]).unwrap();
        assert_eq!(
            gate.renew_with_reachability(35_000, &voters[..2]),
            Err("partition_minority_fenced")
        );
        // Non-voters/duplicates cannot fake a majority.
        let mut inflated = voters[..2].to_vec();
        inflated.extend(["n1".into(), "stranger".into(), "stranger2".into()]);
        assert_eq!(
            gate.renew_with_reachability(36_000, &inflated),
            Err("partition_minority_fenced")
        );
        // Lease (last renewed at 20s, 60s lease) expires: commits fail.
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m1", &fingerprint('b'), 81, 81),
            Err("lease_expired")
        );
        // Heal: majority reachable again, renewal and commits resume.
        gate.renew_with_reachability(90_000, &voters[..4]).unwrap();
        assert_eq!(
            gate.admit_verified_receipt("peer-a", &fingerprint('a'), "m1", &fingerprint('b'), 90, 90),
            Ok(SyncOutcome::New)
        );
    }
}
