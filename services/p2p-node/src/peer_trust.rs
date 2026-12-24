//! Process-local authenticated peer trust, reputation, and quarantine.
//!
//! Observations are events this process has already authenticated: a verified
//! delivery receipt, a receipt timeout, a disconnect, a malformed or replayed
//! message, a verified key-epoch change, or an authority-signed revocation.
//! Caller-supplied metric snapshots are refused. Quarantine can deny admission.
//! It cannot grant admission, override an allowlist miss, or override revocation.
//!
//! Scores and quarantine are not multi-host measurements and do not authorize
//! live trading. Signed revocation remains the durable ban. Score quarantine
//! decays toward neutral and is not a substitute for that ban.

use libp2p::PeerId;
use serde::{Deserialize, Serialize};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    fs::{self, OpenOptions},
    io::{Read, Write},
    path::{Path, PathBuf},
};

pub const SCHEMA: &str = "osiris.peer_trust_quarantine.v1";
pub const SCORE_MIN: i32 = 0;
pub const SCORE_MAX: i32 = 1000;
pub const SCORE_NEUTRAL: i32 = 500;
pub const QUARANTINE_AT: i32 = 200;
pub const RELEASE_AT: i32 = 400;
pub const MAX_TRACKED_PEERS: usize = 256;
pub const DECAY_STEP: i32 = 10;
pub const MIN_QUARANTINE_TICKS: u64 = 3;
pub const RECEIPT_CREDIT: i32 = 2;
pub const TIMEOUT_PENALTY: i32 = 20;
pub const DISCONNECT_PENALTY: i32 = 8;
pub const MALFORMED_PENALTY: i32 = 40;
pub const REPLAY_PENALTY: i32 = 60;
const RECENT_MESSAGE_IDS: usize = 64;
const MAX_STORE_BYTES: u64 = 1024 * 1024;
const MAX_MESSAGE_ID_LEN: usize = 128;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrustEffect {
    Unchanged,
    Quarantined,
    Released,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum QuarantineReason {
    ScoreThreshold,
    EpochRollback,
    SignedRevocation,
    Operator,
    Equivocation,
    IdentityRebind,
}

impl QuarantineReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ScoreThreshold => "score_threshold",
            Self::EpochRollback => "epoch_rollback",
            Self::SignedRevocation => "signed_revocation",
            Self::Operator => "operator",
            Self::Equivocation => "equivocation",
            Self::IdentityRebind => "identity_rebind",
        }
    }

    fn sticky(self) -> bool {
        !matches!(self, Self::ScoreThreshold)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrustError {
    InvalidMessageId,
    InvalidEpoch,
    InvalidSequence,
    PeerCapacity,
    UnauthenticatedMetrics,
    OversizedSnapshot,
    Persist(&'static str),
    CorruptStore,
}

impl std::fmt::Display for TrustError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidMessageId => write!(f, "peer_trust_message_id_invalid"),
            Self::InvalidEpoch => write!(f, "peer_trust_epoch_invalid"),
            Self::InvalidSequence => write!(f, "peer_trust_sequence_invalid"),
            Self::PeerCapacity => write!(f, "peer_trust_capacity_exceeded"),
            Self::UnauthenticatedMetrics => write!(f, "peer_trust_unauthenticated_metrics"),
            Self::OversizedSnapshot => write!(f, "peer_trust_snapshot_too_large"),
            Self::Persist(reason) => write!(f, "peer_trust_persist_failed:{reason}"),
            Self::CorruptStore => write!(f, "peer_trust_store_corrupt"),
        }
    }
}

impl std::error::Error for TrustError {}

#[derive(Clone, Debug)]
struct PeerRecord {
    score: i32,
    quarantined: bool,
    reason: Option<QuarantineReason>,
    sticky: bool,
    quarantined_at: u64,
    last_epoch: u64,
    rejected_epoch: u64,
    revocation_sequence: u64,
}

impl PeerRecord {
    fn neutral() -> Self {
        Self {
            score: SCORE_NEUTRAL,
            quarantined: false,
            reason: None,
            sticky: false,
            quarantined_at: 0,
            last_epoch: 0,
            rejected_epoch: 0,
            revocation_sequence: 0,
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct QuarantineFile {
    schema: String,
    records: Vec<QuarantineRecord>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct QuarantineRecord {
    peer_id: String,
    reason: QuarantineReason,
    sticky: bool,
    last_epoch: u64,
    rejected_epoch: u64,
    revocation_sequence: u64,
}

#[derive(Debug, Serialize, PartialEq, Eq)]
pub struct TrustReport {
    pub schema: &'static str,
    pub scope: &'static str,
    pub multi_host_measured: bool,
    pub live_trading_authorized: bool,
    pub automatic_routing_enabled: bool,
    pub authenticated_observations_only: bool,
    pub quarantined: Vec<String>,
}

/// In-memory reputation with optional durable quarantine tombstones.
///
/// Positive scores are not persisted. A restart forgets credit and reloads
/// only quarantines, at score zero. That is fail-closed.
pub struct PeerTrust {
    path: Option<PathBuf>,
    tick: u64,
    peers: HashMap<PeerId, PeerRecord>,
    recent_messages: HashMap<PeerId, VecDeque<String>>,
}

impl PeerTrust {
    pub fn open(path: Option<PathBuf>) -> Result<Self, TrustError> {
        let mut trust = Self {
            path,
            tick: 0,
            peers: HashMap::new(),
            recent_messages: HashMap::new(),
        };
        if let Some(path) = trust.path.clone() {
            trust.load(&path)?;
        }
        Ok(trust)
    }

    pub fn score(&self, peer: &PeerId) -> i32 {
        self.peers.get(peer).map(|record| record.score).unwrap_or(SCORE_NEUTRAL)
    }

    pub fn is_quarantined(&self, peer: &PeerId) -> bool {
        self.peers.get(peer).is_some_and(|record| record.quarantined)
    }

    pub fn reason(&self, peer: &PeerId) -> Option<QuarantineReason> {
        self.peers.get(peer).and_then(|record| record.reason)
    }

    pub fn last_epoch(&self, peer: &PeerId) -> u64 {
        self.peers.get(peer).map(|record| record.last_epoch).unwrap_or(0)
    }

    /// Quarantine never creates admission. An unknown peer stays on the
    /// caller's allow/revoke decision.
    pub fn admits(&self, peer: &PeerId, policy_allows: bool) -> bool {
        policy_allows && !self.is_quarantined(peer)
    }

    pub fn quarantined_peers(&self) -> HashSet<PeerId> {
        self.peers.iter().filter(|(_, record)| record.quarantined).map(|(peer, _)| *peer).collect()
    }

    pub fn report(&self) -> TrustReport {
        let mut quarantined: Vec<String> = self.quarantined_peers().iter().map(|peer| peer.to_string()).collect();
        quarantined.sort();
        TrustReport {
            schema: "osiris.peer_trust.report.v1",
            scope: "process-local",
            multi_host_measured: false,
            live_trading_authorized: false,
            automatic_routing_enabled: false,
            authenticated_observations_only: true,
            quarantined,
        }
    }

    /// Advisory or self-reported metric documents are not observations.
    pub fn reject_unauthenticated_snapshot(&self, bytes: &[u8]) -> Result<(), TrustError> {
        if bytes.len() > 65_536 {
            return Err(TrustError::OversizedSnapshot);
        }
        Err(TrustError::UnauthenticatedMetrics)
    }

    pub fn note_verified_receipt(&mut self, peer: PeerId, message_id: &str) -> Result<TrustEffect, TrustError> {
        self.note_message_outcome(peer, message_id, RECEIPT_CREDIT)
    }

    pub fn note_receipt_timeout(&mut self, peer: PeerId, message_id: &str) -> Result<TrustEffect, TrustError> {
        self.note_message_outcome(peer, message_id, -TIMEOUT_PENALTY)
    }

    pub fn note_disconnect(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        self.apply_delta(peer, -DISCONNECT_PENALTY)
    }

    pub fn note_malformed(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        self.apply_delta(peer, -MALFORMED_PENALTY)
    }

    pub fn note_replay(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        self.apply_delta(peer, -REPLAY_PENALTY)
    }

    /// Record a binding this process has already verified and stored.
    /// A higher epoch is not a trust grant. It can clear a sticky rollback
    /// reason only; the score stays where the rollback left it.
    pub fn note_verified_epoch(&mut self, peer: PeerId, epoch: u64) -> Result<TrustEffect, TrustError> {
        if epoch == 0 {
            return Err(TrustError::InvalidEpoch);
        }
        let mut updated = self.current(peer)?;
        if updated.last_epoch > 0 && epoch < updated.last_epoch {
            return self.note_epoch_rollback(peer, epoch, updated.last_epoch);
        }
        if epoch == updated.last_epoch {
            return Ok(TrustEffect::Unchanged);
        }
        updated.last_epoch = epoch;
        if updated.reason == Some(QuarantineReason::EpochRollback) && epoch > updated.rejected_epoch {
            updated.sticky = false;
            if updated.score <= QUARANTINE_AT {
                updated.reason = Some(QuarantineReason::ScoreThreshold);
                updated.quarantined = true;
            } else {
                updated.reason = None;
                updated.quarantined = false;
            }
        }
        self.commit(peer, updated)
    }

    pub fn note_epoch_rollback(
        &mut self,
        peer: PeerId,
        claimed_epoch: u64,
        minimum_epoch: u64,
    ) -> Result<TrustEffect, TrustError> {
        if claimed_epoch == 0 || minimum_epoch == 0 || claimed_epoch >= minimum_epoch {
            return Err(TrustError::InvalidEpoch);
        }
        let mut updated = self.current(peer)?;
        updated.score = SCORE_MIN;
        updated.rejected_epoch = updated.rejected_epoch.max(claimed_epoch);
        updated.last_epoch = updated.last_epoch.max(minimum_epoch);
        updated.quarantined = true;
        updated.sticky = true;
        updated.reason = Some(QuarantineReason::EpochRollback);
        if updated.quarantined_at == 0 {
            updated.quarantined_at = self.tick;
        }
        self.commit(peer, updated)
    }

    pub fn note_signed_revocation(&mut self, peer: PeerId, sequence: u64) -> Result<TrustEffect, TrustError> {
        if sequence == 0 {
            return Err(TrustError::InvalidSequence);
        }
        let mut updated = self.current(peer)?;
        if sequence <= updated.revocation_sequence {
            return Ok(TrustEffect::Unchanged);
        }
        updated.revocation_sequence = sequence;
        updated.score = SCORE_MIN;
        updated.quarantined = true;
        updated.sticky = true;
        updated.reason = Some(QuarantineReason::SignedRevocation);
        if updated.quarantined_at == 0 {
            updated.quarantined_at = self.tick;
        }
        self.commit(peer, updated)
    }

    /// Local operator tombstone. There is no network message that calls this.
    pub fn note_operator_quarantine(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        let mut updated = self.current(peer)?;
        updated.score = SCORE_MIN;
        updated.quarantined = true;
        updated.sticky = true;
        updated.reason = Some(QuarantineReason::Operator);
        if updated.quarantined_at == 0 {
            updated.quarantined_at = self.tick;
        }
        self.commit(peer, updated)
    }

    /// Signature-verified equivocation (#397): the same receipt key with
    /// two different envelope digests. Severe and sticky, mirroring the
    /// Python PeerTrust rule that equivocation never auto-expires.
    pub fn note_equivocation(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        self.note_sticky(peer, QuarantineReason::Equivocation)
    }

    /// Signature-verified identity rebind (#398): a peer id presented a
    /// different identity key than the one already bound. Severe/sticky.
    pub fn note_identity_rebind(&mut self, peer: PeerId) -> Result<TrustEffect, TrustError> {
        self.note_sticky(peer, QuarantineReason::IdentityRebind)
    }

    fn note_sticky(
        &mut self,
        peer: PeerId,
        reason: QuarantineReason,
    ) -> Result<TrustEffect, TrustError> {
        let mut updated = self.current(peer)?;
        updated.score = SCORE_MIN;
        updated.quarantined = true;
        updated.sticky = true;
        updated.reason = Some(reason);
        if updated.quarantined_at == 0 {
            updated.quarantined_at = self.tick;
        }
        self.commit(peer, updated)
    }

    pub fn decay_tick(&mut self) -> Result<Vec<(PeerId, TrustEffect)>, TrustError> {
        self.tick = self.tick.saturating_add(1);
        let tick = self.tick;
        let mut candidate = self.peers.clone();
        let mut effects = Vec::new();
        for (peer, record) in candidate.iter_mut() {
            if record.sticky || (!record.quarantined && record.score == SCORE_NEUTRAL && record.reason.is_none()) {
                continue;
            }
            if record.score < SCORE_NEUTRAL {
                record.score = (record.score + DECAY_STEP).min(SCORE_NEUTRAL);
            } else if record.score > SCORE_NEUTRAL {
                record.score = (record.score - DECAY_STEP).max(SCORE_NEUTRAL);
            }
            if record.quarantined {
                let held = tick.saturating_sub(record.quarantined_at);
                if record.score >= RELEASE_AT && held >= MIN_QUARANTINE_TICKS {
                    record.quarantined = false;
                    record.reason = None;
                    effects.push((*peer, TrustEffect::Released));
                }
            } else if record.score <= QUARANTINE_AT {
                record.quarantined = true;
                record.sticky = false;
                record.reason = Some(QuarantineReason::ScoreThreshold);
                record.quarantined_at = tick;
                effects.push((*peer, TrustEffect::Quarantined));
            }
        }
        if quarantine_view(&self.peers) != quarantine_view(&candidate) {
            self.persist_map(&candidate)?;
        }
        self.peers = candidate;
        Ok(effects)
    }

    fn note_message_outcome(&mut self, peer: PeerId, message_id: &str, delta: i32) -> Result<TrustEffect, TrustError> {
        validate_message_id(message_id)?;
        if self.recent_messages.get(&peer).is_some_and(|ids| ids.iter().any(|id| id == message_id)) {
            return Ok(TrustEffect::Unchanged);
        }
        let effect = self.apply_delta(peer, delta)?;
        let queue = self.recent_messages.entry(peer).or_default();
        if queue.len() == RECENT_MESSAGE_IDS {
            queue.pop_front();
        }
        queue.push_back(message_id.to_owned());
        if self.recent_messages.len() > MAX_TRACKED_PEERS {
            let peers = &self.peers;
            self.recent_messages.retain(|tracked, _| peers.contains_key(tracked));
        }
        Ok(effect)
    }

    fn apply_delta(&mut self, peer: PeerId, delta: i32) -> Result<TrustEffect, TrustError> {
        let mut updated = self.current(peer)?;
        if updated.sticky {
            return Ok(TrustEffect::Unchanged);
        }
        updated.score = updated.score.saturating_add(delta).clamp(SCORE_MIN, SCORE_MAX);
        if !updated.quarantined && updated.score <= QUARANTINE_AT {
            updated.quarantined = true;
            updated.sticky = false;
            updated.reason = Some(QuarantineReason::ScoreThreshold);
            updated.quarantined_at = self.tick;
        }
        self.commit(peer, updated)
    }

    fn current(&mut self, peer: PeerId) -> Result<PeerRecord, TrustError> {
        if let Some(record) = self.peers.get(&peer) {
            return Ok(record.clone());
        }
        if self.peers.len() >= MAX_TRACKED_PEERS {
            // Capacity must not become a Sybil off-switch for quarantine:
            // a flood of distinct peers that merely connected and
            // disconnected would otherwise fill the table with neutral
            // records and every later malformed/replay observation would
            // fail with PeerCapacity instead of quarantining. Evict a
            // non-quarantined record (preferring one carrying no epoch
            // or revocation state); quarantined records are never
            // evicted, so a table full of quarantines still fails closed.
            let evictable = self.peers.iter()
                .filter(|(_, record)| !record.quarantined && !record.sticky)
                .min_by_key(|(_, record)| {
                    (record.last_epoch > 0
                        || record.rejected_epoch > 0
                        || record.revocation_sequence > 0) as u8
                })
                .map(|(tracked, _)| *tracked);
            match evictable {
                Some(tracked) => {
                    self.peers.remove(&tracked);
                    self.recent_messages.remove(&tracked);
                }
                None => return Err(TrustError::PeerCapacity),
            }
        }
        Ok(PeerRecord::neutral())
    }

    fn persisted(record: &PeerRecord) -> Option<(QuarantineReason, bool, u64, u64, u64)> {
        record.quarantined.then_some((
            record.reason.unwrap_or(QuarantineReason::ScoreThreshold),
            record.sticky,
            record.last_epoch,
            record.rejected_epoch,
            record.revocation_sequence,
        ))
    }

    fn commit(&mut self, peer: PeerId, updated: PeerRecord) -> Result<TrustEffect, TrustError> {
        let previous = self.peers.get(&peer);
        let was = previous.is_some_and(|record| record.quarantined);
        let now = updated.quarantined;
        let durable_changed = previous.and_then(Self::persisted) != Self::persisted(&updated);
        let effect = if !was && now {
            TrustEffect::Quarantined
        } else if was && !now {
            TrustEffect::Released
        } else {
            TrustEffect::Unchanged
        };
        if self.path.is_some() && durable_changed {
            let mut candidate = self.peers.clone();
            candidate.insert(peer, updated);
            self.persist_map(&candidate)?;
            self.peers = candidate;
        } else {
            self.peers.insert(peer, updated);
        }
        Ok(effect)
    }

    fn load(&mut self, path: &Path) -> Result<(), TrustError> {
        if !path.exists() {
            return Ok(());
        }
        let metadata = fs::metadata(path).map_err(|_| TrustError::CorruptStore)?;
        if !metadata.is_file() || metadata.len() == 0 || metadata.len() > MAX_STORE_BYTES {
            return Err(TrustError::CorruptStore);
        }
        // Bounded read, not fs::read: the metadata length check above
        // is not atomic with the read, so a file swapped/grown in
        // between must not allocate past the store cap.
        let mut bytes = Vec::new();
        fs::File::open(path)
            .and_then(|file| file.take(MAX_STORE_BYTES + 1).read_to_end(&mut bytes))
            .map_err(|_| TrustError::CorruptStore)?;
        if bytes.is_empty() || bytes.len() as u64 > MAX_STORE_BYTES {
            return Err(TrustError::CorruptStore);
        }
        let parsed: QuarantineFile = serde_json::from_slice(&bytes).map_err(|_| TrustError::CorruptStore)?;
        if parsed.schema != SCHEMA || parsed.records.len() > MAX_TRACKED_PEERS {
            return Err(TrustError::CorruptStore);
        }
        let mut seen = HashSet::new();
        for record in parsed.records {
            if record.sticky != record.reason.sticky() || !seen.insert(record.peer_id.clone()) {
                return Err(TrustError::CorruptStore);
            }
            let peer = record.peer_id.parse::<PeerId>().map_err(|_| TrustError::CorruptStore)?;
            if peer.to_string() != record.peer_id {
                return Err(TrustError::CorruptStore);
            }
            match record.reason {
                QuarantineReason::ScoreThreshold => {
                    if record.rejected_epoch != 0 || record.revocation_sequence != 0 || record.last_epoch != 0 {
                        return Err(TrustError::CorruptStore);
                    }
                }
                QuarantineReason::EpochRollback => {
                    if record.rejected_epoch == 0 || record.last_epoch <= record.rejected_epoch {
                        return Err(TrustError::CorruptStore);
                    }
                }
                QuarantineReason::SignedRevocation => {
                    if record.revocation_sequence == 0 {
                        return Err(TrustError::CorruptStore);
                    }
                }
                QuarantineReason::Operator => {}
                QuarantineReason::Equivocation => {}
                QuarantineReason::IdentityRebind => {}
            }
            self.peers.insert(peer, PeerRecord {
                score: SCORE_MIN,
                quarantined: true,
                reason: Some(record.reason),
                sticky: record.sticky,
                quarantined_at: 0,
                last_epoch: record.last_epoch,
                rejected_epoch: record.rejected_epoch,
                revocation_sequence: record.revocation_sequence,
            });
        }
        Ok(())
    }

    fn persist_map(&self, peers: &HashMap<PeerId, PeerRecord>) -> Result<(), TrustError> {
        let Some(path) = &self.path else { return Ok(()) };
        let mut records: Vec<QuarantineRecord> = peers.iter().filter(|(_, record)| record.quarantined).map(|(peer, record)| {
            QuarantineRecord {
                peer_id: peer.to_string(),
                reason: record.reason.unwrap_or(QuarantineReason::ScoreThreshold),
                sticky: record.sticky,
                last_epoch: record.last_epoch,
                rejected_epoch: record.rejected_epoch,
                revocation_sequence: record.revocation_sequence,
            }
        }).collect();
        if records.iter().any(|record| record.sticky != record.reason.sticky()) {
            return Err(TrustError::CorruptStore);
        }
        records.sort_by(|left, right| left.peer_id.cmp(&right.peer_id));
        let body = serde_json::to_vec_pretty(&QuarantineFile { schema: SCHEMA.to_owned(), records })
            .map_err(|_| TrustError::Persist("encode"))?;
        if body.len() as u64 > MAX_STORE_BYTES {
            return Err(TrustError::Persist("oversize"));
        }
        // Unique create_new temp: a predictable name with truncate
        // would follow a pre-planted symlink and overwrite its target.
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|duration| duration.as_nanos())
            .unwrap_or_default();
        let tmp = path.with_extension(format!("tmp-{}-{nonce}", std::process::id()));
        let write_result = (|| -> Result<(), TrustError> {
            let mut options = OpenOptions::new();
            options.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            let mut out = options.open(&tmp).map_err(|_| TrustError::Persist("open_tmp"))?;
            out.write_all(&body).map_err(|_| TrustError::Persist("write"))?;
            out.sync_all().map_err(|_| TrustError::Persist("sync"))?;
            drop(out);
            fs::rename(&tmp, path).map_err(|_| TrustError::Persist("rename"))
        })();
        if write_result.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        write_result
    }
}

fn validate_message_id(message_id: &str) -> Result<(), TrustError> {
    if message_id.is_empty() || message_id.len() > MAX_MESSAGE_ID_LEN
        || !message_id.bytes().all(|byte| (0x21..=0x7e).contains(&byte))
    {
        return Err(TrustError::InvalidMessageId);
    }
    Ok(())
}

fn quarantine_view(peers: &HashMap<PeerId, PeerRecord>) -> Vec<(String, Option<QuarantineReason>, bool, u64, u64, u64)> {
    let mut view: Vec<_> = peers.iter().filter(|(_, record)| record.quarantined).map(|(peer, record)| {
        (peer.to_string(), record.reason, record.sticky, record.last_epoch, record.rejected_epoch, record.revocation_sequence)
    }).collect();
    view.sort();
    view
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::peer_auth::is_peer_allowed;

    fn fresh_peer() -> PeerId {
        PeerId::random()
    }

    #[test]
    fn unknown_peer_keeps_the_caller_policy_and_report_stays_local() {
        let trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        assert!(trust.admits(&peer, true));
        assert!(!trust.admits(&peer, false));
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL);
        let report = trust.report();
        assert!(!report.multi_host_measured);
        assert!(!report.live_trading_authorized);
        assert!(!report.automatic_routing_enabled);
        assert_eq!(report.scope, "process-local");
    }

    #[test]
    fn verified_receipt_credits_once_and_shares_the_timeout_slot() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        assert_eq!(trust.note_verified_receipt(peer, "msg-1").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL + RECEIPT_CREDIT);
        assert_eq!(trust.note_verified_receipt(peer, "msg-1").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL + RECEIPT_CREDIT);
        assert_eq!(trust.note_receipt_timeout(peer, "msg-1").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL + RECEIPT_CREDIT);

        let other = fresh_peer();
        assert_eq!(trust.note_receipt_timeout(other, "msg-9").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.note_verified_receipt(other, "msg-9").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&other), SCORE_NEUTRAL - TIMEOUT_PENALTY);
    }

    #[test]
    fn equivocation_and_identity_rebind_quarantine_sticky() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        assert_eq!(trust.note_equivocation(peer).unwrap(), TrustEffect::Quarantined);
        assert_eq!(trust.reason(&peer), Some(QuarantineReason::Equivocation));
        assert!(!trust.admits(&peer, true));
        for _ in 0..10 {
            trust.decay_tick().unwrap();
        }
        assert!(trust.is_quarantined(&peer), "severe quarantine never auto-expires");

        let other = fresh_peer();
        assert_eq!(
            trust.note_identity_rebind(other).unwrap(),
            TrustEffect::Quarantined
        );
        assert_eq!(trust.reason(&other), Some(QuarantineReason::IdentityRebind));
    }

    #[test]
    fn sybil_disconnect_flood_cannot_disable_quarantine_for_new_peers() {
        let mut trust = PeerTrust::open(None).unwrap();
        for _ in 0..MAX_TRACKED_PEERS {
            trust.note_disconnect(fresh_peer()).unwrap();
        }
        assert_eq!(trust.peers.len(), MAX_TRACKED_PEERS);
        let attacker = fresh_peer();
        for _ in 0..8 {
            trust.note_malformed(attacker).unwrap();
        }
        assert!(trust.is_quarantined(&attacker));
        assert!(trust.peers.len() <= MAX_TRACKED_PEERS);
    }

    #[test]
    fn quarantined_records_are_never_evicted_to_make_room() {
        let mut trust = PeerTrust::open(None).unwrap();
        let mut quarantined = Vec::new();
        for _ in 0..MAX_TRACKED_PEERS {
            let peer = fresh_peer();
            trust.note_operator_quarantine(peer).unwrap();
            quarantined.push(peer);
        }
        assert_eq!(
            trust.note_malformed(fresh_peer()),
            Err(TrustError::PeerCapacity)
        );
        assert!(quarantined.iter().all(|peer| trust.is_quarantined(peer)));
    }

    #[test]
    fn malformed_and_replay_quarantine_without_crossing_the_score_bounds() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        for _ in 0..7 {
            assert_eq!(trust.note_malformed(peer).unwrap(), TrustEffect::Unchanged);
        }
        assert!(!trust.is_quarantined(&peer));
        assert_eq!(trust.note_malformed(peer).unwrap(), TrustEffect::Quarantined);
        assert!(trust.is_quarantined(&peer));
        assert_eq!(trust.reason(&peer), Some(QuarantineReason::ScoreThreshold));
        assert!(!trust.admits(&peer, true));
        for _ in 0..20 {
            assert_eq!(trust.note_malformed(peer).unwrap(), TrustEffect::Unchanged);
        }
        assert_eq!(trust.score(&peer), SCORE_MIN);

        let replayed = fresh_peer();
        for _ in 0..4 {
            assert_eq!(trust.note_replay(replayed).unwrap(), TrustEffect::Unchanged);
        }
        assert_eq!(trust.note_replay(replayed).unwrap(), TrustEffect::Quarantined);
        assert_eq!(trust.score(&replayed), SCORE_NEUTRAL - 5 * REPLAY_PENALTY);
    }

    #[test]
    fn decay_releases_score_quarantine_only_after_the_hold_and_not_sticky_bans() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        for _ in 0..8 {
            trust.note_malformed(peer).unwrap();
        }
        assert!(trust.is_quarantined(&peer));
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL - 8 * MALFORMED_PENALTY);
        // 180 -> 400 is 22 decay steps. Release happens on that step, not before.
        for _ in 0..21 {
            trust.decay_tick().unwrap();
            assert!(trust.is_quarantined(&peer));
        }
        let effects = trust.decay_tick().unwrap();
        assert_eq!(effects, vec![(peer, TrustEffect::Released)]);
        assert!(trust.admits(&peer, true));
        assert_eq!(trust.score(&peer), RELEASE_AT);

        let banned = fresh_peer();
        trust.note_operator_quarantine(banned).unwrap();
        for _ in 0..50 {
            trust.decay_tick().unwrap();
        }
        assert!(trust.is_quarantined(&banned));
        assert_eq!(trust.reason(&banned), Some(QuarantineReason::Operator));
        assert_eq!(trust.score(&banned), SCORE_MIN);
    }

    #[test]
    fn revocation_and_allowlist_outrank_a_perfect_local_score() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        for index in 0..300 {
            trust.note_verified_receipt(peer, &format!("m{index}")).unwrap();
        }
        assert_eq!(trust.score(&peer), SCORE_MAX);
        let trusted = Some(HashSet::from([peer]));
        let mut revoked = None;
        assert!(trust.admits(&peer, is_peer_allowed(&peer, &trusted, &revoked)));
        trust.note_signed_revocation(peer, 1).unwrap();
        assert_eq!(trust.note_signed_revocation(peer, 1).unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.note_verified_receipt(peer, "after-ban").unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_MIN);
        revoked = Some(HashSet::from([peer]));
        assert!(!trust.admits(&peer, is_peer_allowed(&peer, &trusted, &revoked)));
        assert!(!trust.admits(&peer, true));
        for _ in 0..50 {
            trust.decay_tick().unwrap();
        }
        assert_eq!(trust.reason(&peer), Some(QuarantineReason::SignedRevocation));
    }

    #[test]
    fn key_rotation_does_not_raise_score_and_rollback_stays_quarantined() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        assert_eq!(trust.note_verified_epoch(peer, 1).unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL);
        assert_eq!(trust.note_verified_epoch(peer, 2).unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.score(&peer), SCORE_NEUTRAL);
        assert_eq!(trust.note_verified_epoch(peer, 2).unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.note_epoch_rollback(peer, 1, 2).unwrap(), TrustEffect::Quarantined);
        assert!(!trust.admits(&peer, true));
        assert_eq!(trust.note_verified_epoch(peer, 2).unwrap(), TrustEffect::Unchanged);
        assert!(trust.is_quarantined(&peer));
        assert_eq!(trust.reason(&peer), Some(QuarantineReason::EpochRollback));
        assert_eq!(trust.note_verified_epoch(peer, 3).unwrap(), TrustEffect::Unchanged);
        assert_eq!(trust.reason(&peer), Some(QuarantineReason::ScoreThreshold));
        assert!(!trust.admits(&peer, true));
        assert!(trust.note_epoch_rollback(peer, 3, 3).is_err());
        assert!(trust.note_verified_epoch(peer, 0).is_err());
    }

    #[test]
    fn unauthenticated_snapshot_and_bad_ids_do_not_move_score() {
        let mut trust = PeerTrust::open(None).unwrap();
        let peer = fresh_peer();
        trust.note_verified_receipt(peer, "ok").unwrap();
        let before = trust.score(&peer);
        let snapshot = br#"{"schema":"osiris.p2p_network_intelligence.v1","peers":[{"peer_id":"a","score":1000}]}"#;
        assert_eq!(trust.reject_unauthenticated_snapshot(snapshot), Err(TrustError::UnauthenticatedMetrics));
        assert_eq!(trust.score(&peer), before);
        assert!(trust.note_verified_receipt(peer, "").is_err());
        assert!(trust.note_verified_receipt(peer, "has space").is_err());
        assert!(trust.note_receipt_timeout(peer, &"x".repeat(129)).is_err());
        assert_eq!(trust.score(&peer), before);
    }

    #[test]
    fn capacity_rejects_a_new_peer_without_evicting_quarantine() {
        let mut trust = PeerTrust::open(None).unwrap();
        let mut first = None;
        for index in 0..MAX_TRACKED_PEERS {
            let peer = fresh_peer();
            if index == 0 {
                first = Some(peer);
                trust.note_operator_quarantine(peer).unwrap();
            } else {
                trust.note_disconnect(peer).unwrap();
            }
        }
        // A new peer evicts a neutral disconnect record instead of
        // being refused: capacity must not disable quarantine. The
        // quarantined record is never the eviction victim.
        let overflow = fresh_peer();
        assert_eq!(trust.note_malformed(overflow), Ok(TrustEffect::Unchanged));
        assert!(!trust.is_quarantined(&overflow));
        assert!(trust.is_quarantined(&first.unwrap()));
        assert!(trust.peers.len() <= MAX_TRACKED_PEERS);
    }

    #[test]
    fn quarantine_file_survives_restart_and_corrupt_files_fail_closed() {
        let path = std::env::temp_dir().join(format!(
            "osiris-peer-trust-{}-{}.json",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
        ));
        let peer = fresh_peer();
        {
            let mut trust = PeerTrust::open(Some(path.clone())).unwrap();
            assert_eq!(trust.note_epoch_rollback(peer, 1, 4).unwrap(), TrustEffect::Quarantined);
        }
        let restarted = PeerTrust::open(Some(path.clone())).unwrap();
        assert!(restarted.is_quarantined(&peer));
        assert_eq!(restarted.score(&peer), SCORE_MIN);
        assert_eq!(restarted.last_epoch(&peer), 4);
        assert_eq!(restarted.reason(&peer), Some(QuarantineReason::EpochRollback));
        assert!(!restarted.report().multi_host_measured);

        fs::write(&path, b"").unwrap();
        assert!(PeerTrust::open(Some(path.clone())).is_err());
        fs::write(&path, b"{\"schema\":\"osiris.peer_trust_quarantine.v1\",\"records\":[],\"extra\":1}").unwrap();
        assert!(PeerTrust::open(Some(path.clone())).is_err());
        let _ = fs::remove_file(&path);
    }
}
