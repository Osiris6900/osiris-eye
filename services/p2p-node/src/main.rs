//! Production code must fail closed with errors, never panic on
//! untrusted input: unwrap/expect are denied outside tests.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

mod rejection_log;
mod peer_auth;
mod peer_trust;
mod peer_key_store;
mod peer_cache;
mod announcement;
mod net_guard;

use osiris_p2p_node::revocation::{apply_synced_revocation, apply_synced_revocations, decode_sync_message_bytes, RevocationRegistry, RevocationSyncMessage, SignedRevocationRecord, SyncedRevocation};
use osiris_p2p_node::env_config::optional_env_path;
use osiris_p2p_node::identity_file::{read_private_file, write_new_private_file};
use rejection_log::RejectionLogThrottle;
use osiris_p2p_node::e2ee::{create_key_binding, decrypt_for_recipient, screen_encrypted_envelope, verify_key_binding, TransportKeyPair};
use osiris_p2p_node::observation::{parse_observation, ObservationEnvelope, MAX_OBSERVATION_BYTES};
use osiris_p2p_node::observation_policy;
use osiris_p2p_node::wire_decode::{decode_delivery_receipt, decode_encrypted_envelope, decode_key_binding, screen_key_binding_handshake};
use peer_auth::{deny_peer, is_peer_allowed, parse_revoked_peers, parse_trusted_peers, read_peer_setting, run_if_peer_allowed};
use peer_cache::{CachedPeer, PeerCache};
use peer_key_store::PeerKeyStore;
use osiris_p2p_node::delivery_receipt::{
    create_receipt, AdmissionPolicy, DeliveryReceipt, PendingReceipts, MAX_RECEIPT_BYTES, RECEIPT_TOPIC,
};
use osiris_p2p_node::metrics_publish::publish_snapshot;
use osiris_p2p_node::nat_traversal::acceptable_external_address;
use osiris_p2p_node::shadow_advisory::{decode_shadow_advisory, encode_shadow_advisory, AdvisoryDedup, AdvisoryPublishGate, SHADOW_ADVISORY_TOPIC};
use osiris_p2p_node::convergence::ConvergenceGate;
use osiris_p2p_node::receipt_sync::{
    decode_receipt_sync_message, encode_receipt_sync_message, ReceiptSyncMessage,
    RECEIPT_SYNC_PAGE_SIZE, RECEIPT_SYNC_TOPIC,
};
use osiris_p2p_node::partition::{
    NatRelayAction, NatStatus, NatStatusTracker, RelayReservationTracker,
};
use osiris_p2p_node::verified_receipt_bridge::VerifiedReceiptBridge;
use std::{collections::{HashMap, HashSet}, env, error::Error, fs::{self, OpenOptions}, io::{BufRead, BufReader as StdBufReader, Write}, net::SocketAddr, path::PathBuf, time::{Duration, Instant, SystemTime, UNIX_EPOCH}};

macro_rules! emit {
    ($($arg:tt)*) => {{
        println!($($arg)*);
        let _ = std::io::stdout().flush();
    }};
}

mod outbound_publish;

use osiris_p2p_node::outbound_queue::{OutboundQueue, MAX_QUEUE_AGE_SECONDS};

use futures::StreamExt;
use libp2p::{
    allow_block_list, autonat, connection_limits, dcutr, gossipsub, identify, identity, relay, upnp,
    core::{transport::OrTransport, upgrade, Transport},
    kad::{self, store::{MemoryStore, MemoryStoreConfig}},
    mdns, noise,
    swarm::{behaviour::toggle::Toggle, dial_opts::DialOpts, Config as SwarmConfig, NetworkBehaviour, SwarmEvent},
    tcp, yamux, Multiaddr, PeerId, StreamProtocol, Swarm,
};
use serde::Serialize;
use sha2::{Digest, Sha256};
use tokio::{io::{self, AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader}, net::{TcpListener, TcpStream}, sync::{mpsc, watch, Semaphore}};

const PROTOCOL_VERSION: &str = "/osiris-eye/p2p/1.0.0";
// Dedicated DHT protocol so OSIRIS peers form their own routing table and never
// mix with the public IPFS Kademlia network.
const DHT_PROTOCOL_NAME: &str = "/osiris-eye/kad/1.0.0";
const TOPIC_NAME: &str = "osiris/observations/1";
const REVOCATION_TOPIC_NAME: &str = "osiris/revocations/1";
const KEY_BINDING_TOPIC_NAME: &str = "osiris/e2ee/key-bindings/1";
const ENCRYPTED_TOPIC_NAME: &str = "osiris/e2ee/messages/1";
const REVOCATION_SYNC_PAGE_SIZE: usize = 128;
const MAX_PENDING_REVOCATION_REQUESTS: usize = 256;
const MAX_REVOCATION_RESPONDERS_PER_REQUEST: usize = 1024;
const REVOCATION_REQUEST_TTL: Duration = Duration::from_secs(120);

const MAX_REPLAY_CACHE_BYTES: u64 = 64 * 1024 * 1024;

/// A node-local, single-writer replay journal. Never prune IDs while their
/// messages could still be replayed. Concurrent writers must use separate paths.
#[derive(Debug)]
struct ReplayGuard {
    path: PathBuf,
    file: fs::File,
    expected_bytes: u64,
    seen: HashSet<String>,
}

impl ReplayGuard {
    fn open(path: PathBuf) -> Result<Self, Box<dyn Error>> {
        let mut options = OpenOptions::new();
        options.read(true).append(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let (file, created) = match options.open(&path) {
            Ok(file) => (file, true),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {
                if fs::symlink_metadata(&path)?.file_type().is_symlink() {
                    return Err("replay cache must not be a symbolic link".into());
                }
                (OpenOptions::new().read(true).append(true).open(&path)?, false)
            }
            Err(error) => return Err(error.into()),
        };
        let metadata = file.metadata()?;
        if !metadata.is_file() {
            return Err("replay cache must be a regular file".into());
        }
        // Check BEFORE parsing; an oversized sparse/corrupt file must not be
        // scanned or allocated into memory as attacker-controlled records.
        let expected_bytes = metadata.len();
        if expected_bytes > MAX_REPLAY_CACHE_BYTES {
            return Err("replay cache exceeds 64 MiB; archive it safely before restart".into());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(fs::Permissions::from_mode(0o600))?;
        }
        if created {
            file.sync_all()?;
            #[cfg(unix)]
            {
                let parent = path.parent().filter(|parent| !parent.as_os_str().is_empty())
                    .unwrap_or_else(|| std::path::Path::new("."));
                fs::File::open(parent)?.sync_all()?;
            }
        }
        let mut seen = HashSet::new();
        let mut reader = StdBufReader::new(file.try_clone()?);
        loop {
            // Maximum wire record: 20 timestamp digits + space + 64 hex + LF.
            // A bounded reader prevents a corrupt line from allocating 64 MiB.
            let mut entry = Vec::with_capacity(86);
            let count = std::io::Read::take(&mut reader, 87).read_until(b'\n', &mut entry)?;
            if count == 0 { break; }
            if count > 86 || entry.last() != Some(&b'\n') {
                return Err("corrupt replay cache entry length; refusing to start".into());
            }
            let line = std::str::from_utf8(&entry[..entry.len() - 1])?;
            let (timestamp, id) = line.split_once(' ')
                .ok_or("corrupt replay cache entry; refusing to start")?;
            if timestamp.is_empty() || !timestamp.bytes().all(|byte| byte.is_ascii_digit()) {
                return Err("corrupt replay cache timestamp; refusing to start".into());
            }
            timestamp.parse::<u64>()
                .map_err(|_| "corrupt replay cache timestamp; refusing to start")?;
            if id.len() != 64 || !id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                return Err("corrupt replay cache message ID; refusing to start".into());
            }
            seen.insert(id.to_ascii_lowercase());
        }
        let guard = Self { path, file, expected_bytes, seen };
        guard.check_storage()?;
        Ok(guard)
    }

    fn message_id(envelope: &ObservationEnvelope) -> Result<String, Box<dyn Error>> {
        let canonical = serde_json::to_vec(&(
            &envelope.schema, &envelope.instrument, &envelope.observed_at,
            &envelope.provider, &envelope.payload_sha256,
        ))?;
        Ok(format!("{:x}", Sha256::digest(canonical)))
    }

    /// Detect journal truncation, replacement, or a second writer. Never treat
    /// filesystem errors as an empty journal or keep accepting after corruption.
    fn check_storage(&self) -> Result<(), Box<dyn Error>> {
        let metadata = self.file.metadata()?;
        let path_metadata = fs::symlink_metadata(&self.path)?;
        if !path_metadata.is_file() || metadata.len() != self.expected_bytes
            || path_metadata.len() != self.expected_bytes {
            return Err("replay cache changed outside this writer; refusing new messages".into());
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            if metadata.dev() != path_metadata.dev() || metadata.ino() != path_metadata.ino() {
                return Err("replay cache file was replaced; refusing new messages".into());
            }
        }
        Ok(())
    }

    /// Persist before accepting. A crash after sync may reject a retry, never
    /// accept a duplicate. A failed or partial append poisons this writer until
    /// the operator repairs the journal; no IDs are evicted to recover capacity.
    fn record_digest_if_new(&mut self, id: String) -> Result<bool, Box<dyn Error>> {
        self.check_storage()?;
        if self.seen.contains(&id) { return Ok(false); }
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        let entry = format!("{timestamp} {id}\n");
        let next_bytes = self.expected_bytes.saturating_add(entry.len() as u64);
        if next_bytes > MAX_REPLAY_CACHE_BYTES {
            return Err("replay cache reached 64 MiB capacity; refusing new messages".into());
        }
        self.file.write_all(entry.as_bytes())?;
        self.file.sync_all()?;
        self.expected_bytes = next_bytes;
        self.seen.insert(id);
        Ok(true)
    }

    fn record_message_id_if_new(&mut self, message_id: &str) -> Result<bool, Box<dyn Error>> {
        if message_id.is_empty() || message_id.len() > 128
            || !message_id.bytes().all(|byte| byte.is_ascii_graphic()) {
            return Err("invalid replay message ID".into());
        }
        self.record_digest_if_new(format!("{:x}", Sha256::digest(message_id.as_bytes())))
    }

    fn record_if_new(&mut self, envelope: &ObservationEnvelope) -> Result<bool, Box<dyn Error>> {
        self.record_digest_if_new(Self::message_id(envelope)?)
    }
}

enum EncryptedObservationError {
    Invalid(&'static str),
    Replay,
    Storage(Box<dyn Error>),
}

fn admit_decrypted_observation(
    plaintext: &[u8], replay_key: &str, max_age: Option<u64>, replay_guard: &mut ReplayGuard,
) -> Result<ObservationEnvelope, EncryptedObservationError> {
    let observation = parse_observation(plaintext, max_age)
        .map_err(EncryptedObservationError::Invalid)?;
    match replay_guard.record_message_id_if_new(replay_key)
        .map_err(EncryptedObservationError::Storage)? {
        true => Ok(observation),
        false => Err(EncryptedObservationError::Replay),
    }
}


/// GossipSub configuration for the core node.
///
/// `validate_messages` is load-bearing: without it the mesh forwards
/// every signed frame before this process can reject it, so one peer's
/// garbage, replay, or unauthorized traffic is amplified by every
/// honest node. With it, each message is held until
/// `gossip_forwarding_disposition` reports Accept/Reject. (Calling the
/// `Config::validate_messages` getter and discarding the bool, as a
/// previous revision did, enables nothing.)
fn gossipsub_config() -> Result<gossipsub::Config, Box<dyn Error>> {
    Ok(gossipsub::ConfigBuilder::default()
        .heartbeat_interval(Duration::from_secs(1))
        // Bounded-degree meshes leave most subscribers of a large cohort
        // reliant on IHAVE/IWANT gossip. Three samples per heartbeat cannot
        // distribute control-plane bindings to ~100 peers within startup
        // deadlines; widen lazy gossip so re-announcements converge quickly.
        .gossip_lazy(25)
        .max_transmit_size(2 * 1024 * 1024)
        .validation_mode(gossipsub::ValidationMode::Strict)
        .validate_messages()
        .build()?)
}

/// Forwarding decision for one gossip message, made before the topic
/// handler runs. Accept means structurally valid, from an admitted
/// authenticated source, and plausibly useful to other subscribers
/// (including envelopes/receipts addressed to third parties, which
/// must transit this node). Reject means this node will not amplify
/// it. Local handling still applies its full policy either way, so
/// trust observations and rejection evidence are not lost. Replay
/// state is deliberately not consulted here: recording must happen
/// exactly once, in the handler, after full validation.
fn gossip_forwarding_disposition(
    topic: &str,
    data: &[u8],
    authenticated_source: &PeerId,
    source_admitted: bool,
    e2ee_enabled: bool,
    max_observation_age: Option<u64>,
    now_secs: u64,
    revocation_authority: Option<&str>,
) -> gossipsub::MessageAcceptance {
    use gossipsub::MessageAcceptance::{Accept, Ignore, Reject};
    if !source_admitted {
        // Local admission policy is not message invalidity. Reject would
        // apply the P4 invalid-delivery penalty to the propagation source:
        // in a publisher/recipient star the honest sink forwards other
        // publishers' valid key bindings, each publisher rejects them as
        // unadmitted, and the sink's score at every publisher falls below
        // the publish threshold, so gossipsub then refuses to publish to
        // it at all (NoPeersSubscribedToTopic) and warmup/workload
        // observations are lost. Ignore still withholds forwarding, and
        // local handling below still applies full admission policy.
        return Ignore;
    }
    let source = authenticated_source.to_string();
    match topic {
        RECEIPT_TOPIC => match decode_delivery_receipt(data) {
            Ok(receipt) if receipt.recipient_peer_id == source
                && receipt.accepted_at <= now_secs.saturating_add(30)
                && now_secs.saturating_sub(receipt.accepted_at) <= 120 => Accept,
            _ => Reject,
        },
        KEY_BINDING_TOPIC_NAME => match screen_key_binding_handshake(data) {
            Ok(record) if record.peer_id == source
                && record.issued_at <= now_secs.saturating_add(300)
                && record.expires_at >= now_secs => Accept,
            _ => Reject,
        },
        ENCRYPTED_TOPIC_NAME => match decode_encrypted_envelope(data) {
            Ok(envelope) if envelope.sender_peer_id == source
                && envelope.created_at <= now_secs.saturating_add(300)
                && envelope.expires_at >= now_secs
                && screen_encrypted_envelope(&envelope).is_ok() => Accept,
            _ => Reject,
        },
        REVOCATION_TOPIC_NAME => {
            // Decodability is not enough to amplify: a 2 MiB snapshot of
            // forged records would be forwarded by every honest node and
            // signature-checked by each, with no peer-score penalty
            // because the disposition was Accept. Forward only V2-bound
            // requests/responses and records that verify against the
            // configured authority. Legacy unbound sync frames and
            // frames on a node with no authority configured are still
            // handled locally, never amplified.
            let valid_request_id = |id: &str| {
                id.len() == 64 && id.bytes().all(|byte| byte.is_ascii_hexdigit())
            };
            let valid_cursor = |cursor: &Option<String>| {
                cursor.as_ref().is_none_or(|peer| peer.parse::<PeerId>().is_ok())
            };
            let records_verify = |records: &[SignedRevocationRecord]| {
                revocation_authority.is_some_and(|authority| {
                    records.iter().all(|record| record.verify(authority).is_ok())
                })
            };
            match decode_sync_message_bytes(data) {
                Ok(RevocationSyncMessage::SyncRequestPageV2 {
                    request_id, requester_peer_id, after_peer_id,
                }) if requester_peer_id == source
                    && valid_request_id(&request_id)
                    && valid_cursor(&after_peer_id) => Accept,
                Ok(RevocationSyncMessage::Record(record))
                    if records_verify(std::slice::from_ref(&record)) => Accept,
                Ok(RevocationSyncMessage::SnapshotPageV2 {
                    request_id, requester_peer_id, responder_peer_id, records, next_cursor,
                }) if responder_peer_id == source
                    && requester_peer_id.parse::<PeerId>().is_ok()
                    && valid_request_id(&request_id)
                    && valid_cursor(&next_cursor)
                    && records.len() <= REVOCATION_SYNC_PAGE_SIZE
                    && records_verify(&records) => Accept,
                _ => Reject,
            }
        }
        RECEIPT_SYNC_TOPIC => {
            // Anti-entropy frames amplify only when fully valid and
            // bound to the authenticated publisher (requester for a
            // request, responder for a digest page), so a peer cannot
            // attribute sync state to another node or make honest
            // nodes relay paging loops.
            match decode_receipt_sync_message(data) {
                Ok(ReceiptSyncMessage::SyncRequest { requester_peer_id, .. })
                    if requester_peer_id == source => Accept,
                Ok(ReceiptSyncMessage::DigestPage { responder_peer_id, requester_peer_id, .. })
                    if responder_peer_id == source
                        && requester_peer_id.parse::<PeerId>().is_ok() => Accept,
                _ => Reject,
            }
        }
        SHADOW_ADVISORY_TOPIC => {
            // Advisory only: amplify solely frames bound to the
            // authenticated publisher, fresh, and paper-only (checked in
            // decode). Anything else is rejected so honest nodes never
            // relay spoofed, replayed, or live-claiming advisories.
            if decode_shadow_advisory(data, &source, now_secs).is_ok() {
                Accept
            } else {
                Reject
            }
        }
        TOPIC_NAME => {
            if e2ee_enabled {
                // Operator required E2EE; do not amplify plaintext.
                Reject
            } else if parse_observation(data, max_observation_age).is_ok() {
                Accept
            } else {
                Reject
            }
        }
        _ => Reject,
    }
}

/// Bounds revocation-sync responses. A sync request is a few dozen
/// bytes; an unthrottled response is a 128-record page (or a full
/// legacy snapshot) published to the whole mesh, and every node with a
/// registry answers. Budgets are per requester and global, per minute;
/// a full-registry V2 pagination (128 pages) fits in one window.
struct RevocationSyncResponder {
    peer_windows: HashMap<PeerId, (Instant, u32)>,
    global_window: (Instant, u32),
}

const SYNC_RESPONSE_WINDOW: Duration = Duration::from_secs(60);
const SYNC_RESPONSES_PER_PEER: u32 = 128;
const SYNC_RESPONSES_GLOBAL: u32 = 256;
/// Hard cap on tracked requester windows. Peer IDs are cheap to mint,
/// so pruning only expired windows (the previous behaviour) still let
/// a Sybil flood grow this map without bound inside one window: every
/// fresh identity was inserted before the budget check denied it.
/// At capacity, expired windows are pruned first; a genuinely new
/// requester is then denied without being recorded, while requesters
/// already tracked keep their per-peer budget.
const MAX_SYNC_REQUESTER_WINDOWS: usize = 1024;
/// Cap on the process-lifetime "binding accepted already logged" set.
/// It only suppresses a duplicate log line, so at capacity new peers
/// are simply not recorded and their acceptance line is suppressed
/// too — never traded for unbounded memory or a log flood.
const MAX_BINDING_ACCEPTED_LOGGED: usize = 4096;

fn note_binding_accepted_logged(logged: &mut HashSet<PeerId>, peer: PeerId) -> bool {
    if logged.contains(&peer) {
        return false;
    }
    if logged.len() >= MAX_BINDING_ACCEPTED_LOGGED {
        return false;
    }
    logged.insert(peer)
}

impl RevocationSyncResponder {
    fn new(now: Instant) -> Self {
        Self { peer_windows: HashMap::new(), global_window: (now, 0) }
    }

    fn allow(&mut self, peer: &PeerId, cost: u32, now: Instant) -> bool {
        if now.saturating_duration_since(self.global_window.0) >= SYNC_RESPONSE_WINDOW {
            self.global_window = (now, 0);
        }
        if self.peer_windows.len() >= MAX_SYNC_REQUESTER_WINDOWS
            && !self.peer_windows.contains_key(peer)
        {
            self.peer_windows.retain(|_, (started, _)| {
                now.saturating_duration_since(*started) < SYNC_RESPONSE_WINDOW
            });
            if self.peer_windows.len() >= MAX_SYNC_REQUESTER_WINDOWS {
                return false;
            }
        }
        let entry = self.peer_windows.entry(*peer).or_insert((now, 0));
        if now.saturating_duration_since(entry.0) >= SYNC_RESPONSE_WINDOW {
            *entry = (now, 0);
        }
        if entry.1.saturating_add(cost) > SYNC_RESPONSES_PER_PEER
            || self.global_window.1.saturating_add(cost) > SYNC_RESPONSES_GLOBAL
        {
            return false;
        }
        entry.1 += cost;
        self.global_window.1 += cost;
        true
    }
}

/// Whether an address learned from discovery (identify, DHT, seed
/// file, mDNS, cache) may be stored/dialed for `peer`.
///
/// A remote peer claiming a loopback or link-local listen address is
/// pointing this node at itself or its link, never at the peer, so
/// those are refused for network-learned addresses; `allow_loopback`
/// is only for realms that are local by construction (mDNS, an actual
/// connection endpoint, the operator's own cache). Private LAN
/// addresses stay allowed: the laptop mesh depends on them. An
/// address naming a different peer in its final `/p2p/` component is
/// poisoned discovery data and is always refused.
fn discovery_address_allowed(peer: &PeerId, address: &Multiaddr, allow_loopback: bool) -> bool {
    use libp2p::multiaddr::Protocol;
    if let Some(named) = peer_id_from_multiaddr(address) {
        if named != *peer {
            return false;
        }
    }
    match address.iter().next() {
        Some(Protocol::Ip4(ip)) => {
            // 0.0.0.0/8 ("this host") dials localhost on Linux and
            // 240/4 is reserved; neither is ever a peer endpoint.
            if ip.is_unspecified() || ip.is_multicast() || ip.octets()[0] == 0 || ip.octets()[0] >= 240 {
                return false;
            }
            allow_loopback || !(ip.is_loopback() || ip.is_link_local())
        }
        Some(Protocol::Ip6(ip)) => {
            let seg = ip.segments();
            if ip.is_unspecified() || ip.is_multicast() {
                return false;
            }
            // Translation forms embedding an IPv4 target (NAT64,
            // 6to4, Teredo) are never a direct listen address and
            // can embed loopback/metadata past the checks below.
            if (seg[0] == 0x0064 && seg[1] == 0xff9b)
                || seg[0] == 0x2002
                || (seg[0] == 0x2001 && seg[1] == 0x0000)
            {
                return false;
            }
            // IPv4-mapped/compatible forms are judged by the IPv4
            // they embed, so ::ffff:127.0.0.1 cannot smuggle
            // loopback; a mapped LAN address stays usable in the
            // local realms that pass `allow_loopback`.
            if let Some(embedded) = ip.to_ipv4() {
                if embedded.is_unspecified()
                    || embedded.is_multicast()
                    || embedded.octets()[0] == 0
                    || embedded.octets()[0] >= 240
                {
                    return false;
                }
                return allow_loopback
                    || !(embedded.is_loopback() || embedded.is_link_local());
            }
            allow_loopback
                || !(ip.is_loopback()
                    || (seg[0] & 0xffc0) == 0xfe80 // link-local
                    || (seg[0] & 0xffc0) == 0xfec0) // site-local (deprecated)
        }
        Some(Protocol::Dns(name)) | Some(Protocol::Dns4(name)) | Some(Protocol::Dns6(name)) => {
            let name = name.to_ascii_lowercase();
            allow_loopback || !(name == "localhost" || name.ends_with(".localhost"))
        }
        // Unknown first protocol (unix/memory/circuit-first/...):
        // peer-supplied discovery data fails closed, never open.
        _ => false,
    }
}

/// A same-epoch, same-key binding refresh only needs a durable write
/// when it meaningfully extends validity. Identical re-announcements
/// are already read-only in the store; without this gate a peer can
/// force an SQLite fsync (and a log line) per announcement by bumping
/// `issued_at` one second at a time. `issued_at` is at most 300s in
/// the future, so requiring an hour of progress bounds writes to
/// roughly one per hour per peer while daily refresh still persists.
fn binding_refresh_needed(
    existing: Option<&osiris_p2p_node::e2ee::KeyBindingRecord>,
    record: &osiris_p2p_node::e2ee::KeyBindingRecord,
    now_secs: u64,
) -> bool {
    match existing {
        None => true,
        Some(previous) => {
            previous.key_epoch != record.key_epoch
                || previous.transport_public_key != record.transport_public_key
                || previous.identity_public_key != record.identity_public_key
                || record.issued_at > previous.issued_at.saturating_add(3600)
                || previous.expires_at <= now_secs.saturating_add(3600)
        }
    }
}

enum StdinLine {
    Line(String),
    Oversized,
    InvalidUtf8,
}

/// Read stdin observation lines on a dedicated task with a hard size
/// cap. `BufReader::lines` allocates until the next newline however
/// far away it is, so a producer (or a stuck pipe) could grow memory
/// without bound before `parse_observation` ever sees the frame; it
/// also errors the whole node on invalid UTF-8. The bounded channel
/// applies backpressure to the producer instead.
fn spawn_stdin_reader() -> (mpsc::Receiver<StdinLine>, tokio::task::JoinHandle<()>) {
    let (tx, rx) = mpsc::channel(16);
    let handle = tokio::spawn(async move {
        read_bounded_lines(BufReader::new(io::stdin()), tx).await;
    });
    (rx, handle)
}

async fn read_bounded_lines<R: AsyncBufRead + Unpin>(mut reader: R, tx: mpsc::Sender<StdinLine>) {
    loop {
        let mut buf = Vec::new();
        let read = (&mut reader)
            .take(MAX_OBSERVATION_BYTES as u64 + 1)
            .read_until(b'\n', &mut buf)
            .await;
        match read {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        if buf.len() > MAX_OBSERVATION_BYTES && buf.last() != Some(&b'\n') {
            // Discard the remainder of the oversized line in bounded
            // chunks so the next line starts clean.
            loop {
                let mut chunk = Vec::new();
                match (&mut reader).take(8192).read_until(b'\n', &mut chunk).await {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        if chunk.last() == Some(&b'\n') || chunk.len() < 8192 {
                            break;
                        }
                    }
                }
            }
            if tx.send(StdinLine::Oversized).await.is_err() {
                break;
            }
            continue;
        }
        let line = match String::from_utf8(buf) {
            Ok(line) => StdinLine::Line(line),
            Err(_) => StdinLine::InvalidUtf8,
        };
        if tx.send(line).await.is_err() {
            break;
        }
    }
}


/// Apply runtime policy for revocations a batch just committed:
/// denylist, connection block, cache purge, trust tombstone, disconnect.
/// The snapshot/page itself is forwarded by GossipSub validation, so
/// applied records are not republished one by one.
fn enforce_applied_revocations(
    swarm: &mut Swarm<Behaviour>,
    peer_cache: &PeerCache,
    revoked_peers: &mut Option<HashSet<PeerId>>,
    peer_trust: &mut peer_trust::PeerTrust,
    applied: Vec<(PeerId, SignedRevocationRecord)>,
    propagation_source: PeerId,
) {
    for (peer, record) in applied {
        deny_peer(revoked_peers, peer);
        swarm.behaviour_mut().peer_blocklist.block_peer(peer);
        let _ = peer_cache.remove(&record.peer_id);
        let outcome = peer_trust.note_signed_revocation(peer, record.sequence);
        record_trust(peer_trust, swarm, peer_cache, revoked_peers, peer, outcome);
        emit!("signed_peer_revocation_applied peer={peer} source={propagation_source}");
        let _ = swarm.disconnect_peer_id(peer);
    }
}

fn local_listen_address(mut address: Multiaddr, peer_id: PeerId) -> Multiaddr {
    if !matches!(address.iter().last(), Some(libp2p::multiaddr::Protocol::P2p(peer)) if peer == peer_id) {
        address.push(libp2p::multiaddr::Protocol::P2p(peer_id));
    }
    address
}

#[cfg(test)]
mod tests {
    use super::{parse_external_addresses, peer_id_from_multiaddr, BufReader, Instant, ObservationEnvelope, mpsc};
    use libp2p::{identity, Multiaddr, PeerId};
    use sha2::{Digest, Sha256};
    fn valid() -> ObservationEnvelope {
        ObservationEnvelope { schema: "osiris.observation.v1".into(), instrument: "BTC-USD".into(),
            observed_at: "2026-11-03T00:00:00Z".into(), provider: "coinbase-public".into(),
            payload_sha256: format!("{:x}", Sha256::digest(b"test-payload")), payload: "test-payload".into() }
    }

    #[test]
    fn rejected_decrypted_observations_do_not_fill_replay_journal() {
        let path = replay_test_path("validated-admission");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        let mut invalid_hash = valid();
        invalid_hash.payload.push_str("tampered");
        let mut stale = valid();
        stale.observed_at = "1970-01-01T00:00:00Z".into();
        for (data, max_age) in [
            (b"invalid-json".to_vec(), None),
            (serde_json::to_vec(&invalid_hash).unwrap(), None),
            (serde_json::to_vec(&stale).unwrap(), Some(300)),
        ] {
            assert!(matches!(super::admit_decrypted_observation(
                &data, "sender:message-1", max_age, &mut guard,
            ), Err(super::EncryptedObservationError::Invalid(_))));
            assert!(guard.seen.is_empty());
            assert_eq!(std::fs::metadata(&path).unwrap().len(), 0);
        }
        let data = serde_json::to_vec(&valid()).unwrap();
        assert!(super::admit_decrypted_observation(&data, "sender:message-1", None, &mut guard).is_ok());
        assert_eq!(guard.seen.len(), 1);
        assert!(matches!(super::admit_decrypted_observation(
            &data, "sender:message-1", None, &mut guard,
        ), Err(super::EncryptedObservationError::Replay)));
        drop(guard);
        let mut restarted = super::ReplayGuard::open(path.clone()).unwrap();
        assert!(matches!(super::admit_decrypted_observation(
            &data, "sender:message-1", None, &mut restarted,
        ), Err(super::EncryptedObservationError::Replay)));
        drop(restarted);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn observation_input_rejects_bad_json_and_validates_next_record() {
        assert_eq!(super::parse_observation(b"not-json", None).err(), Some("invalid_json"));
        let data = serde_json::to_vec(&valid()).unwrap();
        assert!(super::parse_observation(&data, None).is_ok());
    }

    #[test]
    fn listener_address_has_exactly_one_local_peer_suffix() {
        let local = PeerId::random();
        let relay = PeerId::random();
        let direct: Multiaddr = "/ip4/127.0.0.1/tcp/4001".parse().unwrap();
        assert_eq!(super::local_listen_address(direct.clone(), local).to_string(), format!("{direct}/p2p/{local}"));
        let circuit: Multiaddr = format!("{direct}/p2p/{relay}/p2p-circuit/p2p/{local}").parse().unwrap();
        assert_eq!(super::local_listen_address(circuit.clone(), local), circuit);
    }

    #[test] fn replay_guard_persists_seen_messages_across_restart() {
        let path = std::env::temp_dir().join(format!("osiris-replay-{}-{}.cache", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()));
        let envelope = valid();
        {
            let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(guard.record_if_new(&envelope).unwrap());
            assert!(!guard.record_if_new(&envelope).unwrap());
        }
        {
            let mut restarted = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(!restarted.record_if_new(&envelope).unwrap());
        }
        let _ = std::fs::remove_file(path);
    }
    #[test] fn encrypted_message_replay_ids_survive_restart() {
        let path = std::env::temp_dir().join(format!("osiris-e2ee-replay-{}-{}.cache", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()));
        {
            let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(guard.record_message_id_if_new("encrypted-message-1").unwrap());
            assert!(!guard.record_message_id_if_new("encrypted-message-1").unwrap());
        }
        {
            let mut restarted = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(!restarted.record_message_id_if_new("encrypted-message-1").unwrap());
            assert!(restarted.record_message_id_if_new("encrypted-message-2").unwrap());
        }
        let _ = std::fs::remove_file(path);
    }

    #[test] fn replay_guard_fails_closed_on_corrupt_cache() {
        let path = std::env::temp_dir().join(format!("osiris-replay-corrupt-{}.cache", std::process::id()));
        std::fs::write(&path, "not-a-valid-entry\\n").unwrap();
        assert!(super::ReplayGuard::open(path.clone()).is_err());
        let _ = std::fs::remove_file(path);
    }
    fn replay_test_path(label: &str) -> std::path::PathBuf {
        static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        std::env::temp_dir().join(format!("osiris-replay-{label}-{}-{}.cache",
            std::process::id(), NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)))
    }
    #[test] fn replay_guard_rejects_oversized_sparse_file_before_loading() {
        let path = replay_test_path("oversize");
        let file = std::fs::File::create(&path).unwrap();
        file.set_len(super::MAX_REPLAY_CACHE_BYTES + 1).unwrap();
        let error = super::ReplayGuard::open(path.clone()).unwrap_err().to_string();
        assert!(error.contains("exceeds 64 MiB"), "{error}");
        let _ = std::fs::remove_file(path);
    }
    #[test] fn replay_guard_rejects_unbounded_or_truncated_records() {
        let path = replay_test_path("malformed-record");
        for bytes in [vec![b'x'; 1024], format!("1 {}", "a".repeat(64)).into_bytes(),
            format!("+1 {}\n", "a".repeat(64)).into_bytes()] {
            std::fs::write(&path, bytes).unwrap();
            assert!(super::ReplayGuard::open(path.clone()).is_err());
        }
        let _ = std::fs::remove_file(path);
    }
    #[test] fn replay_guard_refuses_external_truncation_and_missing_path() {
        let path = replay_test_path("external-change");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        assert!(guard.record_message_id_if_new("first").unwrap());
        std::fs::OpenOptions::new().write(true).open(&path).unwrap().set_len(0).unwrap();
        assert!(guard.record_message_id_if_new("second").is_err());
        std::fs::remove_file(&path).unwrap();
        assert!(guard.record_message_id_if_new("third").is_err());
        assert!(!path.exists(), "must not silently recreate a deleted replay cache");
    }
    #[cfg(unix)]
    #[test] fn replay_guard_refuses_replaced_file_with_same_length() {
        let path = replay_test_path("replacement");
        let replacement = replay_test_path("replacement-new");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        assert!(guard.record_message_id_if_new("first").unwrap());
        std::fs::copy(&path, &replacement).unwrap();
        std::fs::rename(&replacement, &path).unwrap();
        assert!(guard.record_message_id_if_new("second").is_err());
        let _ = std::fs::remove_file(path);
    }
    #[test] fn replay_guard_capacity_failure_never_records_new_id() {
        let path = replay_test_path("capacity");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        guard.file.set_len(super::MAX_REPLAY_CACHE_BYTES).unwrap();
        guard.expected_bytes = super::MAX_REPLAY_CACHE_BYTES;
        assert!(guard.record_message_id_if_new("at-capacity").is_err());
        assert!(guard.seen.is_empty());
        assert_eq!(std::fs::metadata(&path).unwrap().len(), super::MAX_REPLAY_CACHE_BYTES);
        let _ = std::fs::remove_file(path);
    }
    #[test] fn replay_guard_rejects_control_and_non_ascii_message_ids_without_writing() {
        let path = replay_test_path("invalid-ids");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        for id in ["", "a b", "a\nb", "\0", "é"] {
            assert!(guard.record_message_id_if_new(id).is_err(), "accepted {id:?}");
        }
        assert!(guard.record_message_id_if_new(&"a".repeat(129)).is_err());
        assert!(guard.seen.is_empty());
        assert_eq!(std::fs::metadata(&path).unwrap().len(), 0);
        let _ = std::fs::remove_file(path);
    }
    #[cfg(unix)]
    #[test] fn replay_guard_creates_private_journal_and_rejects_symlink() {
        use std::os::unix::fs::{symlink, PermissionsExt};
        let path = replay_test_path("permissions");
        let link = replay_test_path("symlink");
        let guard = super::ReplayGuard::open(path.clone()).unwrap();
        assert_eq!(std::fs::metadata(&path).unwrap().permissions().mode() & 0o777, 0o600);
        symlink(&path, &link).unwrap();
        assert!(super::ReplayGuard::open(link.clone()).is_err());
        drop(guard);
        let _ = std::fs::remove_file(link);
        let _ = std::fs::remove_file(path);
    }
    #[test]
    fn encrypted_replay_is_rejected_after_decryption_and_across_restart() {
        use osiris_p2p_node::e2ee::{create_key_binding, decrypt_for_recipient, encrypt_for_recipient, verify_key_binding, TransportKeyPair};
        use libp2p::{identity, PeerId};
        use std::time::{SystemTime, UNIX_EPOCH};

        let sender = identity::Keypair::generate_ed25519();
        let sender_transport = TransportKeyPair::generate();
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let sender_peer = PeerId::from(sender.public());
        let recipient_peer = PeerId::from(recipient.public());
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        let binding_record = create_key_binding(
            &sender, &sender_transport.public_key, 1, now.saturating_sub(5), now + 300,
        ).unwrap();
        let sender_binding = verify_key_binding(&binding_record, now, 1).unwrap();
        let observation = serde_json::to_vec(&valid()).unwrap();
        let envelope = encrypt_for_recipient(
            &sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key,
            1, &observation, now, now + 120,
        ).unwrap();
        let plaintext = decrypt_for_recipient(
            &envelope, &sender_binding, &recipient_peer, 1,
            recipient_transport.private_key(), now,
        ).unwrap();
        let decoded: ObservationEnvelope = serde_json::from_slice(&plaintext).unwrap();
        assert!(decoded.validate().is_ok());

        let replay_key = format!("{sender_peer}:{}", envelope.message_id);
        let path = std::env::temp_dir().join(format!(
            "osiris-e2ee-acceptance-{}-{}.cache",
            std::process::id(),
            now,
        ));
        {
            let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(guard.record_message_id_if_new(&replay_key).unwrap());
            assert!(!guard.record_message_id_if_new(&replay_key).unwrap());
        }
        {
            let mut restarted = super::ReplayGuard::open(path.clone()).unwrap();
            assert!(!restarted.record_message_id_if_new(&replay_key).unwrap());
        }
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn duplicate_decrypted_replay_key_is_rejected_and_a_new_key_still_admits() {
        let path = replay_test_path("duplicate-then-new");
        let mut guard = super::ReplayGuard::open(path.clone()).unwrap();
        let data = serde_json::to_vec(&valid()).unwrap();
        assert!(super::admit_decrypted_observation(&data, "sender:once", None, &mut guard).is_ok());
        assert!(matches!(
            super::admit_decrypted_observation(&data, "sender:once", None, &mut guard),
            Err(super::EncryptedObservationError::Replay)
        ));
        assert!(super::admit_decrypted_observation(&data, "sender:second", None, &mut guard).is_ok());
        drop(guard);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn invalid_encrypted_envelope_is_not_committed_to_replay_cache() {
        use osiris_p2p_node::e2ee::{create_key_binding, decrypt_for_recipient, encrypt_for_recipient, verify_key_binding, TransportKeyPair};
        use libp2p::{identity, PeerId};
        use std::time::{SystemTime, UNIX_EPOCH};

        let sender = identity::Keypair::generate_ed25519();
        let sender_transport = TransportKeyPair::generate();
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let recipient_peer = PeerId::from(recipient.public());
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        let binding_record = create_key_binding(
            &sender, &sender_transport.public_key, 1, now.saturating_sub(5), now + 300,
        ).unwrap();
        let sender_binding = verify_key_binding(&binding_record, now, 1).unwrap();
        let mut envelope = encrypt_for_recipient(
            &sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key,
            1, &serde_json::to_vec(&valid()).unwrap(), now, now + 120,
        ).unwrap();
        envelope.expires_at = envelope.expires_at.saturating_add(1);
        assert_eq!(
            decrypt_for_recipient(
                &envelope, &sender_binding, &recipient_peer, 1,
                recipient_transport.private_key(), now,
            ).err(),
            Some("envelope_signature_invalid"),
        );

        let path = std::env::temp_dir().join(format!(
            "osiris-e2ee-invalid-{}-{}.cache",
            std::process::id(),
            now,
        ));
        let guard = super::ReplayGuard::open(path.clone()).unwrap();
        let replay_key = format!("{}:{}", envelope.sender_peer_id, envelope.message_id);
        let replay_digest = format!("{:x}", Sha256::digest(replay_key.as_bytes()));
        assert!(!guard.seen.contains(&replay_digest));
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn embedded_relay_config_enforces_exact_per_peer_operator_defaults() {
        let config = super::embedded_relay_config();
        assert_eq!(super::EMBEDDED_RELAY_RESERVATIONS_PER_PEER, 2);
        assert_eq!(super::EMBEDDED_RELAY_CIRCUITS_PER_PEER, 2);
        // Raw libp2p-relay 0.22 (locked) values are one below the exact public limit.
        assert_eq!(config.max_reservations_per_peer, 1);
        assert_eq!(config.max_circuits_per_peer, 1);
        assert_eq!(config.max_reservations, 64);
        assert_eq!(config.max_circuits, 8);
    }

    #[test] fn accepts_valid_envelope() { assert!(valid().validate().is_ok()); }
    #[test] fn rejects_wrong_schema() { let mut v=valid(); v.schema="v0".into(); assert_eq!(v.validate(),Err("unsupported_schema")); }
    #[test] fn rejects_bad_digest() { let mut v=valid(); v.payload_sha256="xyz".into(); assert_eq!(v.validate(),Err("invalid_payload_sha256")); }
    #[test] fn rejects_empty_instrument() { let mut v=valid(); v.instrument.clear(); assert_eq!(v.validate(),Err("invalid_instrument")); }
    #[test] fn rejects_payload_hash_mismatch() { let mut v=valid(); v.payload.push_str("-tampered"); assert_eq!(v.validate(),Err("payload_hash_mismatch")); }
    #[test] fn rejects_oversized_payload() { let mut v=valid(); v.payload="x".repeat(1_048_577); assert_eq!(v.validate(),Err("payload_too_large")); }
    #[test] fn rejects_empty_provider() { let mut v=valid(); v.provider.clear(); assert_eq!(v.validate(),Err("invalid_provider")); }
    #[test] fn request_bound_revocation_ids_are_fixed_length_and_cursor_sensitive() {
        let peer = PeerId::random();
        let first = super::revocation_request_id(&peer, None);
        let second = super::revocation_request_id(&peer, Some("cursor"));
        assert_eq!(first.len(), 64);
        assert!(first.bytes().all(|byte| byte.is_ascii_hexdigit()));
        assert_ne!(first, second);
    }
    #[test] fn pending_revocation_requests_are_bounded() {
        let mut pending = std::collections::HashMap::new();
        for index in 0..(super::MAX_PENDING_REVOCATION_REQUESTS + 10) {
            super::remember_revocation_request(&mut pending, format!("{index:064x}"), None);
        }
        assert_eq!(pending.len(), super::MAX_PENDING_REVOCATION_REQUESTS);
    }
    #[test] fn broadcast_revocation_request_admits_each_responder_once() {
        // Live-swarm regression: every mesh peer answers a broadcast
        // sync request. The empty page from a peer with no records must
        // not consume the request before the authority's page arrives.
        let mut pending = std::collections::HashMap::new();
        let empty_peer = PeerId::random();
        let authority_peer = PeerId::random();
        super::remember_revocation_request(&mut pending, "a".repeat(64), None);
        assert!(super::admit_revocation_response(&mut pending, &"a".repeat(64), empty_peer));
        assert!(super::admit_revocation_response(&mut pending, &"a".repeat(64), authority_peer));
        // Replays from either responder are still rejected.
        assert!(!super::admit_revocation_response(&mut pending, &"a".repeat(64), empty_peer));
        assert!(!super::admit_revocation_response(&mut pending, &"a".repeat(64), authority_peer));
        // Unknown request ids never admit.
        assert!(!super::admit_revocation_response(&mut pending, &"b".repeat(64), authority_peer));
    }
    #[test] fn bound_revocation_request_rejects_other_peer_without_consuming() {
        let mut pending = std::collections::HashMap::new();
        let expected = PeerId::random();
        let other = PeerId::random();
        super::remember_revocation_request(&mut pending, "c".repeat(64), Some(expected));
        assert!(!super::admit_revocation_response(&mut pending, &"c".repeat(64), other));
        // The wrong-peer page did not consume the request.
        assert!(super::admit_revocation_response(&mut pending, &"c".repeat(64), expected));
        assert!(!super::admit_revocation_response(&mut pending, &"c".repeat(64), expected));
    }
    #[test] fn reconnect_interval_uses_default_when_unset_and_fails_closed_when_invalid() {
        assert_eq!(super::parse_interval_secs(None, "X", 15, 5, 300).unwrap(), 15);
        assert!(super::parse_interval_secs(Some("bad"), "X", 15, 5, 300).is_err());
        assert!(super::parse_interval_secs(Some(""), "X", 15, 5, 300).is_err());
        assert!(super::parse_interval_secs(Some("-5"), "X", 15, 5, 300).is_err());
    }
    #[test] fn reconnect_interval_is_clamped_to_safe_bounds() {
        assert_eq!(super::parse_interval_secs(Some("1"), "X", 15, 1, 300).unwrap(), 1);
        assert_eq!(super::parse_interval_secs(Some("0"), "X", 15, 1, 300).unwrap(), 1);
        assert_eq!(super::parse_interval_secs(Some("999"), "X", 15, 5, 300).unwrap(), 300);
        assert_eq!(super::parse_interval_secs(Some("45"), "X", 15, 5, 300).unwrap(), 45);
    }
    #[test] fn dht_walk_interval_uses_default_when_unset_and_fails_closed_when_invalid() {
        assert_eq!(super::parse_interval_secs(None, "X", 120, 30, 3600).unwrap(), 120);
        assert!(super::parse_interval_secs(Some("bad"), "X", 120, 30, 3600).is_err());
    }
    #[test] fn dht_walk_interval_is_clamped_to_safe_bounds() {
        assert_eq!(super::parse_interval_secs(Some("1"), "X", 120, 30, 3600).unwrap(), 30);
        assert_eq!(super::parse_interval_secs(Some("99999"), "X", 120, 30, 3600).unwrap(), 3600);
        assert_eq!(super::parse_interval_secs(Some("300"), "X", 120, 30, 3600).unwrap(), 300);
    }
    #[test] fn dht_protocol_is_osiris_scoped_not_public_ipfs() {
        assert_eq!(super::DHT_PROTOCOL_NAME, "/osiris-eye/kad/1.0.0");
        assert!(!super::DHT_PROTOCOL_NAME.contains("ipfs"));
    }
    #[test] fn parses_public_tcp_external_addresses() {
        let addresses = parse_external_addresses(Some("/ip4/203.0.113.10/tcp/4001,/dns4/node.example/tcp/4001")).unwrap();
        assert_eq!(addresses.len(), 2);
    }
    #[test] fn rejects_external_address_without_tcp() {
        assert!(parse_external_addresses(Some("/ip4/203.0.113.10/udp/4001")).is_err());
    }
    #[test] fn rejects_unbounded_or_non_endpoint_external_addresses() {
        // Operator config is still bounded input: an unbounded list
        // would advertise unbounded external addresses, and port 0 /
        // unspecified / circuit forms are never a reachable endpoint.
        let many = (0..64)
            .map(|index| format!("/ip4/203.0.113.10/tcp/{}", 4000 + index))
            .collect::<Vec<_>>()
            .join(",");
        assert!(parse_external_addresses(Some(&many)).is_err());
        for raw in [
            "/ip4/203.0.113.10/tcp/0",
            "/ip4/0.0.0.0/tcp/4001",
            "/ip6/::/tcp/4001",
            "/ip4/224.0.0.1/tcp/4001",
            "/ip4/203.0.113.10/tcp/4001/p2p-circuit",
        ] {
            assert!(parse_external_addresses(Some(raw)).is_err(), "accepted {raw}");
        }
    }
    #[test] fn rejects_external_address_with_peer_id() {
        let peer = PeerId::random();
        let raw = format!("/ip4/203.0.113.10/tcp/4001/p2p/{peer}");
        assert!(parse_external_addresses(Some(&raw)).is_err());
    }
    #[test] fn extracts_peer_id_from_bootstrap_multiaddr() {
        let peer = PeerId::from(identity::Keypair::generate_ed25519().public());
        let address: Multiaddr = format!("/ip4/127.0.0.1/tcp/4001/p2p/{peer}").parse().unwrap();
        assert_eq!(peer_id_from_multiaddr(&address), Some(peer));
    }
    #[test] fn rejects_bootstrap_multiaddr_without_peer_id() {
        let address: Multiaddr = "/ip4/127.0.0.1/tcp/4001".parse().unwrap();
        assert_eq!(peer_id_from_multiaddr(&address), None);
    }
    #[test] fn circuit_bootstrap_identity_is_the_recipient_not_the_relay() {
        let relay = PeerId::random();
        let recipient = PeerId::random();
        let address: Multiaddr = format!("/ip4/127.0.0.1/tcp/4001/p2p/{relay}/p2p-circuit/p2p/{recipient}").parse().unwrap();
        assert_eq!(peer_id_from_multiaddr(&address), Some(recipient));
    }
    #[test] fn bootstrap_parser_preserves_recipient_identity_and_deduplicates() {
        let relay = PeerId::random();
        let recipient = PeerId::random();
        let address = format!("/ip4/127.0.0.1/tcp/4001/p2p/{relay}/p2p-circuit/p2p/{recipient}");
        let repeated = format!("{address},{address}");
        let parsed = super::parse_bootstrap_peers(Some(&repeated)).unwrap();
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].0, recipient);
        assert_eq!(parsed[0].1.to_string(), address);
        assert!(super::parse_bootstrap_peers(Some("/ip4/127.0.0.1/tcp/4001")).is_err());
    }
    #[test] fn relay_reservation_endpoint_requires_explicit_host_port_and_identity() {
        let peer = PeerId::random();
        let address = format!("/ip4/127.0.0.1/tcp/4001/p2p/{peer}");
        let (actual_peer, actual_address) = super::parse_relay_address(Some(&address)).unwrap().unwrap();
        assert_eq!(actual_peer, peer);
        assert_eq!(actual_address.to_string(), address);
        assert!(super::parse_relay_address(None).unwrap().is_none());
        for invalid in ["".to_owned(), "/ip4/127.0.0.1/tcp/4001".into(),
            format!("/ip4/127.0.0.1/tcp/0/p2p/{peer}"),
            format!("{address}/p2p-circuit"),
            format!("{address}/p2p-circuit/p2p/{}", PeerId::random()),
            format!("/ip4/127.0.0.1/udp/4001/p2p/{peer}")] {
            assert!(super::parse_relay_address(Some(&invalid)).is_err(), "accepted {invalid}");
        }
    }
    #[test] fn mdns_configuration_rejects_ambiguous_values() {
        assert!(super::parse_mdns_enabled(None).unwrap());
        assert!(super::parse_mdns_enabled(Some("1")).unwrap());
        assert!(!super::parse_mdns_enabled(Some("0")).unwrap());
        assert!(super::parse_mdns_enabled(Some("false")).is_err());
        assert!(super::parse_mdns_enabled(Some("")).is_err());
    }
    #[test] fn relay_failover_parser_accepts_multiple_relays_and_deduplicates() {
        let first = PeerId::random();
        let second = PeerId::random();
        let list = format!(
            "/ip4/127.0.0.1/tcp/4001/p2p/{first}, /ip4/127.0.0.2/tcp/4002/p2p/{second}, /ip4/127.0.0.3/tcp/4003/p2p/{first}"
        );
        let relays = super::parse_relay_addresses(Some(&list)).unwrap();
        assert_eq!(relays.len(), 2);
        assert_eq!(relays[0].0, first);
        assert_eq!(relays[1].0, second);
        assert!(super::parse_relay_addresses(None).unwrap().is_empty());
    }
    #[test] fn relay_failover_parser_rejects_invalid_entry_in_list() {
        let relay = PeerId::random();
        let list = format!("/ip4/127.0.0.1/tcp/4001/p2p/{relay}, /ip4/127.0.0.1/tcp/4002");
        assert!(super::parse_relay_addresses(Some(&list)).is_err());
    }
    #[test] fn relay_readiness_needs_only_one_active_reservation() {
        let relays = super::parse_relay_addresses(Some(&format!(
            "/ip4/127.0.0.1/tcp/4001/p2p/{}, /ip4/127.0.0.2/tcp/4002/p2p/{}",
            PeerId::random(), PeerId::random()))).unwrap();
        assert!(super::relay_readiness(&[], &Default::default()).is_none());
        assert_eq!(super::relay_readiness(&relays, &Default::default()), Some(false));
        let mut active = std::collections::HashSet::new();
        active.insert(relays[1].0);
        assert_eq!(super::relay_readiness(&relays, &active), Some(true));
    }
    #[test] fn connected_hop_relay_requests_reservation_without_a_second_dial() {
        use super::{relay_maintain_action, RelayLinkView, RelayMaintainAction};
        let mut view = RelayLinkView {
            allowed: true, connected: true, pending_dial: false, has_listener: false,
            reservation_refused: false, hop_capable: true,
        };
        assert_eq!(relay_maintain_action(view), RelayMaintainAction::RequestReservation);
        view.reservation_refused = true;
        assert_eq!(relay_maintain_action(view), RelayMaintainAction::Hold);
        view.reservation_refused = false;
        view.hop_capable = false;
        assert_eq!(relay_maintain_action(view), RelayMaintainAction::Hold);
        view.hop_capable = true;
        view.has_listener = true;
        assert_eq!(relay_maintain_action(view), RelayMaintainAction::Hold);
    }
    #[test] fn down_relay_is_dialed_during_reservation_cooldown_unless_a_dial_is_pending() {
        use super::{relay_maintain_action, RelayLinkView, RelayMaintainAction};
        let view = RelayLinkView {
            allowed: true, connected: false, pending_dial: false, has_listener: false,
            reservation_refused: true, hop_capable: true,
        };
        assert_eq!(relay_maintain_action(view), RelayMaintainAction::Dial);
        let pending = RelayLinkView { pending_dial: true, ..view };
        assert_eq!(relay_maintain_action(pending), RelayMaintainAction::Hold);
        let blocked = RelayLinkView { allowed: false, pending_dial: false, reservation_refused: false, ..view };
        assert_eq!(relay_maintain_action(blocked), RelayMaintainAction::Hold);
    }
    #[test] fn relay_only_rejects_direct_non_relay_connections_only() {
        // Disabled: every path is allowed (laptop-mesh default).
        assert!(super::relay_only_allows_connection(false, false, false));
        // Enabled: relayed peer connections and the direct hop to a
        // configured/circuit relay itself are allowed; a direct
        // connection to an application peer is not, even when DHT or
        // identify-learned addresses make it reachable (same host/LAN).
        assert!(super::relay_only_allows_connection(true, true, false));
        assert!(super::relay_only_allows_connection(true, false, true));
        assert!(!super::relay_only_allows_connection(true, false, false));
        assert!(!super::DEFAULT_RELAY_ONLY_ENABLED);
    }
    #[test] fn circuit_relay_peer_extracts_relay_not_recipient() {
        let relay = PeerId::random();
        let recipient = PeerId::random();
        let circuit: super::Multiaddr = format!(
            "/ip4/127.0.0.1/tcp/4001/p2p/{relay}/p2p-circuit/p2p/{recipient}")
            .parse().unwrap();
        assert_eq!(super::circuit_relay_peer(&circuit), Some(relay));
        let direct: super::Multiaddr =
            format!("/ip4/127.0.0.1/tcp/4001/p2p/{recipient}").parse().unwrap();
        assert_eq!(super::circuit_relay_peer(&direct), None);
    }
    #[test] fn pending_dial_expires_on_the_ttl_boundary_only() {
        use std::time::{Duration, Instant};
        let start = Instant::now();
        let fresh = PeerId::random();
        let stale = PeerId::random();
        let mut pending = std::collections::HashMap::new();
        pending.insert(fresh, start + Duration::from_secs(30));
        pending.insert(stale, start);
        assert!(super::expire_pending_dials(&mut pending, start + super::PENDING_DIAL_TTL - Duration::from_nanos(1)).is_empty());
        assert_eq!(pending.len(), 2);
        let expired = super::expire_pending_dials(&mut pending, start + super::PENDING_DIAL_TTL);
        assert_eq!(expired, vec![stale]);
        assert!(pending.contains_key(&fresh));
        assert!(!pending.contains_key(&stale));
    }
    #[test] fn reconnect_backoff_skips_one_then_two_then_four_then_eight_ticks() {
        let peer = PeerId::random();
        let other = PeerId::random();
        let mut failures = std::collections::HashMap::new();
        let mut tick = 0u64;
        for (index, skips) in [1u32, 2, 4, 8, 8].into_iter().enumerate() {
            let (attempts, delay) = super::record_reconnect_failure(&mut failures, peer, tick);
            assert_eq!(attempts, (index as u32) + 1);
            assert_eq!(delay, skips);
            assert!(super::reconnect_backoff_active(&failures, &peer, tick + u64::from(skips)));
            assert!(!super::reconnect_backoff_active(&failures, &peer, tick + u64::from(skips) + 1));
            assert!(!super::reconnect_backoff_active(&failures, &other, tick));
            tick += u64::from(skips) + 1;
        }
        failures.remove(&peer);
        assert!(!super::reconnect_backoff_active(&failures, &peer, tick));
        assert!(failures.is_empty());
    }
    #[test] fn reconnect_backoff_attempt_counter_saturates() {
        let peer = PeerId::random();
        let mut failures = std::collections::HashMap::new();
        failures.insert(peer, super::ReconnectFailure { attempts: u32::MAX, resume_after_tick: 0 });
        let (attempts, skips) = super::record_reconnect_failure(&mut failures, peer, 3);
        assert_eq!(attempts, u32::MAX);
        assert_eq!(skips, 8);
        assert!(super::reconnect_backoff_active(&failures, &peer, 11));
        assert!(!super::reconnect_backoff_active(&failures, &peer, 12));
    }
    #[test] fn only_reconnect_initiated_dials_feed_backoff() {
        let peer = PeerId::random();
        let mut in_flight = std::collections::HashSet::new();
        // A DHT/query dial failure for a configured peer is not a
        // reconnect attempt and must not escalate the backoff.
        assert!(!super::take_reconnect_dial(&mut in_flight, &peer));
        in_flight.insert(peer);
        assert!(super::take_reconnect_dial(&mut in_flight, &peer));
        // Consumed once: a second error for the same peer is query noise.
        assert!(!super::take_reconnect_dial(&mut in_flight, &peer));
    }
    #[test] fn kad_bootstrap_refresh_waits_while_every_down_peer_is_in_backoff() {
        assert!(!super::bootstrap_refresh_blocked([]));
        assert!(super::bootstrap_refresh_blocked([true]));
        assert!(!super::bootstrap_refresh_blocked([false]));
        assert!(!super::bootstrap_refresh_blocked([true, false]));
        assert!(super::bootstrap_refresh_blocked([true, true]));
    }
    #[test] fn reconnect_dial_budget_rotates_and_prefers_relays() {
        let relays = [PeerId::random(), PeerId::random()];
        let bootstraps = [PeerId::random(), PeerId::random(), PeerId::random()];
        let (first, cursor) = super::schedule_reconnect_dials(&relays, &bootstraps, 2, 0);
        assert_eq!(first, vec![relays[0], relays[1]]);
        assert_eq!(cursor, 2);
        let (second, cursor) = super::schedule_reconnect_dials(&relays, &bootstraps, 2, cursor);
        assert_eq!(second, vec![bootstraps[0], bootstraps[1]]);
        assert_eq!(cursor, 4);
        let (wrapped, cursor) = super::schedule_reconnect_dials(&relays, &bootstraps, 2, cursor);
        assert_eq!(wrapped, vec![bootstraps[2], relays[0]]);
        assert_eq!(cursor, 1);
        let (none, cursor) = super::schedule_reconnect_dials(&relays, &bootstraps, 0, 3);
        assert!(none.is_empty());
        assert_eq!(cursor, 0);
        let shared = PeerId::random();
        let (unique, _) = super::schedule_reconnect_dials(&[shared], &[shared, bootstraps[0]], 8, 0);
        assert_eq!(unique, vec![shared, bootstraps[0]]);
    }
    #[test] fn startup_rejoin_stays_inside_pending_outgoing_slots() {
        assert_eq!(super::startup_rejoin_limit(0, 16, super::MAX_PENDING_OUTGOING), 16);
        assert_eq!(super::startup_rejoin_limit(30, 16, super::MAX_PENDING_OUTGOING), 2);
        assert_eq!(super::startup_rejoin_limit(32, 64, super::MAX_PENDING_OUTGOING), 0);
        assert_eq!(super::startup_rejoin_limit(40, 8, super::MAX_PENDING_OUTGOING), 0);
    }
    #[test] fn rejoin_plan_skips_self_bootstrap_relays_and_policy_blocked_peers() {
        let self_peer = PeerId::random();
        let bootstrap_peer = PeerId::random();
        let relay_peer = PeerId::random();
        let blocked_peer = PeerId::random();
        let plain_peer = PeerId::random();
        let cached: Vec<super::CachedPeer> = [
            (self_peer, 1u16), (bootstrap_peer, 2), (relay_peer, 3), (blocked_peer, 4), (plain_peer, 5),
        ].iter().map(|(peer, port)| super::CachedPeer {
            peer_id: peer.to_string(),
            addresses: vec![format!("/ip4/127.0.0.1/tcp/400{port}")],
            last_seen: 100,
            source: "dht".into(),
        }).collect();
        let bootstrap = vec![(bootstrap_peer, "/ip4/127.0.0.1/tcp/9001".parse::<Multiaddr>().unwrap())];
        let relays = vec![(relay_peer, "/ip4/127.0.0.1/tcp/9002".parse::<Multiaddr>().unwrap())];
        let mut revoked = std::collections::HashSet::new();
        revoked.insert(blocked_peer);
        let plan = super::plan_rejoin_dials(
            &cached, &self_peer, &bootstrap, &relays, &None, &Some(revoked.clone()), &std::collections::HashSet::new(), 16);
        assert_eq!(plan.len(), 1);
        assert_eq!(plan[0].0, plain_peer);
        let quarantined = std::collections::HashSet::from([plain_peer]);
        assert!(super::plan_rejoin_dials(
            &cached, &self_peer, &bootstrap, &relays, &None, &Some(revoked), &quarantined, 16,
        ).is_empty());
        assert!(super::plan_rejoin_dials(
            &cached, &self_peer, &bootstrap, &relays, &None, &None, &std::collections::HashSet::new(), 0,
        ).is_empty());
    }
    #[test] fn seed_list_parser_skips_comments_and_bad_lines() {
        let peer = PeerId::random();
        let body = format!(
            "# community seeds\n\nnot-a-multiaddr\n/ip4/127.0.0.1/tcp/4001\n/ip4/127.0.0.1/tcp/4001/p2p/{peer}\n# trailing\n"
        );
        let seeds = super::parse_seed_list(&body);
        assert_eq!(seeds.len(), 1);
        assert_eq!(seeds[0].0, peer);
    }
    #[test] fn seed_url_resolution_defaults_and_disables() {
        assert_eq!(super::resolve_seed_url(None).as_deref(), Some(super::DEFAULT_BOOTSTRAP_SEED_URL));
        assert_eq!(super::resolve_seed_url(Some("off")), None);
        assert_eq!(super::resolve_seed_url(Some("none")), None);
        assert_eq!(super::resolve_seed_url(Some("  ")), None);
        assert_eq!(super::resolve_seed_url(Some("https://example.com/seeds.txt")).as_deref(), Some("https://example.com/seeds.txt"));
    }
    #[test] fn convergence_config_defaults_single_node_and_fails_closed_on_bad_values() {
        let local = PeerId::random();
        let (cluster, epoch, voters) =
            super::parse_convergence_config(None, None, None, &local).unwrap();
        assert_eq!((cluster, epoch), (1, 1));
        assert_eq!(voters, vec![local.to_string()]);
        // Multi-node cluster without quorum voters parses, but the gate
        // claim then fails closed (see convergence::tests).
        let (cluster, epoch, voters) =
            super::parse_convergence_config(Some("3"), Some("2"), None, &local).unwrap();
        assert_eq!((cluster, epoch, voters.len()), (3, 2, 1));
        let other = PeerId::random();
        let raw = format!("{local},{other},{local}");
        let (_, _, voters) =
            super::parse_convergence_config(Some("3"), None, Some(&raw), &local).unwrap();
        assert_eq!(voters.len(), 2, "duplicate voters are deduplicated");
        for (cluster, epoch, voters) in [
            (Some("0"), None, None),
            (Some("1025"), None, None),
            (Some("x"), None, None),
            (None, Some("0"), None),
            (None, Some("-1"), None),
            (None, None, Some("not-a-peer")),
        ] {
            assert!(
                super::parse_convergence_config(cluster, epoch, voters, &local).is_err(),
                "invalid convergence config must fail closed: {cluster:?} {epoch:?} {voters:?}"
            );
        }
    }

    #[test] fn flag_parser_accepts_only_binary_values() {
        assert!(super::parse_flag(None, "X", true).unwrap());
        assert!(!super::parse_flag(None, "X", false).unwrap());
        assert!(super::parse_flag(Some("1"), "X", false).unwrap());
        assert!(!super::parse_flag(Some("0"), "X", true).unwrap());
        assert!(super::parse_flag(Some("true"), "X", true).is_err());
    }

    #[test] fn per_peer_limit_is_bounded_and_defaults_to_existing_policy() {
        assert_eq!(super::parse_per_peer_limit(None).unwrap(), 4);
        for value in ["1", "2", "3", "4"] {
            assert_eq!(super::parse_per_peer_limit(Some(value)).unwrap(), value.parse::<u32>().unwrap());
        }
        for value in ["", "0", "5", "256", "-1", "1.0", " 1", "01"] {
            assert!(super::parse_per_peer_limit(Some(value)).is_err());
        }
    }

    #[test]
    fn transport_process_defaults_are_the_laptop_mesh_not_default_deny() {
        assert!(super::DEFAULT_MDNS_ENABLED);
        assert!(super::DEFAULT_UPNP_ENABLED);
        assert!(super::DEFAULT_HOLE_PUNCH_ENABLED);
        assert!(super::DEFAULT_AUTONAT_ENABLED);
        assert!(super::DEFAULT_AUTO_RELAY_ENABLED);
        assert!(!super::DEFAULT_RELAY_SERVER_ENABLED);
        assert!(!super::DEFAULT_E2EE_ENABLED);
        assert!(!super::DEFAULT_DELIVERY_RECEIPTS_ENABLED);
        assert_eq!(super::DEFAULT_MAX_CONNECTIONS_PER_PEER, 4);
        assert_eq!(super::DEFAULT_LISTEN_ADDR, "/ip4/0.0.0.0/tcp/0");
        assert!(super::EMBEDDED_BOOTSTRAP_SEEDS.is_empty());
        assert!(super::parse_flag(None, "OSIRIS_AUTONAT_ENABLED", super::DEFAULT_AUTONAT_ENABLED).unwrap());
        assert!(super::parse_flag(Some("0"), "OSIRIS_AUTONAT_ENABLED", super::DEFAULT_AUTONAT_ENABLED).unwrap() == false);
        assert!(super::parse_flag(Some("maybe"), "OSIRIS_UPNP_ENABLED", true).is_err());
        assert!(super::parse_mdns_enabled(Some("on")).is_err());
        assert!(super::parse_mdns_enabled(None).unwrap());
    }


    #[test]
    fn gossipsub_config_enables_application_validation() {
        // Regression: calling the Config getter and discarding the bool
        // left validate_messages=false, so the mesh forwarded garbage.
        assert!(super::gossipsub_config().unwrap().validate_messages());
    }

    #[test]
    fn forwarding_disposition_rejects_garbage_and_ignores_unadmitted_sources() {
        use libp2p::gossipsub::MessageAcceptance::{Accept, Ignore, Reject};
        let source = PeerId::random();
        let now = 1_800_000_000u64;
        let observation = serde_json::to_vec(&valid()).unwrap();
        let disposition = |topic: &str, data: &[u8], admitted: bool, e2ee: bool| {
            super::gossip_forwarding_disposition(topic, data, &source, admitted, e2ee, None, now, None)
        };
        assert_eq!(disposition(super::TOPIC_NAME, &observation, true, false), Accept);
        // Unadmitted source: not forwarded, but no P4 penalty against the
        // honest propagation peer that relayed it (see disposition docs).
        assert_eq!(disposition(super::TOPIC_NAME, &observation, false, false), Ignore);
        assert_eq!(disposition(super::KEY_BINDING_TOPIC_NAME, b"{}", false, false), Ignore);
        assert_eq!(disposition(super::TOPIC_NAME, &observation, true, true), Reject);
        assert_eq!(disposition(super::TOPIC_NAME, b"garbage", true, false), Reject);
        assert_eq!(disposition("osiris/unknown/1", &observation, true, false), Reject);
        // Legacy unbound revocation frames are handled locally but
        // never amplified through the mesh.
        assert_eq!(disposition(super::REVOCATION_TOPIC_NAME, br#"{"kind":"sync_request"}"#, true, false), Reject);
        assert_eq!(disposition(super::REVOCATION_TOPIC_NAME, b"{}", true, false), Reject);
        assert_eq!(disposition(super::KEY_BINDING_TOPIC_NAME, b"{}", true, false), Reject);
        assert_eq!(disposition(super::ENCRYPTED_TOPIC_NAME, b"{}", true, false), Reject);
        assert_eq!(disposition(super::RECEIPT_TOPIC, b"{}", true, false), Reject);
        assert_eq!(disposition(super::SHADOW_ADVISORY_TOPIC, b"{}", true, false), Reject);
        // A fresh, publisher-bound, paper-only advisory is forwarded;
        // the same frame from another source (spoof/replay) is not.
        let alert = osiris_p2p_node::spec_events::Alert::new(
            osiris_p2p_node::spec_events::Severity::Warning,
            "BTCUSDT", "paper-only alert: gap", vec!["oracle".into()], false,
        );
        let advisory = super::encode_shadow_advisory(&alert, &source.to_string(), now).unwrap();
        assert_eq!(disposition(super::SHADOW_ADVISORY_TOPIC, &advisory, true, false), Accept);
        assert_eq!(disposition(super::SHADOW_ADVISORY_TOPIC, &advisory, false, false), Ignore);
        assert_eq!(
            super::gossip_forwarding_disposition(
                super::SHADOW_ADVISORY_TOPIC, &advisory, &PeerId::random(), true, false, None, now, None),
            Reject
        );
    }

    #[test]
    fn forwarding_disposition_accepts_valid_binding_envelope_and_receipt() {
        use libp2p::{gossipsub::MessageAcceptance::{Accept, Reject}, identity};
        use osiris_p2p_node::delivery_receipt::create_receipt;
        use osiris_p2p_node::e2ee::{create_key_binding, encrypt_for_recipient, TransportKeyPair};
        let now = 1_800_000_000u64;
        let sender = identity::Keypair::generate_ed25519();
        let sender_peer = PeerId::from(sender.public());
        let transport = TransportKeyPair::generate();
        let binding = create_key_binding(&sender, &transport.public_key, 1, now - 10, now + 3600).unwrap();
        let binding_bytes = serde_json::to_vec(&binding).unwrap();
        assert_eq!(
            super::gossip_forwarding_disposition(super::KEY_BINDING_TOPIC_NAME, &binding_bytes, &sender_peer, true, true, None, now, None),
            Accept
        );
        // A binding published by someone else is not forwarded.
        assert_eq!(
            super::gossip_forwarding_disposition(super::KEY_BINDING_TOPIC_NAME, &binding_bytes, &PeerId::random(), true, true, None, now, None),
            Reject
        );
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_peer = PeerId::from(recipient.public());
        let recipient_transport = TransportKeyPair::generate();
        let envelope = encrypt_for_recipient(
            &sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key, 1,
            b"observation", now - 10, now + 3600,
        ).unwrap();
        let envelope_bytes = serde_json::to_vec(&envelope).unwrap();
        // Addressed to a third party: still forwarded through this node.
        assert_eq!(
            super::gossip_forwarding_disposition(super::ENCRYPTED_TOPIC_NAME, &envelope_bytes, &sender_peer, true, true, None, now, None),
            Accept
        );
        let receipt = create_receipt(
            &recipient, &sender_peer,
            &envelope.message_id,
            &format!("{:x}", Sha256::digest(&envelope_bytes)),
            now,
        ).unwrap();
        let receipt_bytes = serde_json::to_vec(&receipt).unwrap();
        assert_eq!(
            super::gossip_forwarding_disposition(super::RECEIPT_TOPIC, &receipt_bytes, &recipient_peer, true, true, None, now, None),
            Accept
        );
        assert_eq!(
            super::gossip_forwarding_disposition(super::RECEIPT_TOPIC, &receipt_bytes, &sender_peer, true, true, None, now, None),
            Reject
        );
    }


    #[test]
    fn forwarding_disposition_verifies_revocation_records_and_v2_binding() {
        use ed25519_dalek::{Signer, SigningKey};
        use libp2p::gossipsub::MessageAcceptance::{Accept, Reject};
        use osiris_p2p_node::revocation::{RevocationSyncMessage, SignedRevocationRecord};
        let now = 1_800_000_000u64;
        let hex = |bytes: &[u8]| bytes.iter().map(|b| format!("{b:02x}")).collect::<String>();
        let authority = SigningKey::from_bytes(&[7u8; 32]);
        let authority_hex = hex(authority.verifying_key().as_bytes());
        let revoked = PeerId::random();
        let mut record = SignedRevocationRecord {
            schema: "osiris.revocation.v1".into(),
            authority_key: authority_hex.clone(),
            peer_id: revoked.to_string(),
            sequence: 1,
            issued_at: now,
            reason_code: "operator_compromise".into(),
            signature: String::new(),
        };
        // Signing payload field order must match revocation::SigningPayload.
        let payload = format!(
            "{{\"schema\":\"{}\",\"authority_key\":\"{}\",\"peer_id\":\"{}\",\"sequence\":1,\"issued_at\":{now},\"reason_code\":\"operator_compromise\"}}",
            record.schema, record.authority_key, record.peer_id
        );
        record.signature = hex(&authority.sign(payload.as_bytes()).to_bytes());
        let source = PeerId::random();
        let disposition = |data: &[u8], from: &PeerId, auth: Option<&str>| {
            super::gossip_forwarding_disposition(
                super::REVOCATION_TOPIC_NAME, data, from, true, false, None, now, auth,
            )
        };
        let record_bytes = serde_json::to_vec(&RevocationSyncMessage::Record(record.clone())).unwrap();
        assert_eq!(disposition(&record_bytes, &source, Some(&authority_hex)), Accept);
        // No configured authority: cannot verify, do not amplify.
        assert_eq!(disposition(&record_bytes, &source, None), Reject);
        // Forged record (tampered after signing) is not amplified.
        let mut forged = record.clone();
        forged.sequence = 2;
        let forged_bytes = serde_json::to_vec(&RevocationSyncMessage::Record(forged)).unwrap();
        assert_eq!(disposition(&forged_bytes, &source, Some(&authority_hex)), Reject);
        // Legacy snapshot of even valid records is unbound: no forwarding.
        let snapshot = serde_json::to_vec(&RevocationSyncMessage::Snapshot(vec![record.clone()])).unwrap();
        assert_eq!(disposition(&snapshot, &source, Some(&authority_hex)), Reject);
        // V2 page bound to the authenticated responder forwards; the same
        // page republished by a third party does not.
        let page = serde_json::to_vec(&RevocationSyncMessage::SnapshotPageV2 {
            request_id: "a".repeat(64),
            requester_peer_id: PeerId::random().to_string(),
            responder_peer_id: source.to_string(),
            records: vec![record],
            next_cursor: None,
        }).unwrap();
        assert_eq!(disposition(&page, &source, Some(&authority_hex)), Accept);
        assert_eq!(disposition(&page, &PeerId::random(), Some(&authority_hex)), Reject);
        // V2 request must be bound to its authenticated requester.
        let request = serde_json::to_vec(&RevocationSyncMessage::SyncRequestPageV2 {
            request_id: "b".repeat(64),
            requester_peer_id: source.to_string(),
            after_peer_id: None,
        }).unwrap();
        assert_eq!(disposition(&request, &source, None), Accept);
        assert_eq!(disposition(&request, &PeerId::random(), None), Reject);
    }

    #[test]
    fn revocation_sync_responder_bounds_per_peer_and_global_responses() {
        let start = Instant::now();
        let mut responder = super::RevocationSyncResponder::new(start);
        let peer = PeerId::random();
        for _ in 0..super::SYNC_RESPONSES_PER_PEER {
            assert!(responder.allow(&peer, 1, start));
        }
        assert!(!responder.allow(&peer, 1, start));
        // Legacy full snapshots cost more of the same budget.
        let other = PeerId::random();
        assert!(responder.allow(&other, 16, start));
        // Global budget binds across Sybil requesters.
        let mut responder = super::RevocationSyncResponder::new(start);
        let mut allowed = 0;
        for _ in 0..100 {
            if responder.allow(&PeerId::random(), 16, start) { allowed += 1; }
        }
        assert_eq!(allowed, (super::SYNC_RESPONSES_GLOBAL / 16) as usize);
        // Window expiry restores service.
        assert!(responder.allow(&peer, 1, start + super::SYNC_RESPONSE_WINDOW));
    }

    #[test]
    fn revocation_sync_responder_requester_map_is_sybil_bounded() {
        // Fresh PeerIds are cheap: a flood inside one window must not
        // grow the tracked-requester map past its cap, denied or not.
        let start = Instant::now();
        let mut responder = super::RevocationSyncResponder::new(start);
        let first = PeerId::random();
        assert!(responder.allow(&first, 1, start));
        for _ in 0..(super::MAX_SYNC_REQUESTER_WINDOWS * 4) {
            responder.allow(&PeerId::random(), 1, start);
        }
        assert!(responder.peer_windows.len() <= super::MAX_SYNC_REQUESTER_WINDOWS);
        // An already-tracked requester is not evicted by the flood.
        assert!(responder.peer_windows.contains_key(&first));
        // After the window expires, pruning admits new requesters again.
        let later = start + super::SYNC_RESPONSE_WINDOW;
        assert!(responder.allow(&PeerId::random(), 1, later));
        assert!(responder.peer_windows.len() <= super::MAX_SYNC_REQUESTER_WINDOWS);
    }

    #[test]
    fn binding_accepted_logged_set_is_bounded_and_suppresses_at_capacity() {
        let mut logged = std::collections::HashSet::new();
        let peer = PeerId::random();
        assert!(super::note_binding_accepted_logged(&mut logged, peer));
        assert!(!super::note_binding_accepted_logged(&mut logged, peer));
        for _ in 0..(super::MAX_BINDING_ACCEPTED_LOGGED * 2) {
            super::note_binding_accepted_logged(&mut logged, PeerId::random());
        }
        assert_eq!(logged.len(), super::MAX_BINDING_ACCEPTED_LOGGED);
        // At capacity a new peer neither grows the set nor logs.
        assert!(!super::note_binding_accepted_logged(&mut logged, PeerId::random()));
        assert_eq!(logged.len(), super::MAX_BINDING_ACCEPTED_LOGGED);
    }

    #[test]
    fn discovery_addresses_reject_loopback_link_local_and_peer_mismatch() {
        let peer = PeerId::random();
        let other = PeerId::random();
        let addr = |raw: &str| raw.parse::<Multiaddr>().unwrap();
        assert!(super::discovery_address_allowed(&peer, &addr("/ip4/203.0.113.7/tcp/4001"), false));
        assert!(super::discovery_address_allowed(&peer, &addr("/ip4/192.168.1.20/tcp/4001"), false));
        assert!(!super::discovery_address_allowed(&peer, &addr("/ip4/127.0.0.1/tcp/2375"), false));
        assert!(super::discovery_address_allowed(&peer, &addr("/ip4/127.0.0.1/tcp/4001"), true));
        assert!(!super::discovery_address_allowed(&peer, &addr("/ip4/169.254.169.254/tcp/80"), false));
        assert!(!super::discovery_address_allowed(&peer, &addr("/ip4/0.0.0.0/tcp/4001"), true));
        assert!(!super::discovery_address_allowed(&peer, &addr("/ip6/::1/tcp/4001"), false));
        assert!(!super::discovery_address_allowed(&peer, &addr("/ip6/fe80::1/tcp/4001"), false));
        assert!(!super::discovery_address_allowed(&peer, &addr("/dns4/localhost/tcp/4001"), false));
        let mismatched = addr(&format!("/ip4/203.0.113.7/tcp/4001/p2p/{other}"));
        assert!(!super::discovery_address_allowed(&peer, &mismatched, true));
        let matched = addr(&format!("/ip4/203.0.113.7/tcp/4001/p2p/{peer}"));
        assert!(super::discovery_address_allowed(&peer, &matched, false));
        // Embedded-IPv4 IPv6 forms must not smuggle loopback or the
        // cloud-metadata address past the loopback/link-local check,
        // and unknown first protocols fail closed instead of open.
        for raw in [
            "/ip6/::ffff:127.0.0.1/tcp/2375",
            "/ip6/::ffff:169.254.169.254/tcp/80",
            "/ip6/64:ff9b::a9fe:a9fe/tcp/80",
            "/ip6/2002:7f00:1::/tcp/2375",
            "/ip4/0.0.0.1/tcp/2375",
            "/ip4/240.0.0.1/tcp/4001",
            "/ip6/fec0::1/tcp/4001",
            "/dnsaddr/node.example",
            "/memory/1234",
        ] {
            assert!(
                !super::discovery_address_allowed(&peer, &addr(raw), false),
                "accepted {raw}"
            );
        }
        // Local realms (mDNS/cache/connection endpoint) may still use
        // a mapped LAN address, but never an embedded loopback via
        // NAT64/6to4 translation forms.
        assert!(super::discovery_address_allowed(
            &peer,
            &addr("/ip6/::ffff:192.168.1.20/tcp/4001"),
            true
        ));
        assert!(!super::discovery_address_allowed(
            &peer,
            &addr("/ip6/64:ff9b::7f00:1/tcp/2375"),
            true
        ));
    }

    #[test]
    fn binding_refresh_gate_bounds_durable_writes() {
        use osiris_p2p_node::e2ee::KeyBindingRecord;
        let record = |issued_at: u64, expires_at: u64| KeyBindingRecord {
            schema: "osiris.p2p.key-binding.v1".into(),
            peer_id: "peer".into(),
            identity_public_key: "id".into(),
            transport_public_key: "transport".into(),
            key_epoch: 1,
            issued_at,
            expires_at,
            signature: "sig".into(),
        };
        let existing = record(10_000, 10_000 + 30 * 24 * 3600);
        assert!(super::binding_refresh_needed(None, &existing, 10_000));
        assert!(!super::binding_refresh_needed(Some(&existing), &record(10_001, existing.expires_at), 10_001));
        assert!(super::binding_refresh_needed(Some(&existing), &record(10_000 + 3601, existing.expires_at), 13_601));
        let mut rotated = record(10_001, existing.expires_at);
        rotated.key_epoch = 2;
        assert!(super::binding_refresh_needed(Some(&existing), &rotated, 10_001));
        // Near expiry, a refresh persists even without issued_at progress.
        assert!(super::binding_refresh_needed(
            Some(&existing),
            &record(10_001, existing.expires_at + 3600),
            existing.expires_at - 60,
        ));
    }

    #[test]
    fn kad_record_store_refuses_attacker_controlled_records() {
        use libp2p::kad::{store::RecordStore, ProviderRecord, Record, RecordKey as Key};
        use super::{MemoryStore, MemoryStoreConfig};
        let peer = PeerId::random();
        let mut store = MemoryStore::with_config(peer, MemoryStoreConfig {
            max_records: 0,
            max_value_bytes: 0,
            max_provided_keys: 0,
            max_providers_per_key: 0,
        });
        let key = Key::new(&b"key".to_vec());
        assert!(store.put(Record {
            key: key.clone(),
            value: vec![1u8; 1024],
            publisher: Some(peer),
            expires: None,
        }).is_err());
        assert!(store.add_provider(ProviderRecord {
            key,
            provider: peer,
            expires: None,
            addresses: Vec::new(),
        }).is_err());
    }

    #[tokio::test]
    async fn bounded_stdin_reader_caps_lines_and_recovers() {
        let mut input = Vec::new();
        input.extend_from_slice(b"first\n");
        input.extend(std::iter::repeat(b'x').take(super::MAX_OBSERVATION_BYTES + 100));
        input.extend_from_slice(b"\nsecond\n");
        input.extend_from_slice(b"\xff\xfe\n");
        input.extend_from_slice(b"tail-without-newline");
        let (tx, mut rx) = mpsc::channel(16);
        super::read_bounded_lines(BufReader::new(std::io::Cursor::new(input)), tx).await;
        let mut kinds = Vec::new();
        while let Some(line) = rx.recv().await {
            kinds.push(match line {
                super::StdinLine::Line(text) => format!("line:{}", text.trim()),
                super::StdinLine::Oversized => "oversized".to_owned(),
                super::StdinLine::InvalidUtf8 => "invalid".to_owned(),
            });
        }
        assert_eq!(kinds, ["line:first", "oversized", "line:second", "invalid", "line:tail-without-newline"]);
    }

    #[test]
    fn discovery_dials_are_denied_before_transport_for_non_allowlisted_peers() {
        use libp2p::swarm::{ConnectionId, NetworkBehaviour};
        use libp2p::core::Endpoint;
        use std::collections::HashSet;
        let trusted = PeerId::random();
        let unknown = PeerId::random();
        let mut policy = super::connection_allowlist(&Some(HashSet::from([trusted])));
        let dial = |p: &mut _, peer| NetworkBehaviour::handle_pending_outbound_connection(
            p, ConnectionId::new_unchecked(1), Some(peer), &[], Endpoint::Dialer);
        assert!(dial(&mut policy, unknown).is_err());
        assert!(dial(&mut policy, trusted).is_ok());
        let mut open = super::connection_allowlist(&None);
        assert!(dial(&mut open, unknown).is_ok());
    }
}

#[derive(NetworkBehaviour)]
#[behaviour(to_swarm = "BehaviourEvent")]
struct Behaviour {
    // First: deny excess/internal dials before other behaviours allocate.
    net_guard: net_guard::Behaviour,
    peer_allowlist: Toggle<allow_block_list::Behaviour<allow_block_list::AllowedPeers>>,
    peer_blocklist: allow_block_list::Behaviour<allow_block_list::BlockedPeers>,
    gossipsub: gossipsub::Behaviour,
    kademlia: kad::Behaviour<MemoryStore>,
    mdns: Toggle<mdns::tokio::Behaviour>,
    identify: identify::Behaviour,
    relay: relay::client::Behaviour,
    // Every node can optionally serve as a relay for others. With many nodes
    // opted in, the mesh needs no dedicated relay VPS.
    relay_server: Toggle<relay::Behaviour>,
    autonat: Toggle<autonat::Behaviour>,
    // NAT-to-NAT direct connections via relayed signalling (DCUtR).
    dcutr: Toggle<dcutr::Behaviour>,
    // Ask the home router for a public port mapping so a laptop node becomes
    // reachable without any manual firewall rule.
    upnp: Toggle<upnp::tokio::Behaviour>,
    connection_limits: connection_limits::Behaviour,
}

#[derive(Debug)]
enum BehaviourEvent {
    Gossipsub(gossipsub::Event),
    Kademlia(kad::Event),
    Mdns(mdns::Event),
    Identify(identify::Event),
    Relay(relay::client::Event),
    RelayServer(relay::Event),
    Autonat(autonat::Event),
    Dcutr(dcutr::Event),
    Upnp(upnp::Event),
}

impl From<gossipsub::Event> for BehaviourEvent {
    fn from(event: gossipsub::Event) -> Self { Self::Gossipsub(event) }
}
impl From<kad::Event> for BehaviourEvent {
    fn from(event: kad::Event) -> Self { Self::Kademlia(event) }
}
impl From<mdns::Event> for BehaviourEvent {
    fn from(event: mdns::Event) -> Self { Self::Mdns(event) }
}
impl From<identify::Event> for BehaviourEvent {
    fn from(event: identify::Event) -> Self { Self::Identify(event) }
}

impl From<relay::client::Event> for BehaviourEvent {
    fn from(event: relay::client::Event) -> Self { Self::Relay(event) }
}

impl From<relay::Event> for BehaviourEvent {
    fn from(event: relay::Event) -> Self { Self::RelayServer(event) }
}

impl From<autonat::Event> for BehaviourEvent {
    fn from(event: autonat::Event) -> Self { Self::Autonat(event) }
}

impl From<dcutr::Event> for BehaviourEvent {
    fn from(event: dcutr::Event) -> Self { Self::Dcutr(event) }
}

impl From<upnp::Event> for BehaviourEvent {
    fn from(event: upnp::Event) -> Self { Self::Upnp(event) }
}
impl From<std::convert::Infallible> for BehaviourEvent {
    fn from(event: std::convert::Infallible) -> Self { match event {} }
}

fn write_node_identity(path: &PathBuf) -> Result<identity::Keypair, Box<dyn Error>> {
    let key = identity::Keypair::generate_ed25519();
    let encoded = key.to_protobuf_encoding()?;
    write_new_private_file(path, &encoded)?;
    Ok(key)
}

fn load_or_create_identity() -> Result<identity::Keypair, Box<dyn Error>> {
    let path = optional_env_path("OSIRIS_NODE_KEY")?
        .unwrap_or_else(|| PathBuf::from(".osiris-node-key"));
    let rotate = match env::var("OSIRIS_ROTATE_NODE_KEY") {
        Ok(value) if value == "1" => true,
        Ok(value) if value == "0" => false,
        Ok(_) => return Err("OSIRIS_ROTATE_NODE_KEY must be 0 or 1".into()),
        Err(env::VarError::NotPresent) => false,
        Err(error) => return Err(error.into()),
    };

    if path.exists() && !rotate {
        let encoded = read_private_file(&path)?;
        return Ok(identity::Keypair::from_protobuf_encoding(&encoded)?);
    }
    if rotate && !path.exists() {
        return Err("identity rotation requested but OSIRIS_NODE_KEY does not exist".into());
    }

    if rotate {
        let old_key = identity::Keypair::from_protobuf_encoding(&read_private_file(&path)?)?;
        let old_peer = PeerId::from(old_key.public());
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        let mut backup_name = path.as_os_str().to_os_string();
        backup_name.push(format!(".backup-{timestamp}"));
        let backup = PathBuf::from(backup_name);
        if backup.exists() {
            return Err(format!("identity backup already exists: {}", backup.display()).into());
        }
        fs::rename(&path, &backup)?;
        match write_node_identity(&path) {
            Ok(new_key) => {
                let new_peer = PeerId::from(new_key.public());
                emit!("identity_rotated old_peer={old_peer} new_peer={new_peer} backup={}", backup.display());
                return Ok(new_key);
            }
            Err(error) => {
                let _ = fs::rename(&backup, &path);
                return Err(error);
            }
        }
    }

    let key = write_node_identity(&path)?;
    eprintln!("Created node identity at {} (keep this file private)", path.display());
    Ok(key)
}


fn load_or_create_transport_key() -> Result<TransportKeyPair, Box<dyn Error>> {
    let path = optional_env_path("OSIRIS_TRANSPORT_KEY")?
        .unwrap_or_else(|| PathBuf::from(".osiris-transport-key"));
    if path.exists() {
        // read_private_file refuses group/other-readable key files;
        // Zeroizing scrubs the buffer on drop (#323).
        let bytes = zeroize::Zeroizing::new(read_private_file(&path)?);
        let key: [u8; 32] = bytes.as_slice().try_into()
            .map_err(|_| "transport key file must contain exactly 32 bytes")?;
        return Ok(TransportKeyPair::from_private_bytes(zeroize::Zeroizing::new(key)));
    }
    let key = TransportKeyPair::generate();
    // write_new_private_file creates with mode 0600 from the first byte.
    write_new_private_file(&path, &*key.private_bytes())?;
    Ok(key)
}

fn revocation_request_id(peer_id: &PeerId, cursor: Option<&str>) -> String {
    let now = SystemTime::now().duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_nanos()).unwrap_or_default();
    let material = format!("osiris.revocation.request.v2|{peer_id}|{now}|{}", cursor.unwrap_or(""));
    format!("{:x}", Sha256::digest(material.as_bytes()))
}

/// One outstanding revocation-sync request.
///
/// A request published to the gossip mesh is answered by *every*
/// subscribed peer with a registry, not just the peer that prompted it:
/// in a three-node swarm the empty page from a peer with no records
/// races the authority's page carrying the revocation. Consuming the
/// request on the first response therefore rejected the legitimate
/// page as unmatched and the revocation never applied. Instead the
/// request stays pending for its TTL and each distinct responder is
/// admitted once (a replayed page from the same responder is still
/// rejected). When the request was prompted by a specific peer
/// subscribing (or by a page cursor from a specific responder), only
/// that peer's response is admitted, and a response from anyone else
/// neither applies nor consumes the request.
struct PendingRevocationRequest {
    created: Instant,
    expected_responder: Option<PeerId>,
    responders: HashSet<PeerId>,
}

fn remember_revocation_request(
    pending: &mut HashMap<String, PendingRevocationRequest>,
    request_id: String,
    expected_responder: Option<PeerId>,
) {
    let now = Instant::now();
    pending.retain(|_, request| now.duration_since(request.created) <= REVOCATION_REQUEST_TTL);
    if pending.len() >= MAX_PENDING_REVOCATION_REQUESTS {
        if let Some(oldest) = pending.iter().min_by_key(|(_, request)| request.created).map(|(id, _)| id.clone()) {
            pending.remove(&oldest);
        }
    }
    pending.insert(request_id, PendingRevocationRequest {
        created: now, expected_responder, responders: HashSet::new(),
    });
}

/// Admit one response page for a pending request. Returns false for an
/// unknown/expired request, a responder other than the expected peer,
/// a replay from a responder already admitted, or a responder set at
/// capacity. Admission is recorded only on success, so a rejected
/// page never consumes the request for the legitimate responder.
fn admit_revocation_response(
    pending: &mut HashMap<String, PendingRevocationRequest>,
    request_id: &str,
    responder: PeerId,
) -> bool {
    let Some(request) = pending.get_mut(request_id) else { return false };
    if let Some(expected) = request.expected_responder {
        if expected != responder {
            return false;
        }
    }
    if request.responders.len() >= MAX_REVOCATION_RESPONDERS_PER_REQUEST {
        return false;
    }
    request.responders.insert(responder)
}

/// Operator intervals fail closed like the 0/1 flags: a typo must not
/// silently become the default. Values are clamped to the safe range.
fn parse_interval_secs(
    raw: Option<&str>,
    setting: &str,
    default: u64,
    min: u64,
    max: u64,
) -> Result<u64, Box<dyn Error>> {
    match raw {
        None => Ok(default),
        Some(value) => value
            .trim()
            .parse::<u64>()
            .map(|parsed| parsed.clamp(min, max))
            .map_err(|_| format!("{setting} must be a whole number of seconds").into()),
    }
}

fn parse_per_peer_limit(raw: Option<&str>) -> Result<u32, Box<dyn Error>> {
    match raw {
        None | Some("4") => Ok(DEFAULT_MAX_CONNECTIONS_PER_PEER),
        Some("1") => Ok(1), Some("2") => Ok(2), Some("3") => Ok(3),
        _ => Err("OSIRIS_MAX_CONNECTIONS_PER_PEER must be 1, 2, 3 or 4".into()),
    }
}

fn connection_allowlist(trusted: &Option<HashSet<PeerId>>)
    -> Toggle<allow_block_list::Behaviour<allow_block_list::AllowedPeers>>
{
    trusted.as_ref().map(|peers| {
        let mut policy = allow_block_list::Behaviour::default();
        for peer in peers { policy.allow_peer(*peer); }
        policy
    }).into()
}

fn peer_id_from_multiaddr(address: &Multiaddr) -> Option<PeerId> {
    address.iter().filter_map(|protocol| match protocol {
        libp2p::multiaddr::Protocol::P2p(peer_id) => Some(peer_id),
        _ => None,
    }).last()
}

fn parse_external_addresses(raw: Option<&str>) -> Result<Vec<Multiaddr>, Box<dyn Error>> {
    let Some(raw) = raw else {
        return Ok(Vec::new());
    };

    let mut addresses = Vec::new();
    for entry in raw.split(',').map(str::trim).filter(|entry| !entry.is_empty()) {
        // Operator config is still bounded input: cap the advertised
        // set like every peer-supplied external-address set.
        if addresses.len() >= 16 {
            return Err("too many external addresses (maximum 16)".into());
        }
        let address: Multiaddr = entry.parse()?;
        use libp2p::multiaddr::Protocol;
        let has_tcp = address
            .iter()
            .any(|protocol| matches!(protocol, Protocol::Tcp(port) if port != 0));
        let has_peer_id = peer_id_from_multiaddr(&address).is_some();
        let has_circuit = address
            .iter()
            .any(|protocol| matches!(protocol, Protocol::P2pCircuit));
        let host_unusable = match address.iter().next() {
            Some(Protocol::Ip4(ip)) => ip.is_unspecified() || ip.is_multicast(),
            Some(Protocol::Ip6(ip)) => ip.is_unspecified() || ip.is_multicast(),
            _ => false,
        };
        if !has_tcp || has_peer_id || has_circuit || host_unusable {
            return Err(format!(
                "external address must contain a non-zero TCP transport, a usable host, and must not contain /p2p/<peer-id> or /p2p-circuit: {address}"
            ).into());
        }
        if !addresses.contains(&address) {
            addresses.push(address);
        }
    }
    Ok(addresses)
}

/// Built-in fallback bootstrap entries, used only when the operator has
/// configured nothing else. The community seed file below is the maintained
/// public entry point; keep embedded seeds empty until well-known public
/// OSIRIS peers exist.
const EMBEDDED_BOOTSTRAP_SEEDS: &[&str] = &[];
const MAX_SEED_FILE_BYTES: u64 = 65_536;
const MAX_SEED_PEERS: usize = 128;
const DEFAULT_BOOTSTRAP_SEED_URL: &str =
    "https://raw.githubusercontent.com/Osiris6900/osiris-eye/main/deploy/p2p/bootstrap-peers.txt";

/// Process defaults for the core node. These are the laptop-mesh defaults,
/// not a default-deny posture. `docs/P2P_TRANSPORT_THREAT_MODEL.md` records
/// the operator profile that turns the optional exposures off. Do not flip
/// these constants without that document and a regression test.
const DEFAULT_MDNS_ENABLED: bool = true;
const DEFAULT_UPNP_ENABLED: bool = true;
const DEFAULT_HOLE_PUNCH_ENABLED: bool = true;
const DEFAULT_AUTONAT_ENABLED: bool = true;
const DEFAULT_RELAY_SERVER_ENABLED: bool = false;
const DEFAULT_AUTO_RELAY_ENABLED: bool = true;
const DEFAULT_RELAY_ONLY_ENABLED: bool = false;
const DEFAULT_E2EE_ENABLED: bool = false;
const DEFAULT_DELIVERY_RECEIPTS_ENABLED: bool = false;
const DEFAULT_LISTEN_ADDR: &str = "/ip4/0.0.0.0/tcp/0";
const DEFAULT_MAX_CONNECTIONS_PER_PEER: u32 = 4;

/// A reservation endpoint must identify the relay, not an application recipient.
/// Circuit recipient addresses belong in OSIRIS_BOOTSTRAP_PEERS instead.
fn parse_relay_address(raw: Option<&str>) -> Result<Option<(PeerId, Multiaddr)>, Box<dyn Error>> {
    let Some(raw) = raw else { return Ok(None); };
    let address: Multiaddr = raw.parse()?;
    let protocols: Vec<_> = address.iter().collect();
    let valid_host = matches!(protocols.first(), Some(libp2p::multiaddr::Protocol::Ip4(_))
        | Some(libp2p::multiaddr::Protocol::Ip6(_)));
    let valid_port = matches!(protocols.get(1), Some(libp2p::multiaddr::Protocol::Tcp(port)) if *port != 0);
    if protocols.len() != 3 || !valid_host || !valid_port {
        return Err("OSIRIS_RELAY_ADDRESS must be /ip4/<ip>/tcp/<port>/p2p/<relay-id> or /ip6/<ip>/tcp/<port>/p2p/<relay-id>".into());
    }
    let Some(libp2p::multiaddr::Protocol::P2p(peer)) = protocols.last() else {
        return Err("OSIRIS_RELAY_ADDRESS must end in /p2p/<relay-id>".into());
    };
    Ok(Some((*peer, address)))
}

/// Comma-separated relay list. Failover across several relays keeps the node
/// reachable even when any single relay dies.
fn parse_relay_addresses(raw: Option<&str>) -> Result<Vec<(PeerId, Multiaddr)>, Box<dyn Error>> {
    let Some(raw) = raw else { return Ok(Vec::new()); };
    let mut relays: Vec<(PeerId, Multiaddr)> = Vec::new();
    for entry in raw.split(',').map(str::trim).filter(|entry| !entry.is_empty()) {
        let (peer, address) = parse_relay_address(Some(entry))?
            .ok_or("relay address entry unexpectedly empty")?;
        if relays.iter().any(|(known, _)| *known == peer) { continue; }
        if relays.len() >= 16 { return Err("at most 16 relay addresses are supported".into()); }
        relays.push((peer, address));
    }
    Ok(relays)
}

fn relay_readiness(relay_addresses: &[(PeerId, Multiaddr)], active: &HashSet<PeerId>) -> Option<bool> {
    if relay_addresses.is_empty() { None } else { Some(!active.is_empty()) }
}

/// The relay peer named by a circuit address
/// (`.../p2p/<relay>/p2p-circuit/p2p/<recipient>`), if any.
fn circuit_relay_peer(address: &Multiaddr) -> Option<PeerId> {
    let mut last_peer = None;
    for protocol in address.iter() {
        match protocol {
            libp2p::multiaddr::Protocol::P2p(peer) => last_peer = Some(peer),
            libp2p::multiaddr::Protocol::P2pCircuit => return last_peer,
            _ => {}
        }
    }
    None
}

/// Relay-only admission for one established connection. Disabling hole
/// punching does not stop DHT/bootstrap query dials from using
/// identify-learned direct addresses, so on one host or LAN a relay
/// outage silently becomes a direct connection and relay-failure
/// evidence is masked. With `OSIRIS_RELAY_ONLY=1` only relayed peer
/// connections and the direct hop to a relay itself are admitted.
fn relay_only_allows_connection(enabled: bool, relayed: bool, is_relay_peer: bool) -> bool {
    !enabled || relayed || is_relay_peer
}

const PENDING_DIAL_TTL: Duration = Duration::from_secs(60);
const RELAY_RESERVATION_COOLDOWN: Duration = Duration::from_secs(30 * 60);
const MAX_RECONNECT_DIALS_PER_TICK: usize = 8;
const MAX_PENDING_OUTGOING: usize = 32;

fn startup_rejoin_limit(already_dialed: usize, requested: usize, pending_outgoing_cap: usize) -> usize {
    requested.min(pending_outgoing_cap.saturating_sub(already_dialed))
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RelayMaintainAction { Dial, RequestReservation, Hold }

#[derive(Clone, Copy, Debug)]
struct RelayLinkView {
    allowed: bool,
    connected: bool,
    pending_dial: bool,
    has_listener: bool,
    reservation_refused: bool,
    hop_capable: bool,
}

/// Next reconnect-tick action for one configured relay.
/// A disconnected relay is dialed even during a reservation cooldown.
/// Once connected, reservation listen_on is repeated only for peers that
/// advertise hop and are outside the Unsupported cooldown. The tick never
/// opens a second dial to a relay that is already connected.
fn relay_maintain_action(view: RelayLinkView) -> RelayMaintainAction {
    if !view.allowed { return RelayMaintainAction::Hold; }
    if !view.connected {
        return if view.pending_dial { RelayMaintainAction::Hold } else { RelayMaintainAction::Dial };
    }
    if view.has_listener || view.reservation_refused || !view.hop_capable {
        RelayMaintainAction::Hold
    } else {
        RelayMaintainAction::RequestReservation
    }
}

fn expire_pending_dials(pending: &mut HashMap<PeerId, Instant>, now: Instant) -> Vec<PeerId> {
    let mut expired: Vec<PeerId> = pending.iter()
        .filter(|(_, started)| now.saturating_duration_since(**started) >= PENDING_DIAL_TTL)
        .map(|(peer, _)| *peer)
        .collect();
    expired.sort();
    for peer in &expired { pending.remove(peer); }
    expired
}

#[derive(Clone, Copy, Debug)]
struct ReconnectFailure {
    attempts: u32,
    resume_after_tick: u64,
}

/// How many upcoming reconnect ticks to skip after this failure.
/// The sequence is 1, 2, 4, then 8 ticks. The reconnect timer is at least
/// 5 seconds, so a shorter wall-clock delay would already have expired
/// before the next tick. A success clears the entry.
fn reconnect_skip_ticks(attempts: u32) -> u32 {
    1u32 << attempts.saturating_sub(1).min(3)
}

/// Only dials this node initiated from the reconnect tick may feed the
/// reconnect backoff. DHT bootstrap/walk queries dial configured peers
/// on their own, often at identify-learned addresses that are
/// unreachable from here; counting those failures escalated the skip
/// window to 8 ticks and blocked the configured-address redial long
/// after the peer came back (2026-12-24 restart drill).
fn take_reconnect_dial(in_flight: &mut HashSet<PeerId>, peer: &PeerId) -> bool {
    in_flight.remove(peer)
}

fn record_reconnect_failure(failures: &mut HashMap<PeerId, ReconnectFailure>, peer: PeerId, observed_tick: u64) -> (u32, u32) {
    let attempts = failures.get(&peer).map(|failure| failure.attempts.saturating_add(1)).unwrap_or(1);
    let skips = reconnect_skip_ticks(attempts);
    let resume_after_tick = observed_tick.saturating_add(u64::from(skips));
    failures.insert(peer, ReconnectFailure { attempts, resume_after_tick });
    (attempts, skips)
}

fn reconnect_backoff_active(failures: &HashMap<PeerId, ReconnectFailure>, peer: &PeerId, tick: u64) -> bool {
    failures.get(peer).is_some_and(|failure| tick <= failure.resume_after_tick)
}

/// Kademlia's bootstrap query dials peers on its own. Skip it only when
/// every currently disconnected configured bootstrap is inside its skip
/// window. An empty input means nobody is down, so the refresh may run.
fn bootstrap_refresh_blocked(down_peers_in_backoff: impl IntoIterator<Item = bool>) -> bool {
    let mut saw_down_peer = false;
    for in_backoff in down_peers_in_backoff {
        saw_down_peer = true;
        if !in_backoff { return false; }
    }
    saw_down_peer
}

/// Choose which configured peers to dial on this reconnect tick.
/// Relays come before bootstrap peers. The cursor rotates so a full list
/// cannot be starved by the peers at the front. `cap` zero dials nobody.
fn schedule_reconnect_dials(relays: &[PeerId], bootstraps: &[PeerId], cap: usize, cursor: usize) -> (Vec<PeerId>, usize) {
    let mut ordered = Vec::new();
    for peer in relays.iter().chain(bootstraps.iter()) {
        if !ordered.contains(peer) { ordered.push(*peer); }
    }
    if ordered.is_empty() || cap == 0 { return (Vec::new(), 0); }
    let start = cursor % ordered.len();
    let take = cap.min(ordered.len());
    let selected = (0..take).map(|offset| ordered[(start + offset) % ordered.len()]).collect();
    ((selected), (start + take) % ordered.len())
}

fn emit_diagnostic_lines(lines: Vec<String>) {
    for line in lines { emit!("{line}"); }
}

#[cfg(unix)]
type TerminateSignal = tokio::signal::unix::Signal;
#[cfg(not(unix))]
struct TerminateSignal;

#[cfg(unix)]
fn install_terminate() -> Result<TerminateSignal, Box<dyn Error>> {
    Ok(tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?)
}
#[cfg(not(unix))]
fn install_terminate() -> Result<TerminateSignal, Box<dyn Error>> { Ok(TerminateSignal) }

async fn wait_shutdown(terminate: &mut TerminateSignal) -> &'static str {
    #[cfg(unix)]
    {
        tokio::select! {
            _ = tokio::signal::ctrl_c() => "ctrl_c",
            _ = terminate.recv() => "sigterm",
        }
    }
    #[cfg(not(unix))]
    {
        let _ = terminate;
        let _ = tokio::signal::ctrl_c().await;
        "ctrl_c"
    }
}

fn parse_mdns_enabled(raw: Option<&str>) -> Result<bool, Box<dyn Error>> {
    match raw {
        None => Ok(DEFAULT_MDNS_ENABLED),
        Some("1") => Ok(true),
        Some("0") => Ok(false),
        _ => Err("OSIRIS_MDNS_ENABLED must be 0 or 1".into()),
    }
}

fn parse_bootstrap_peers(raw: Option<&str>) -> Result<Vec<(PeerId, Multiaddr)>, Box<dyn Error>> {
    let Some(raw) = raw else { return Ok(Vec::new()); };
    let mut peers = Vec::new();
    for entry in raw.split(',').map(str::trim).filter(|entry| !entry.is_empty()) {
        let address: Multiaddr = entry.parse()?;
        let peer = match address.iter().last() {
            Some(libp2p::multiaddr::Protocol::P2p(peer)) => peer,
            _ => return Err("bootstrap multiaddr must end with /p2p/<peer-id>".into()),
        };
        if !peers.iter().any(|(known, _)| *known == peer) {
            if peers.len() >= 128 { return Err("at most 128 bootstrap peers are supported".into()); }
            peers.push((peer, address));
        }
    }
    Ok(peers)
}

fn admits(
    peer: &PeerId,
    trusted: &Option<HashSet<PeerId>>,
    revoked: &Option<HashSet<PeerId>>,
    trust: &peer_trust::PeerTrust,
) -> bool {
    trust.admits(peer, is_peer_allowed(peer, trusted, revoked))
}

fn record_trust(
    trust: &mut peer_trust::PeerTrust,
    swarm: &mut Swarm<Behaviour>,
    peer_cache: &PeerCache,
    revoked: &Option<HashSet<PeerId>>,
    peer: PeerId,
    result: Result<peer_trust::TrustEffect, peer_trust::TrustError>,
) {
    match result {
        Ok(effect) => enforce_trust_effect(swarm, peer_cache, revoked, trust, peer, effect),
        Err(error) => emit!("peer_trust_observation_rejected peer={peer} error={error}"),
    }
}

fn enforce_trust_effect(
    swarm: &mut Swarm<Behaviour>,
    peer_cache: &PeerCache,
    revoked: &Option<HashSet<PeerId>>,
    trust: &peer_trust::PeerTrust,
    peer: PeerId,
    effect: peer_trust::TrustEffect,
) {
    match effect {
        peer_trust::TrustEffect::Unchanged => {}
        peer_trust::TrustEffect::Quarantined => {
            let reason = trust.reason(&peer).map(peer_trust::QuarantineReason::as_str).unwrap_or("unspecified");
            swarm.behaviour_mut().peer_blocklist.block_peer(peer);
            let _ = swarm.disconnect_peer_id(peer);
            if let Err(error) = peer_cache.remove(&peer.to_string()) {
                emit!("peer_trust_cache_removal_deferred peer={peer} error={error}");
            }
            emit!("peer_quarantined peer={peer} reason={reason} scope=process-local multi_host_measured=false");
        }
        peer_trust::TrustEffect::Released => {
            if revoked.as_ref().is_some_and(|set| set.contains(&peer)) {
                emit!("peer_trust_release_suppressed peer={peer} reason=still_revoked");
                return;
            }
            swarm.behaviour_mut().peer_blocklist.unblock_peer(peer);
            emit!("peer_quarantine_released peer={peer} scope=process-local multi_host_measured=false");
        }
    }
}

/// Restart rejoin plan: cached peers are dialled again only if they are not
/// already covered by static config and still pass live trust/revocation
/// and quarantine policy. The cache is discovery data, never an authorization source.
fn plan_rejoin_dials(
    cached_peers: &[CachedPeer],
    self_peer: &PeerId,
    bootstrap_peers: &[(PeerId, Multiaddr)],
    relay_addresses: &[(PeerId, Multiaddr)],
    trusted_peers: &Option<HashSet<PeerId>>,
    revoked_peers: &Option<HashSet<PeerId>>,
    quarantined: &HashSet<PeerId>,
    dial_limit: usize,
) -> Vec<(PeerId, Vec<Multiaddr>)> {
    let mut plan = Vec::new();
    for cached in cached_peers {
        if plan.len() >= dial_limit { break; }
        let Ok(candidate) = cached.peer_id.parse::<PeerId>() else { continue; };
        if candidate == *self_peer { continue; }
        if bootstrap_peers.iter().any(|(peer, _)| *peer == candidate) { continue; }
        if relay_addresses.iter().any(|(peer, _)| *peer == candidate) { continue; }
        if quarantined.contains(&candidate) || !is_peer_allowed(&candidate, trusted_peers, revoked_peers) { continue; }
        let addresses: Vec<Multiaddr> = cached.addresses.iter()
            .filter_map(|raw| raw.parse::<Multiaddr>().ok())
            .filter(|address| discovery_address_allowed(&candidate, address, true))
            .take(4)
            .collect();
        if addresses.is_empty() { continue; }
        plan.push((candidate, addresses));
    }
    plan
}

fn optional_env(name: &str) -> Result<Option<String>, Box<dyn Error>> {
    match env::var(name) {
        Ok(value) => Ok(Some(value)),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(error) => Err(format!("{name} must be valid Unicode: {error}").into()),
    }
}

/// Convergence writer-fence configuration (#375/#397/#398/#378 wiring).
///
/// Defaults are the single-node same-host deployment: cluster of one,
/// epoch 1, the local peer as sole voter. Configuring a larger cluster
/// requires explicit quorum voters (`OSIRIS_CONVERGENCE_VOTERS`, comma
/// separated peer ids); without a strict majority the gate claim fails
/// and receipt commits fail closed instead of silently degrading to a
/// single writer. Invalid values are startup errors, never defaults.
fn parse_convergence_config(
    cluster_raw: Option<&str>,
    epoch_raw: Option<&str>,
    voters_raw: Option<&str>,
    local_peer: &PeerId,
) -> Result<(usize, u64, Vec<String>), Box<dyn Error>> {
    let cluster_size = match cluster_raw.map(str::trim) {
        None => 1,
        Some(raw) => raw
            .parse::<usize>()
            .ok()
            .filter(|size| (1..=1024).contains(size))
            .ok_or("OSIRIS_CONVERGENCE_CLUSTER_SIZE must be 1..=1024")?,
    };
    let epoch = match epoch_raw.map(str::trim) {
        None => 1,
        Some(raw) => raw
            .parse::<u64>()
            .ok()
            .filter(|epoch| *epoch > 0)
            .ok_or("OSIRIS_CONVERGENCE_EPOCH must be a positive integer")?,
    };
    let voters = match voters_raw.map(str::trim) {
        None | Some("") => vec![local_peer.to_string()],
        Some(raw) => {
            let mut voters: Vec<String> = Vec::new();
            for entry in raw.split(',').map(str::trim).filter(|entry| !entry.is_empty()) {
                let voter: PeerId = entry
                    .parse()
                    .map_err(|_| "OSIRIS_CONVERGENCE_VOTERS must be comma-separated peer ids")?;
                let voter = voter.to_string();
                if !voters.contains(&voter) {
                    voters.push(voter);
                }
            }
            if voters.is_empty() || voters.len() > 1024 {
                return Err("OSIRIS_CONVERGENCE_VOTERS must name 1..=1024 voters".into());
            }
            voters
        }
    };
    Ok((cluster_size, epoch, voters))
}

fn parse_flag(raw: Option<&str>, setting: &str, default: bool) -> Result<bool, Box<dyn Error>> {
    match raw.map(str::trim) {
        None => Ok(default),
        Some("1") => Ok(true),
        Some("0") => Ok(false),
        _ => Err(format!("{setting} must be 0 or 1").into()),
    }
}

/// Seed list format: one multiaddress per line, `#` comments allowed, every
/// entry must end in /p2p/<peer-id>. Invalid lines are skipped so a partially
/// corrupt community file can never block startup.
fn parse_seed_list(body: &str) -> Vec<(PeerId, Multiaddr)> {
    let mut peers = Vec::new();
    for line in body.lines().map(str::trim) {
        if line.is_empty() || line.starts_with('#') { continue; }
        let Ok(address) = line.parse::<Multiaddr>() else { continue; };
        let peer = match address.iter().last() {
            Some(libp2p::multiaddr::Protocol::P2p(peer)) => peer,
            _ => continue,
        };
        if peers.iter().any(|(known, _)| *known == peer) { continue; }
        if peers.len() >= MAX_SEED_PEERS { break; }
        peers.push((peer, address));
    }
    peers
}

fn resolve_seed_url(raw: Option<&str>) -> Option<String> {
    match raw.map(str::trim) {
        None => Some(DEFAULT_BOOTSTRAP_SEED_URL.to_owned()),
        Some("") | Some("off") | Some("none") => None,
        Some(url) => Some(url.to_owned()),
    }
}

/// Fetch the community seed file. HTTPS only, no redirects, strict size cap.
/// Runs inside tokio::task::spawn_blocking at the call site.
fn fetch_seed_list(url: &str, timeout: Duration) -> Result<String, Box<dyn Error + Send + Sync>> {
    use std::io::Read as _;
    if !url.starts_with("https://") {
        return Err("bootstrap seed URL must use https://".into());
    }
    let agent = ureq::AgentBuilder::new().redirects(0).timeout(timeout).build();
    let response = agent.get(url).set("user-agent", "osiris-eye-node").call()?;
    let mut body = String::new();
    response.into_reader().take(MAX_SEED_FILE_BYTES + 1).read_to_string(&mut body)?;
    if body.len() as u64 > MAX_SEED_FILE_BYTES {
        return Err("bootstrap seed file exceeds the 64 KiB limit".into());
    }
    Ok(body)
}

#[derive(Clone, Debug, Serialize)]
struct HealthSnapshot {
    status: &'static str,
    ready: bool,
    peer_id: String,
    uptime_seconds: u64,
    connected_peers: usize,
    bootstrap_peers_connected: usize,
    bootstrap_peers_total: usize,
    relay_configured: bool,
    relay_reservation_active: bool,
    relays_total: usize,
    relay_reservations: usize,
}

fn build_health_snapshot(
    peer_id: &PeerId,
    started_at: Instant,
    swarm: &Swarm<Behaviour>,
    bootstrap_peers: &[(PeerId, Multiaddr)],
    relay_ready: Option<bool>,
    relays_total: usize,
    relay_reservations: usize,
) -> HealthSnapshot {
    let connected_peers = swarm.connected_peers().count();
    let bootstrap_peers_connected = bootstrap_peers
        .iter()
        .filter(|(bootstrap_peer, _)| swarm.is_connected(bootstrap_peer))
        .count();
    HealthSnapshot {
        status: "alive",
        ready: (bootstrap_peers.is_empty() || bootstrap_peers_connected == bootstrap_peers.len())
            && relay_ready.unwrap_or(true),
        peer_id: peer_id.to_string(),
        uptime_seconds: started_at.elapsed().as_secs(),
        connected_peers,
        bootstrap_peers_connected,
        bootstrap_peers_total: bootstrap_peers.len(),
        relay_configured: relay_ready.is_some(),
        relay_reservation_active: relay_ready.unwrap_or(false),
        relays_total,
        relay_reservations,
    }
}

async fn serve_health_connection(mut stream: TcpStream, state: watch::Receiver<HealthSnapshot>, metrics: watch::Receiver<Vec<osiris_p2p_node::peer_metrics::PeerMetric>>) {
    let mut request = [0_u8; 1024];
    let read = match tokio::time::timeout(Duration::from_secs(2), stream.read(&mut request)).await {
        Ok(Ok(count)) => count,
        _ => return,
    };
    let request_line = std::str::from_utf8(&request[..read])
        .ok()
        .and_then(|value| value.lines().next())
        .unwrap_or("");
    let mut parts = request_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("");

    let (status, body) = if method != "GET" {
        ("405 Method Not Allowed", r#"{"error":"method_not_allowed"}"#.to_owned())
    } else if path == "/health" {
        let snapshot = state.borrow().clone();
        ("200 OK", serde_json::to_string(&snapshot).unwrap_or_else(|_| r#"{"status":"error"}"#.to_owned()))
    } else if path == "/peer-metrics" {
        ("200 OK", serde_json::json!({"schema": "osiris.peer-metrics.v1", "peers": metrics.borrow().clone(),
            "scope": "local-node-process", "latency_kind": "verified_receipt_admission_ack",
            "independent_hosts_verified": false, "live_execution": false}).to_string())
    } else if path == "/ready" {
        let snapshot = state.borrow().clone();
        let status = if snapshot.ready { "200 OK" } else { "503 Service Unavailable" };
        (status, serde_json::to_string(&snapshot).unwrap_or_else(|_| r#"{"status":"error"}"#.to_owned()))
    } else {
        ("404 Not Found", r#"{"error":"not_found"}"#.to_owned())
    };
    let response = format!(
        "HTTP/1.1 {status}\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
}

async fn serve_health_endpoint(
    address: SocketAddr,
    state: watch::Receiver<HealthSnapshot>,
    metrics: watch::Receiver<Vec<osiris_p2p_node::peer_metrics::PeerMetric>>,
) -> Result<(), Box<dyn Error + Send + Sync>> {
    let listener = TcpListener::bind(address).await?;
    emit!("health_http_listening={}", listener.local_addr()?);
    // Bounded concurrency: an unauthenticated local endpoint must not
    // spawn unbounded tasks under a connection flood, and a transient
    // accept error (e.g. EMFILE during that flood) must not kill the
    // health server for the life of the process.
    let permits = std::sync::Arc::new(Semaphore::new(32));
    loop {
        let stream = match listener.accept().await {
            Ok((stream, _)) => stream,
            Err(error) => {
                eprintln!("health_http_accept_error={error}");
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        let Ok(permit) = permits.clone().try_acquire_owned() else {
            drop(stream);
            continue;
        };
        let state = state.clone();
        let metrics = metrics.clone();
        tokio::spawn(async move {
            let _permit = permit;
            serve_health_connection(stream, state, metrics).await;
        });
    }
}

const EMBEDDED_RELAY_RESERVATIONS_PER_PEER: usize = 2;
const EMBEDDED_RELAY_CIRCUITS_PER_PEER: usize = 2;

/// Build the embedded relay with the same operator-facing defaults as the
/// standalone relay. libp2p-relay 0.22 (locked) checks `current > configured` before
/// insertion, so an exact limit of N requires a raw value of N - 1. Revisit
/// this translation when upgrading libp2p-relay; these are not raw quotas.
fn embedded_relay_config() -> relay::Config {
    let mut config = relay::Config::default();
    config.max_reservations = 64;
    config.max_reservations_per_peer = EMBEDDED_RELAY_RESERVATIONS_PER_PEER - 1;
    config.max_circuits = 8;
    config.max_circuits_per_peer = EMBEDDED_RELAY_CIRCUITS_PER_PEER - 1;
    config.reservation_duration = Duration::from_secs(30 * 60);
    config.max_circuit_duration = Duration::from_secs(60);
    config.max_circuit_bytes = 1_048_576;
    config
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn Error>> {
    let max_connections_per_peer = parse_per_peer_limit(
        read_peer_setting("OSIRIS_MAX_CONNECTIONS_PER_PEER")?.as_deref(),
    )?;
    let net_guard_config = net_guard::parse_net_guard_config(
        read_peer_setting("OSIRIS_MAX_CONNECTIONS_PER_IP")?.as_deref(),
        read_peer_setting("OSIRIS_MAX_CONNECTIONS_TOTAL")?.as_deref(),
        read_peer_setting("OSIRIS_INTERNAL_DIAL_ALLOWLIST")?.as_deref(),
    )?;
    let max_observation_age = observation_policy::parse_max_age(
        read_peer_setting("OSIRIS_MAX_OBSERVATION_AGE_SECS")?.as_deref(),
    )?;
    let key = load_or_create_identity()?;
    let peer_id = PeerId::from(key.public());
    let e2ee_enabled = match env::var("OSIRIS_E2EE_ENABLED") {
        Ok(value) if value == "1" => true,
        Ok(value) if value == "0" => false,
        Ok(_) => return Err("OSIRIS_E2EE_ENABLED must be 0 or 1".into()),
        Err(env::VarError::NotPresent) => DEFAULT_E2EE_ENABLED,
        Err(error) => return Err(error.into()),
    };
    let delivery_receipts_enabled = parse_flag(
        read_peer_setting("OSIRIS_DELIVERY_RECEIPTS")?.as_deref(),
        "OSIRIS_DELIVERY_RECEIPTS", DEFAULT_DELIVERY_RECEIPTS_ENABLED,
    )?;
    if delivery_receipts_enabled && !e2ee_enabled {
        return Err("OSIRIS_DELIVERY_RECEIPTS requires OSIRIS_E2EE_ENABLED=1".into());
    }
    // Opt-in ShadowNetwork advisory gossip (paper-only): default off, so
    // node behaviour/network use is unchanged unless explicitly enabled.
    // Enabling subscribes to the advisory topic and, when the spec
    // pipeline is also enabled, publishes its alerts (rate-bounded).
    let shadow_gossip_enabled = parse_flag(
        optional_env("OSIRIS_SHADOW_GOSSIP_ADVISORY")?.as_deref(),
        "OSIRIS_SHADOW_GOSSIP_ADVISORY", false,
    )?;
    // Opt-in durable prepublication queue: only definitely-unsent attempts
    // are ever retried; accepted or ambiguous sends are completed or held.
    let outbound_queue_path = optional_env_path("OSIRIS_P2P_OUTBOUND_DB")?;
    if outbound_queue_path.is_some() && (!e2ee_enabled || max_observation_age.is_none()) {
        return Err("OSIRIS_P2P_OUTBOUND_DB requires E2EE and an explicit observation freshness limit".into());
    }
    let transport_key = load_or_create_transport_key()?;
    let transport_key_epoch = match env::var("OSIRIS_TRANSPORT_KEY_EPOCH") {
        Ok(value) => value.parse::<u64>()?,
        Err(env::VarError::NotPresent) => 1,
        Err(error) => return Err(error.into()),
    };
    if transport_key_epoch == 0 { return Err("OSIRIS_TRANSPORT_KEY_EPOCH must be positive".into()); }
    let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
    let mut local_key_binding = create_key_binding(&key, &transport_key.public_key, transport_key_epoch, now, now + 30 * 24 * 60 * 60)?;

    let gossipsub_config = gossipsub_config()?;

    let mut gossipsub = gossipsub::Behaviour::new(
        gossipsub::MessageAuthenticity::Signed(key.clone()),
        gossipsub_config,
    )?;
    let topic = gossipsub::IdentTopic::new(TOPIC_NAME);
    let revocation_topic = gossipsub::IdentTopic::new(REVOCATION_TOPIC_NAME);
    let key_binding_topic = gossipsub::IdentTopic::new(KEY_BINDING_TOPIC_NAME);
    let encrypted_topic = gossipsub::IdentTopic::new(ENCRYPTED_TOPIC_NAME);
    let receipt_topic = gossipsub::IdentTopic::new(RECEIPT_TOPIC);
    let shadow_advisory_topic = gossipsub::IdentTopic::new(SHADOW_ADVISORY_TOPIC);
    let receipt_sync_topic = gossipsub::IdentTopic::new(RECEIPT_SYNC_TOPIC);
    // Conservative peer scoring, validated fail-closed before subscribing:
    // invalid-message/behaviour/IP-colocation penalties active, positive
    // accrual capped below the PX-accept threshold. See net_guard.
    let (score_params, score_thresholds) = net_guard::peer_score_config(&[
        topic.hash(), revocation_topic.hash(), key_binding_topic.hash(),
        encrypted_topic.hash(), receipt_topic.hash(), shadow_advisory_topic.hash(),
        receipt_sync_topic.hash(),
    ])?;
    gossipsub.with_peer_score(score_params, score_thresholds)
        .map_err(|error| format!("gossipsub peer scoring rejected: {error}"))?;
    let mdns_enabled = parse_mdns_enabled(read_peer_setting("OSIRIS_MDNS_ENABLED")?.as_deref())?;
    // Home-router port mapping (UPnP) makes a laptop node publicly reachable
    // with no manual firewall work. AutoNAT observes the result. DCUtR
    // upgrades relayed connections to direct ones. All default on; set to 0
    // to disable.
    let upnp_enabled = parse_flag(read_peer_setting("OSIRIS_UPNP_ENABLED")?.as_deref(), "OSIRIS_UPNP_ENABLED", DEFAULT_UPNP_ENABLED)?;
    let hole_punch_enabled = parse_flag(read_peer_setting("OSIRIS_HOLE_PUNCH_ENABLED")?.as_deref(), "OSIRIS_HOLE_PUNCH_ENABLED", DEFAULT_HOLE_PUNCH_ENABLED)?;
    // AutoNAT probes whether this node is publicly reachable. It does not
    // open ports by itself. Unset stays on; OSIRIS_AUTONAT_ENABLED=0 disables it.
    let autonat_enabled = parse_flag(read_peer_setting("OSIRIS_AUTONAT_ENABLED")?.as_deref(), "OSIRIS_AUTONAT_ENABLED", DEFAULT_AUTONAT_ENABLED)?;
    // Opt-in: also serve as a relay for other nodes. With enough nodes opted
    // in, the mesh needs no dedicated relay server at all.
    let relay_server_enabled = parse_flag(read_peer_setting("OSIRIS_RELAY_SERVER")?.as_deref(), "OSIRIS_RELAY_SERVER", DEFAULT_RELAY_SERVER_ENABLED)?;
    // Without a configured relay, borrow reservations from connected peers.
    let auto_relay_enabled = parse_flag(read_peer_setting("OSIRIS_AUTO_RELAY")?.as_deref(), "OSIRIS_AUTO_RELAY", DEFAULT_AUTO_RELAY_ENABLED)?;
    // Opt-in relay-only admission: reject direct connections to
    // application peers so a relay outage cannot silently become a
    // direct same-host/LAN connection via DHT-learned addresses.
    let relay_only_enabled = parse_flag(read_peer_setting("OSIRIS_RELAY_ONLY")?.as_deref(), "OSIRIS_RELAY_ONLY", DEFAULT_RELAY_ONLY_ENABLED)?;
    let (relay_transport, relay_behaviour) = relay::client::new(peer_id);
    let mut behaviour = Behaviour {
        net_guard: net_guard::Behaviour::new(net_guard_config),
        peer_allowlist: None.into(),
        peer_blocklist: allow_block_list::Behaviour::default(),
        gossipsub,
        // The node uses Kademlia only for peer discovery
        // (get_closest_peers); it never puts or provides records.
        // Zero-capacity record/provider stores refuse the default
        // 1024 x 64 KiB of attacker-controlled DHT storage that any
        // peer could otherwise fill in server mode.
        kademlia: kad::Behaviour::with_config(
            peer_id,
            MemoryStore::with_config(peer_id, MemoryStoreConfig {
                max_records: 0,
                max_value_bytes: 0,
                max_provided_keys: 0,
                max_providers_per_key: 0,
            }),
            kad::Config::new(StreamProtocol::new(DHT_PROTOCOL_NAME)),
        ),
        mdns: if mdns_enabled {
            Some(mdns::tokio::Behaviour::new(mdns::Config::default(), peer_id)?)
        } else { None }.into(),
        identify: identify::Behaviour::new(
            identify::Config::new(PROTOCOL_VERSION.to_owned(), key.public()),
        ),
        relay: relay_behaviour,
        relay_server: if relay_server_enabled {
            Some(relay::Behaviour::new(peer_id, embedded_relay_config()))
        } else { None }.into(),
        autonat: if autonat_enabled {
            Some(autonat::Behaviour::new(peer_id, autonat::Config::default()))
        } else { None }.into(),
        dcutr: if hole_punch_enabled {
            Some(dcutr::Behaviour::new(peer_id))
        } else { None }.into(),
        upnp: if upnp_enabled {
            Some(upnp::tokio::Behaviour::default())
        } else { None }.into(),
        connection_limits: connection_limits::Behaviour::new(
            connection_limits::ConnectionLimits::default()
                .with_max_pending_incoming(Some(32))
                .with_max_pending_outgoing(Some(MAX_PENDING_OUTGOING as u32))
                .with_max_established_incoming(Some(128))
                .with_max_established_outgoing(Some(128))
                .with_max_established_per_peer(Some(max_connections_per_peer))
                .with_max_established(Some(256)),
        ),
    };
    behaviour.gossipsub.subscribe(&topic)?;
    behaviour.gossipsub.subscribe(&revocation_topic)?;
    behaviour.gossipsub.subscribe(&key_binding_topic)?;
    behaviour.gossipsub.subscribe(&encrypted_topic)?;
    if delivery_receipts_enabled {
        behaviour.gossipsub.subscribe(&receipt_topic)?;
        // Receipt anti-entropy rides with delivery receipts: without
        // the convergence gate there is no digest state to sync.
        behaviour.gossipsub.subscribe(&receipt_sync_topic)?;
    }
    if shadow_gossip_enabled {
        behaviour.gossipsub.subscribe(&shadow_advisory_topic)?;
    }

    // Both direct and relayed circuits use the same authenticated transport and
    // Behaviour. A relay never bypasses recipient E2EE or local peer policy.
    let transport = OrTransport::new(
        relay_transport, tcp::tokio::Transport::new(tcp::Config::default()),
    )
        .upgrade(upgrade::Version::V1)
        .authenticate(noise::Config::new(&key)?)
        .multiplex(yamux::Config::default())
        .boxed();
    let mut swarm = Swarm::new(transport, behaviour, peer_id,
        SwarmConfig::with_tokio_executor()
            .with_idle_connection_timeout(Duration::from_secs(90)));

    // Public nodes behind a known public IP or DNS name should set
    // OSIRIS_EXTERNAL_ADDRS to comma-separated reachable TCP multiaddresses.
    // These are advertised to peers; firewall/NAT rules must forward the same port.
    let external_addresses = parse_external_addresses(read_peer_setting("OSIRIS_EXTERNAL_ADDRS")?.as_deref())?;
    for address in &external_addresses {
        swarm.add_external_address(address.clone());
        emit!("external_address_advertised={address}");
    }

    let listen: Multiaddr = read_peer_setting("OSIRIS_LISTEN_ADDR")?
        .unwrap_or_else(|| DEFAULT_LISTEN_ADDR.to_owned())
        .parse()?;
    swarm.listen_on(listen)?;

    // OSIRIS_RELAY_ADDRESSES (comma-separated) enables relay failover;
    // OSIRIS_RELAY_ADDRESS remains as the single-relay shorthand.
    let mut relay_addresses = parse_relay_addresses(read_peer_setting("OSIRIS_RELAY_ADDRESSES")?.as_deref())?;
    if relay_addresses.is_empty() {
        relay_addresses = parse_relay_address(read_peer_setting("OSIRIS_RELAY_ADDRESS")?.as_deref())?
            .into_iter()
            .collect();
    }
    let mut relay_listeners: HashMap<PeerId, libp2p::core::transport::ListenerId> = HashMap::new();
    let mut active_relay_reservations: HashSet<PeerId> = HashSet::new();
    // NAT/relay policy: flap-damped autonat verdict plus reservation
    // liveness (a reservation with no acceptance/renewal confirmation
    // for 75 minutes is presumed dead and re-requested, not advertised).
    let mut nat_tracker = NatStatusTracker::new(2);
    let mut nat_private_stable = false;
    let mut reservation_tracker = RelayReservationTracker::new(64, 75 * 60 * 1000)
        .map_err(|reason| -> Box<dyn Error> { reason.into() })?;
    // Unsupported reservation answers cool down for 30 minutes. While that
    // peer stays connected the tick must not redial or repeat listen_on.
    // A disconnected relay is still dialed so a restart can recover.
    let mut relay_reservation_refused: HashMap<PeerId, Instant> = HashMap::new();
    // Identify advertised the circuit-relay hop protocol. Reservation
    // listen_on opens another lingering connection, so the tick only asks
    // peers that advertise hop. A configured relay is still asked once on
    // ConnectionEstablished, before Identify returns.
    let mut relay_hop_capable: HashSet<PeerId> = HashSet::new();
    // In-flight dials and when they started. Entries older than
    // PENDING_DIAL_TTL are dropped on the reconnect tick so a hung dial
    // cannot block reconnect for the life of the process. Expiry is noticed
    // on that tick, so the practical delay is max(TTL, reconnect interval).
    let mut pending_dials: HashMap<PeerId, Instant> = HashMap::new();
    // Per configured bootstrap/relay peer. Unconfigured discovery dials are
    // not stored, so the map cannot grow with DHT churn. A success clears it.
    let mut reconnect_failures: HashMap<PeerId, ReconnectFailure> = HashMap::new();
    let mut reconnect_dials_in_flight: HashSet<PeerId> = HashSet::new();
    let mut reconnect_dial_cursor: usize = 0;
    let mut reconnect_tick_count: u64 = 0;
    let bootstrap_peers = parse_bootstrap_peers(read_peer_setting("OSIRIS_BOOTSTRAP_PEERS")?.as_deref())?;
    // Relays this node may talk to directly under relay-only admission:
    // configured reservation relays plus the relay named by each circuit
    // bootstrap address (the sender side has no OSIRIS_RELAY_ADDRESS).
    let relay_peer_ids: HashSet<PeerId> = relay_addresses.iter().map(|(peer, _)| *peer)
        .chain(bootstrap_peers.iter().filter_map(|(_, address)| circuit_relay_peer(address)))
        .collect();
    let trusted_peers = parse_trusted_peers(read_peer_setting("OSIRIS_TRUSTED_PEERS")?.as_deref())?;
    if outbound_queue_path.is_some() && trusted_peers.is_none() {
        return Err("OSIRIS_P2P_OUTBOUND_DB requires an explicit trusted peer allowlist".into());
    }
    let mut outbound_queue = outbound_queue_path.map(OutboundQueue::open).transpose()?;
    if let Some(queue) = outbound_queue.as_ref() {
        let counts = queue.counts()?;
        emit!("outbound_queue_enabled=true queued={} held={} payload_bytes={}",
              counts.queued, counts.held, counts.payload_bytes);
    }
    // Exact operator-configured endpoint IPs may be dialed internally even
    // under relay coordination; network-learned addresses never get this.
    swarm.behaviour_mut().net_guard.allow_operator_addresses(
        bootstrap_peers.iter().map(|(_, address)| address)
            .chain(relay_addresses.iter().map(|(_, address)| address)),
    );
    // Server-mode kademlia auto-bootstraps whenever the routing table gains
    // entries, and its internal query dials bypass the allowlist: every
    // discovered peer gets dialed and then disconnected by policy. In
    // allowlist mode the DHT cannot admit new peers, so leave kad in client
    // mode and skip bootstrap/walk queries entirely.
    if trusted_peers.is_none() {
        swarm.behaviour_mut().kademlia.set_mode(Some(kad::Mode::Server));
    }
    let mut revoked_peer_set = parse_revoked_peers(read_peer_setting("OSIRIS_REVOKED_PEERS")?.as_deref())?
        .unwrap_or_default();
    let authority_key = read_peer_setting("OSIRIS_REVOCATION_AUTHORITY_PUBLIC_KEY")?;
    let registry_path = optional_env_path("OSIRIS_REVOCATION_REGISTRY")?
        .unwrap_or_else(|| PathBuf::from(".osiris-revocations.json"));
    let mut revocation_registry = if let Some(authority_key) = authority_key {
        let registry = RevocationRegistry::open(registry_path.clone(), authority_key)?;
        revoked_peer_set.extend(registry.revoked_peer_ids()?);
        emit!("signed_revocation_registry=loaded records={} path={}", registry.records().len(), registry_path.display());
        Some(registry)
    } else {
        emit!("signed_revocation_registry=disabled reason=authority_public_key_not_configured");
        None
    };
    let mut revoked_peers = if revoked_peer_set.is_empty() { None } else { Some(revoked_peer_set) };
    // Enforce policy inside libp2p as well as application events. Internal DHT
    // dials must not consume transport slots for explicitly untrusted peers.
    swarm.behaviour_mut().peer_allowlist = connection_allowlist(&trusted_peers);
    if let Some(peers) = &revoked_peers {
        for peer in peers { swarm.behaviour_mut().peer_blocklist.block_peer(*peer); }
    }
    let peer_trust_path = match env::var("OSIRIS_PEER_TRUST_QUARANTINE") {
        Ok(value) if !value.trim().is_empty() => Some(PathBuf::from(value)),
        Ok(_) => return Err("OSIRIS_PEER_TRUST_QUARANTINE was set but empty".into()),
        Err(env::VarError::NotPresent) => None,
        Err(error) => return Err(format!("OSIRIS_PEER_TRUST_QUARANTINE must be valid Unicode: {error}").into()),
    };
    let peer_trust_durable = peer_trust_path.is_some();
    let mut peer_trust = peer_trust::PeerTrust::open(peer_trust_path)?;
    for peer in peer_trust.quarantined_peers() {
        swarm.behaviour_mut().peer_blocklist.block_peer(peer);
    }
    emit!(
        "peer_trust=loaded quarantined={} persistence={} scope=process-local multi_host_measured=false live_trading_authorized=false",
        peer_trust.quarantined_peers().len(),
        if peer_trust_durable { "durable" } else { "memory_only" },
    );
    let replay_path = optional_env_path("OSIRIS_REPLAY_CACHE")?
        .unwrap_or_else(|| PathBuf::from(".osiris-replay-cache"));
    let mut replay_guard = ReplayGuard::open(replay_path.clone())?;
    let peer_key_store_path = optional_env_path("OSIRIS_PEER_KEY_STORE")?
        .unwrap_or_else(|| PathBuf::from(".osiris-peer-keys.sqlite3"));
    let mut peer_key_store = PeerKeyStore::open(peer_key_store_path.clone())?;
    emit!("peer_key_store=loaded bindings={} path={}", peer_key_store.len()?, peer_key_store_path.display());
    // Durable peer cache: restart-proof rejoin without any fixed bootstrap.
    let peer_cache_path = optional_env_path("OSIRIS_PEER_CACHE")?
        .unwrap_or_else(|| PathBuf::from(".osiris-peer-cache.sqlite3"));
    let peer_cache_max_age_secs = parse_interval_secs(
        read_peer_setting("OSIRIS_PEER_CACHE_MAX_AGE_SECS")?.as_deref(),
        "OSIRIS_PEER_CACHE_MAX_AGE_SECS", 7 * 24 * 60 * 60, 3600, 2_592_000)?;
    let peer_cache_dial_on_start = parse_interval_secs(
        read_peer_setting("OSIRIS_PEER_CACHE_DIAL_ON_START")?.as_deref(),
        "OSIRIS_PEER_CACHE_DIAL_ON_START", 16, 0, 64)? as usize;
    let mut peer_cache = PeerCache::open(peer_cache_path.clone())?;
    emit!("replay_protection=durable cache_entries={} cache_path={}", replay_guard.seen.len(), replay_path.display());
    for (bootstrap_peer, _) in &bootstrap_peers {
        if !admits(bootstrap_peer, &trusted_peers, &revoked_peers, &peer_trust) {
            return Err(format!(
                "configured bootstrap peer {bootstrap_peer} is not allowed by local trust/revocation policy"
            ).into());
        }
    }
    for (relay_peer, address) in &relay_addresses {
        if !admits(relay_peer, &trusted_peers, &revoked_peers, &peer_trust) {
            return Err("configured relay is not allowed by local trust/revocation policy".into());
        }
        swarm.dial(address.clone())?;
        pending_dials.insert(*relay_peer, Instant::now());
        emit!("relay_configured peer={relay_peer} address={address}");
    }
    if relay_addresses.len() > 1 {
        emit!("relay_failover=enabled relays={}", relay_addresses.len());
    }
    // Admit every configured endpoint to the DHT, but do not dial more
    // bootstrap peers than one reconnect tick. The rest are covered by the
    // rotating reconnect budget instead of filling the pending-outgoing slots.
    let initial_bootstrap: HashSet<PeerId> = schedule_reconnect_dials(
        &[],
        &bootstrap_peers.iter().map(|(peer, _)| *peer).collect::<Vec<_>>(),
        MAX_RECONNECT_DIALS_PER_TICK,
        0,
    ).0.into_iter().collect();
    for (bootstrap_peer, address) in &bootstrap_peers {
        swarm.behaviour_mut().kademlia.add_address(bootstrap_peer, address.clone());
        if !initial_bootstrap.contains(bootstrap_peer) {
            emit!("bootstrap_initial_dial_deferred peer={bootstrap_peer}");
            continue;
        }
        swarm.dial(address.clone())?;
        pending_dials.insert(*bootstrap_peer, Instant::now());
    }
    if !bootstrap_peers.is_empty() && trusted_peers.is_none() { let _ = swarm.behaviour_mut().kademlia.bootstrap(); }
    // A revoked peer must never come back through the restart-rejoin path.
    if let Some(revoked) = &revoked_peers {
        for revoked_peer in revoked {
            let _ = peer_cache.remove(&revoked_peer.to_string());
        }
    }
    for quarantined_peer in peer_trust.quarantined_peers() {
        let _ = peer_cache.remove(&quarantined_peer.to_string());
    }
    let startup_now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
    let cached_peers = peer_cache.load_recent(256, peer_cache_max_age_secs, startup_now)?;
    let rejoin_plan = plan_rejoin_dials(
        &cached_peers, &peer_id, &bootstrap_peers, &relay_addresses,
        &trusted_peers, &revoked_peers, &peer_trust.quarantined_peers(),
        startup_rejoin_limit(pending_dials.len(), peer_cache_dial_on_start, MAX_PENDING_OUTGOING));
    emit!(
        "peer_cache=loaded cache_total={} rejoin_candidates={} rejoin_dials={} path={}",
        peer_cache.len()?, cached_peers.len(), rejoin_plan.len(), peer_cache.path().display());
    for (cached_peer, addresses) in rejoin_plan {
        match swarm.dial(DialOpts::peer_id(cached_peer).addresses(addresses).build()) {
            Ok(()) => {
                pending_dials.insert(cached_peer, Instant::now());
                emit!("peer_cache_rejoin_dial peer={cached_peer}");
            }
            Err(error) => emit!("peer_cache_rejoin_skipped peer={cached_peer} error={error}"),
        }
    }
    // Last-resort bootstrap when neither config nor cache knows any peer:
    // embedded seeds plus a small community seed file fetched over HTTPS.
    let (seed_tx, mut seed_rx) = tokio::sync::mpsc::channel::<Result<String, String>>(1);
    let mut seed_channel_open;
    for (seed_peer, seed_address) in parse_seed_list(&EMBEDDED_BOOTSTRAP_SEEDS.join("\n")) {
        if seed_peer == peer_id || !admits(&seed_peer, &trusted_peers, &revoked_peers, &peer_trust)
            || !discovery_address_allowed(&seed_peer, &seed_address, false) {
            continue;
        }
        swarm.behaviour_mut().kademlia.add_address(&seed_peer, seed_address.clone());
        match swarm.dial(seed_address) {
            Ok(()) => {
                pending_dials.insert(seed_peer, Instant::now());
                emit!("bootstrap_seed_dial peer={seed_peer} source=embedded");
            }
            Err(error) => emit!("bootstrap_seed_skipped peer={seed_peer} error={error}"),
        }
    }
    if let Some(seed_url) = resolve_seed_url(read_peer_setting("OSIRIS_BOOTSTRAP_SEED_URL")?.as_deref()) {
        emit!("bootstrap_seed_fetch=scheduled");
        tokio::task::spawn_blocking(move || {
            let result = fetch_seed_list(&seed_url, Duration::from_secs(15)).map_err(|error| error.to_string());
            let _ = seed_tx.blocking_send(result);
        });
        seed_channel_open = true;
    } else {
        emit!("bootstrap_seed_fetch=disabled");
        seed_channel_open = false;
    }
    if let Some(allowed) = &trusted_peers {
        emit!("peer_authentication=allowlist trusted_peers={}", allowed.len());
    } else {
        emit!("peer_authentication=open");
    }
    emit!("peer_revocation=local revoked_peers={}", revoked_peers.as_ref().map_or(0, |peers| peers.len()));
    let reconnect_interval_secs = parse_interval_secs(
        read_peer_setting("OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS")?.as_deref(),
        "OSIRIS_BOOTSTRAP_RECONNECT_INTERVAL_SECS", 15, 1, 300,
    )?;
    // How often the node walks the DHT to discover new peers on the internet.
    let dht_walk_interval_secs = parse_interval_secs(
        read_peer_setting("OSIRIS_DHT_WALK_INTERVAL_SECS")?.as_deref(),
        "OSIRIS_DHT_WALK_INTERVAL_SECS", 120, 30, 3600,
    )?;
    let revocation_sync_interval_secs = parse_interval_secs(
        read_peer_setting("OSIRIS_REVOCATION_SYNC_INTERVAL_SECS")?.as_deref(),
        "OSIRIS_REVOCATION_SYNC_INTERVAL_SECS", 60, 30, 3600,
    )?;
    let mut pending_revocation_requests: HashMap<String, PendingRevocationRequest> = HashMap::new();
    let mut revocation_responder = RevocationSyncResponder::new(Instant::now());
    // Same bounded per-peer/global response budget for receipt
    // anti-entropy pages: a tiny request must not buy unbounded pages.
    let mut receipt_sync_responder = RevocationSyncResponder::new(Instant::now());
    // Peers whose binding acceptance has been logged this process, so a
    // refresh-skip after restart still produces one evidence line
    // without logging every re-announcement. Bounded by the key-store
    // capacity: only stored bindings reach either path.
    let mut binding_accepted_logged: HashSet<PeerId> = HashSet::new();
    let mut upnp_external_addresses: HashSet<Multiaddr> = HashSet::new();
    let mut revocation_sync_tick = tokio::time::interval(Duration::from_secs(revocation_sync_interval_secs));
    revocation_sync_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut reconnect_tick = tokio::time::interval(Duration::from_secs(reconnect_interval_secs));
    reconnect_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut dht_walk_tick = tokio::time::interval(Duration::from_secs(dht_walk_interval_secs));
    dht_walk_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let health_interval_secs = parse_interval_secs(
        read_peer_setting("OSIRIS_HEALTH_INTERVAL_SECS")?.as_deref(),
        "OSIRIS_HEALTH_INTERVAL_SECS", 30, 5, 300,
    )?;
    let mut health_tick = tokio::time::interval(Duration::from_secs(health_interval_secs));
    let mut key_binding_tick = tokio::time::interval(Duration::from_secs(24 * 60 * 60));
    key_binding_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut binding_announcements = announcement::AnnouncementGate::new(Instant::now());
    let mut announcement_tick = tokio::time::interval(Duration::from_millis(250));
    announcement_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    // Peers currently subscribed to the key-binding topic. A single
    // rate-bounded announcement cannot reliably reach every subscriber
    // through a bounded-degree mesh, so re-announce on a slow cadence while
    // anyone is listening; each round covers newly grafted/gossiped peers.
    let mut key_binding_subscribers: std::collections::HashSet<PeerId> = std::collections::HashSet::new();
    let mut binding_reannounce_tick = tokio::time::interval(Duration::from_secs(5));
    binding_reannounce_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    health_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let started_at = Instant::now();
    let health_address: SocketAddr = read_peer_setting("OSIRIS_HEALTH_HTTP_ADDR")?
        .unwrap_or_else(|| "127.0.0.1:9090".to_owned())
        .parse()?;
    let initial_health = build_health_snapshot(&peer_id, started_at, &swarm, &bootstrap_peers, relay_readiness(&relay_addresses, &active_relay_reservations), relay_addresses.len(), active_relay_reservations.len());
    let (health_tx, health_rx) = watch::channel(initial_health);
    let mut peer_metrics = osiris_p2p_node::peer_metrics::PeerMetrics::default();
    let (peer_metrics_tx, peer_metrics_rx) = watch::channel(peer_metrics.snapshot());
    if !health_address.ip().is_loopback() {
        emit!("health_http_warning=non_loopback_bind unauthenticated_health_and_peer_metrics_exposed");
    }
    tokio::spawn(async move {
        if let Err(error) = serve_health_endpoint(health_address, health_rx, peer_metrics_rx).await {
            eprintln!("health_http_server_error={error}");
        }
    });
    // Spec pipeline (Ghost -> Oracle + WebWeaver -> DivineArbiter ->
    // ShadowNetwork broadcast), PAPER-ONLY and opt-in: default off so node
    // behaviour/network use is unchanged unless explicitly enabled.
    // OSIRIS_SPEC_PIPELINE=1 starts the public Ghost feed;
    // OSIRIS_WORLD_WEAVER=1 additionally feeds labelled synthetic events.
    let spec_pipeline_enabled = parse_flag(
        optional_env("OSIRIS_SPEC_PIPELINE")?.as_deref(), "OSIRIS_SPEC_PIPELINE", false)?;
    let world_weaver_enabled = parse_flag(
        optional_env("OSIRIS_WORLD_WEAVER")?.as_deref(), "OSIRIS_WORLD_WEAVER", false)?;
    // Bounded bridge from the pipeline's ShadowNetwork broadcast into the
    // swarm loop (the swarm is not shareable with the logging task).
    // try_send drops rather than wedging the pipeline when full.
    let mut shadow_alert_rx: Option<mpsc::Receiver<osiris_p2p_node::spec_events::Alert>> = None;
    let mut advisory_publish_gate = AdvisoryPublishGate::new(Instant::now());
    let mut advisory_dedup = AdvisoryDedup::default();
    if spec_pipeline_enabled || world_weaver_enabled {
        use osiris_p2p_node::spec_pipeline::{run_ghost_feed, spawn_pipeline, PipelineConfig, CHANNEL_CAPACITY};
        use osiris_p2p_node::world_weaver::{run_world_weaver, Scenario, WorldWeaver};
        let (ingress_tx, ingress_rx) = mpsc::channel(CHANNEL_CAPACITY);
        let pipeline = spawn_pipeline(ingress_rx, PipelineConfig::default());
        let mut shadow_rx = pipeline.subscribe();
        let advisory_tx = if shadow_gossip_enabled {
            let (tx, rx) = mpsc::channel(64);
            shadow_alert_rx = Some(rx);
            Some(tx)
        } else {
            None
        };
        // Keep the handle alive for the node's lifetime; alerts are
        // advisory/paper-only and are logged, never turned into orders.
        tokio::spawn(async move {
            let _pipeline = pipeline;
            loop {
                match shadow_rx.recv().await {
                    Ok(alert) => {
                        emit!(
                            "spec_pipeline_alert severity={:?} symbol={} synthetic={} paper_only={} live_trading_authorized={} contributors={} message={}",
                            alert.severity, alert.symbol, alert.synthetic, alert.paper_only,
                            alert.live_trading_authorized, alert.contributors.join(","), alert.message);
                        if let Some(tx) = &advisory_tx {
                            // Bounded: a full bridge drops the advisory
                            // instead of blocking alert logging/pipeline.
                            let _ = tx.try_send(alert);
                        }
                    }
                    Err(tokio::sync::broadcast::error::RecvError::Lagged(skipped)) => {
                        eprintln!("spec_pipeline_shadow_lagged skipped={skipped}");
                    }
                    Err(tokio::sync::broadcast::error::RecvError::Closed) => break,
                }
            }
        });
        if spec_pipeline_enabled {
            tokio::spawn(run_ghost_feed(ingress_tx.clone()));
        }
        if world_weaver_enabled {
            tokio::spawn(run_world_weaver(
                WorldWeaver::new(Scenario::Shock, "BTCUSDT", 100.0, 42),
                ingress_tx.clone(), Duration::from_secs(1), None));
        }
        emit!("spec_pipeline=enabled ghost={spec_pipeline_enabled} world_weaver_synthetic={world_weaver_enabled} paper_only=true live_trading_authorized=false");
    }
    emit!("OSIRIS EYE P2P node starting");
    emit!("peer_id={peer_id}");
    emit!("topic={TOPIC_NAME}");
    emit!("shadow_gossip_advisory_enabled={shadow_gossip_enabled} shadow_advisory_topic={SHADOW_ADVISORY_TOPIC} paper_only=true live_trading_authorized=false");
    emit!("e2ee_enabled={e2ee_enabled} key_binding_topic={KEY_BINDING_TOPIC_NAME} encrypted_topic={ENCRYPTED_TOPIC_NAME}");
    emit!("transport_key_epoch={transport_key_epoch} transport_key_file_configured=true");
    let binding_bytes = serde_json::to_vec(&local_key_binding)?;
    let _ = swarm.behaviour_mut().gossipsub.publish(key_binding_topic.clone(), binding_bytes);
    emit!("mdns_enabled={mdns_enabled}");
    emit!(
        "upnp_enabled={upnp_enabled} autonat={} hole_punch={}",
        if autonat_enabled { "enabled" } else { "disabled" },
        if hole_punch_enabled { "enabled" } else { "disabled" },
    );
    emit!("relay_server={} auto_relay={auto_relay_enabled}", if relay_server_enabled { "enabled" } else { "disabled" });
    emit!("relay_only_enabled={relay_only_enabled} relay_peers={}", relay_peer_ids.len());
    emit!("connection_limits pending_incoming=32 pending_outgoing={MAX_PENDING_OUTGOING} established_total=256 established_per_peer={max_connections_per_peer}");
    emit!("net_guard per_ip={} total={} internal_allowlist_entries={} gossipsub_scoring=enabled graylist_threshold=-50",
        swarm.behaviour().net_guard.config().max_per_ip,
        swarm.behaviour().net_guard.config().max_total,
        swarm.behaviour().net_guard.config().internal_allowlist.len());
    emit!("bootstrap_peers={}", bootstrap_peers.len());
    emit!("bootstrap_reconnect_interval_seconds={reconnect_interval_secs}");
    emit!("dht_protocol={DHT_PROTOCOL_NAME}");
    emit!("dht_walk_interval_seconds={dht_walk_interval_secs}");
    emit!("revocation_sync_interval_seconds={revocation_sync_interval_secs}");
    emit!("health_interval_seconds={health_interval_secs}");
    emit!("Live trading and broker order submission are not part of this node.");

    let (mut stdin_rx, stdin_reader) = spawn_stdin_reader();
    // EOF is normal for daemonized nodes (stdin is often /dev/null).
    // Disable only the stdin branch; keep polling the swarm for incoming peers.
    let mut stdin_open = true;
    let mut pending_receipts = PendingReceipts::new();
    // Convergence gate (#397/#398/#375/#378): HLC ordering, identity
    // binding, receipt equivocation guard, and quorum writer fence on
    // the verified-receipt commit path. Same-host/process-local only;
    // independent-host evidence remains pending external. A failed
    // claim (e.g. multi-node cluster without quorum voters) leaves the
    // gate absent and every receipt commit is rejected fail-closed.
    let (convergence_cluster, convergence_epoch, convergence_voters) = parse_convergence_config(
        optional_env("OSIRIS_CONVERGENCE_CLUSTER_SIZE")?.as_deref(),
        optional_env("OSIRIS_CONVERGENCE_EPOCH")?.as_deref(),
        optional_env("OSIRIS_CONVERGENCE_VOTERS")?.as_deref(),
        &peer_id,
    )?;
    let convergence_now_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis() as u64)
        .unwrap_or_default();
    // Kept for reachability-aware renewal: a partitioned minority
    // leader must stop renewing instead of fencing itself in forever.
    let convergence_voter_ids = convergence_voters.clone();
    let mut convergence_gate = match ConvergenceGate::new(
        peer_id.to_string(),
        convergence_cluster,
        convergence_epoch,
        convergence_voters,
        convergence_now_ms,
    ) {
        Ok(gate) => Some(gate),
        Err(reason) => {
            emit!("convergence_gate=fenced reason={reason} scope=same-host independent_hosts_verified=false live_trading_authorized=false");
            None
        }
    };
    // Partition-heal edge detector: a fenced->renewed transition is
    // the moment anti-entropy catch-up must run.
    let mut convergence_was_fenced = false;
    if convergence_gate.is_some() {
        emit!("convergence_gate=claimed cluster_size={convergence_cluster} epoch={convergence_epoch} scope=same-host independent_hosts_verified=false live_trading_authorized=false");
    }
    let mut receipt_bridge = VerifiedReceiptBridge::open_configured(
        delivery_receipts_enabled,
        optional_env("OSIRIS_VERIFIED_RECEIPT_SOCKET")?.as_deref(),
        optional_env("OSIRIS_VERIFIED_RECEIPT_SPOOL")?.as_deref(),
        optional_env("OSIRIS_VERIFIED_RECEIPT_LISTENER_PID")?.as_deref(),
    )?;
    let mut receipt_tick = tokio::time::interval(Duration::from_secs(5));
    receipt_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut outbound_tick = tokio::time::interval(Duration::from_millis(250));
    outbound_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut outbound_woken_peers = HashSet::new();
    emit!("delivery_receipts_enabled={delivery_receipts_enabled} receipt_topic={RECEIPT_TOPIC}");
    emit!("verified_receipt_bridge={}", if receipt_bridge.is_some() { "enabled" } else { "disabled" });

    let mut rejection_log_throttle = RejectionLogThrottle::default();
    let mut rejection_log_tick = tokio::time::interval(rejection_log::WINDOW);
    rejection_log_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    // interval's first tick is immediate. Consume it so startup does not
    // flush an empty window before any rejection exists.
    rejection_log_tick.tick().await;
    let mut terminate = install_terminate()?;
    loop {
        tokio::select! {
            signal = wait_shutdown(&mut terminate) => {
                emit_diagnostic_lines(rejection_log_throttle.flush_elapsed(Instant::now()));
                emit!("shutdown_signal={signal}");
                break;
            }
            _ = rejection_log_tick.tick() => {
                emit_diagnostic_lines(rejection_log_throttle.flush_elapsed(Instant::now()));
            }
            alert = async {
                match shadow_alert_rx.as_mut() {
                    Some(rx) => rx.recv().await,
                    None => std::future::pending().await,
                }
            }, if shadow_alert_rx.is_some() => {
                if let Some(alert) = alert {
                    // Advisory publication only: rate-bounded, paper-only
                    // envelope bound to this peer; never an order.
                    if !advisory_publish_gate.allow(Instant::now()) {
                        emit!("shadow_advisory_publish_dropped reason=rate_limited symbol={}", alert.symbol);
                    } else {
                        let issued_at = SystemTime::now()
                            .duration_since(UNIX_EPOCH)
                            .map(|duration| duration.as_secs())
                            .unwrap_or_default();
                        match encode_shadow_advisory(&alert, &peer_id.to_string(), issued_at) {
                            Ok(bytes) => match swarm.behaviour_mut().gossipsub.publish(shadow_advisory_topic.clone(), bytes) {
                                Ok(_) => emit!(
                                    "shadow_advisory_published symbol={} severity={:?} synthetic={} paper_only=true live_trading_authorized=false",
                                    alert.symbol, alert.severity, alert.synthetic),
                                Err(error) => emit!("shadow_advisory_publish_dropped reason=publish_failed error={error}"),
                            },
                            Err(reason) => emit!("shadow_advisory_publish_dropped reason={reason}"),
                        }
                    }
                }
            }
            _ = outbound_tick.tick(), if outbound_queue.is_some() => {
                let Some(queue) = outbound_queue.as_mut() else { continue; };
                let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                // Bound synchronous SQLite/crypto work per swarm turn. A crash
                // after claiming leaves these records held, never auto-reissued.
                for item in queue.claim_due(now, 8)? {
                    let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                    let recipient: PeerId = item.recipient.parse()?;
                    if now < item.enqueued_at {
                        if !queue.hold(item.id, "clock_rollback")? { return Err("outbound_queue_claim_missing".into()); }
                        emit!("outbound_observation_held id={} recipient={recipient} reason=clock_rollback", item.id);
                        continue;
                    }
                    if now.saturating_sub(item.enqueued_at) >= MAX_QUEUE_AGE_SECONDS {
                        if !queue.complete(item.id)? { return Err("outbound_queue_claim_missing".into()); }
                        emit!("outbound_observation_rejected id={} recipient={recipient} reason=queue_expired", item.id);
                        continue;
                    }
                    let recipients = match outbound_publish::recipients() {
                        Ok(recipients) => recipients,
                        Err(reason) => {
                            if !queue.hold(item.id, reason)? { return Err("outbound_queue_claim_missing".into()); }
                            emit!("outbound_observation_held id={} recipient={recipient} reason={reason}", item.id);
                            continue;
                        }
                    };
                    if !recipients.contains(&recipient) {
                        if !queue.complete(item.id)? { return Err("outbound_queue_claim_missing".into()); }
                        emit!("outbound_observation_rejected id={} recipient={recipient} reason=recipient_removed", item.id);
                        continue;
                    }
                    let result = outbound_publish::Publisher {
                        swarm: &mut swarm, topic: &encrypted_topic, identity: &key,
                        transport_key_epoch, key_store: &peer_key_store,
                        trusted: &trusted_peers, revoked: &revoked_peers, peer_trust: &peer_trust,
                        max_observation_age,
                        queue_enqueued_at: Some(item.enqueued_at),
                        queue_storage: Some(queue),
                        receipts_enabled: delivery_receipts_enabled,
                        pending_receipts: &mut pending_receipts, peer_metrics: &mut peer_metrics,
                        peer_metrics_tx: &peer_metrics_tx,
                    }.send(recipient, &item.observation)?;
                    match result {
                        outbound_publish::SendResult::Published => {
                            if !queue.complete(item.id)? { return Err("outbound_queue_claim_missing".into()); }
                        }
                        outbound_publish::SendResult::Unsent(reason) => {
                            let deferred_at = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                            let retry = queue.defer_unsent(item.id, deferred_at)?;
                            if retry {
                                emit!("outbound_observation_deferred id={} recipient={recipient} reason={reason}", item.id);
                            } else {
                                emit!("outbound_observation_held id={} recipient={recipient} reason=retry_limit_reached", item.id);
                            }
                        }
                        outbound_publish::SendResult::Rejected(reason) => {
                            if !queue.complete(item.id)? { return Err("outbound_queue_claim_missing".into()); }
                            emit!("outbound_observation_rejected id={} recipient={recipient} reason={reason}", item.id);
                        }
                        outbound_publish::SendResult::Ambiguous => {
                            if !queue.hold(item.id, "publication_uncertain")? { return Err("outbound_queue_claim_missing".into()); }
                            emit!("outbound_observation_held id={} recipient={recipient} reason=publication_uncertain", item.id);
                        }
                    }
                }
            }
            _ = receipt_tick.tick(), if delivery_receipts_enabled => {
                if let Some(gate) = convergence_gate.as_mut() {
                    let now_ms = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|duration| duration.as_millis() as u64)
                        .unwrap_or_default();
                    // Live reachability view: self plus currently
                    // connected configured voters. A minority partition
                    // stops renewing after the grace window and the
                    // lease fences commits (split-brain prevention).
                    let reachable_voters: Vec<String> = convergence_voter_ids
                        .iter()
                        .filter(|voter| {
                            voter.as_str() == peer_id.to_string()
                                || voter
                                    .parse::<PeerId>()
                                    .map(|voter_peer| swarm.is_connected(&voter_peer))
                                    .unwrap_or(false)
                        })
                        .cloned()
                        .collect();
                    match gate.renew_with_reachability(now_ms, &reachable_voters) {
                        Ok(_) => {
                            if convergence_was_fenced {
                                convergence_was_fenced = false;
                                // Partition healed: request peers'
                                // receipt digest pages so receipts
                                // committed on the other side are
                                // reconciled (missing requested,
                                // equivocated poisoned) instead of
                                // silently diverging.
                                let request_id = revocation_request_id(&peer_id, Some("receipt-sync-heal"));
                                let request = ReceiptSyncMessage::sync_request(
                                    request_id.clone(), peer_id.to_string(), 0,
                                );
                                if let Ok(bytes) = encode_receipt_sync_message(&request) {
                                    let _ = swarm.behaviour_mut().gossipsub.publish(receipt_sync_topic.clone(), bytes);
                                    emit!("receipt_sync_request_sent request_id={request_id} reason=partition_healed scope=same-host independent_hosts_verified=false live_trading_authorized=false");
                                }
                            }
                        }
                        Err(reason) => {
                            convergence_was_fenced = true;
                            emit!("convergence_gate_renew_failed reason={reason} reachable_voters={} scope=same-host independent_hosts_verified=false live_trading_authorized=false", reachable_voters.len());
                        }
                    }
                }
                for (recipient, message_id) in pending_receipts.expire(Instant::now()) {
                    peer_metrics.timeout(&recipient.to_string(), &message_id);
                    publish_snapshot(&peer_metrics_tx, &peer_metrics);
                    let outcome = peer_trust.note_receipt_timeout(recipient, &message_id);
                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, recipient, outcome);
                    emit!("observation_delivery_unconfirmed recipient={recipient} message_id={message_id} reason=receipt_timeout");
                }
                if let Some(bridge) = receipt_bridge.as_mut() {
                    match bridge.pending_events(8) {
                        Ok(events) => {
                            for event in events {
                                let event_id = event.event_id.clone();
                                match bridge.transmit(&event, Duration::from_secs(1)) {
                                    Ok(disposition) => emit!("verified_receipt_ledger_confirmed event_id={event_id} disposition={disposition}"),
                                    Err(reason) => {
                                        emit!("verified_receipt_ledger_deferred event_id={event_id} reason={reason}");
                                        break;
                                    }
                                }
                            }
                        }
                        Err(reason) => emit!("verified_receipt_ledger_deferred reason={reason}"),
                    }
                }
            }
            _ = key_binding_tick.tick() => {
                let issued_at = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                local_key_binding = create_key_binding(
                    &key, &transport_key.public_key, transport_key_epoch,
                    issued_at, issued_at + 30 * 24 * 60 * 60,
                )?;
                binding_announcements.request(Instant::now());
            }
            _ = announcement_tick.tick() => {
                if !binding_announcements.ready(Instant::now()) { continue; }
                let binding_bytes = serde_json::to_vec(&local_key_binding)?;
                match swarm.behaviour_mut().gossipsub.publish(key_binding_topic.clone(), binding_bytes) {
                    Ok(_) => {
                        binding_announcements.completed(true, Instant::now());
                        emit!("key_binding_refreshed epoch={transport_key_epoch}");
                    }
                    Err(error) => {
                        binding_announcements.completed(false, Instant::now());
                        emit!("key_binding_refresh_deferred error={error}");
                    }
                }
            }
            _ = binding_reannounce_tick.tick() => {
                // Re-announce only while at least one subscriber has not yet
                // sent us a verified binding: that peer may still be missing
                // ours. Once every subscriber is known, silence; a late
                // joiner re-arms the cadence until its binding arrives.
                let any_subscriber_unbound = key_binding_subscribers.iter().any(|subscriber| {
                    matches!(peer_key_store.get(&subscriber.to_string()), Ok(None))
                });
                if any_subscriber_unbound {
                    binding_announcements.request(Instant::now());
                }
            }
            _ = health_tick.tick() => {
                match peer_trust.decay_tick() {
                    Ok(effects) => {
                        for (peer, effect) in effects {
                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, peer, Ok(effect));
                        }
                    }
                    Err(error) => emit!("peer_trust_decay_deferred error={error}"),
                }
                let snapshot = build_health_snapshot(&peer_id, started_at, &swarm, &bootstrap_peers, relay_readiness(&relay_addresses, &active_relay_reservations), relay_addresses.len(), active_relay_reservations.len());
                let connected_peers = snapshot.connected_peers;
                let connected_bootstrap_peers = snapshot.bootstrap_peers_connected;
                health_tx.send_replace(snapshot);
                publish_snapshot(&peer_metrics_tx, &peer_metrics);
                emit!(
                    "node_health status=alive ready={} peer_id={} uptime_seconds={} connected_peers={} bootstrap_peers_connected={}/{}",
                    build_health_snapshot(&peer_id, started_at, &swarm, &bootstrap_peers, relay_readiness(&relay_addresses, &active_relay_reservations), relay_addresses.len(), active_relay_reservations.len()).ready,
                    peer_id,
                    started_at.elapsed().as_secs(),
                    connected_peers,
                    connected_bootstrap_peers,
                    bootstrap_peers.len()
                );
            }
            _ = revocation_sync_tick.tick(), if revocation_registry.is_some() => {
                let request_id = revocation_request_id(&peer_id, None);
                remember_revocation_request(&mut pending_revocation_requests, request_id.clone(), None);
                let request = serde_json::to_vec(&RevocationSyncMessage::SyncRequestPageV2 { request_id: request_id.clone(), requester_peer_id: peer_id.to_string(), after_peer_id: None })?;
                match swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), request) {
                    Ok(message_id) => emit!("revocation_anti_entropy_request_sent request_id={request_id} message_id={message_id}"),
                    Err(error) => emit!("revocation_anti_entropy_request_deferred error={error}"),
                }
            }
            _ = reconnect_tick.tick() => {
                reconnect_tick_count = reconnect_tick_count.saturating_add(1);
                let reconnect_now = Instant::now();
                for peer in expire_pending_dials(&mut pending_dials, reconnect_now) {
                    emit!("pending_dial_expired peer={peer} ttl_seconds={}", PENDING_DIAL_TTL.as_secs());
                }
                relay_reservation_refused.retain(|_, refused_at| {
                    reconnect_now.saturating_duration_since(*refused_at) < RELAY_RESERVATION_COOLDOWN
                });
                // Reservations with no acceptance/renewal confirmation
                // inside the liveness window are presumed dead even if
                // the relay connection is still up: drop the listener
                // so the maintain logic below re-requests a fresh one
                // instead of advertising a dead circuit.
                let reservation_now_ms = SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .map(|duration| duration.as_millis() as u64)
                    .unwrap_or_default();
                for stale_peer in reservation_tracker.expire_stale(reservation_now_ms) {
                    if let Ok(stale_peer_id) = stale_peer.parse::<PeerId>() {
                        active_relay_reservations.remove(&stale_peer_id);
                        if let Some(listener) = relay_listeners.remove(&stale_peer_id) {
                            let _ = swarm.remove_listener(listener);
                        }
                        emit!("relay_reservation_stale relay_peer={stale_peer_id} action=re_request scope=same-host");
                    }
                }
                let relay_dial_candidates: Vec<PeerId> = relay_addresses.iter().filter_map(|(relay_peer, _)| {
                    let dial = relay_maintain_action(RelayLinkView {
                        allowed: admits(relay_peer, &trusted_peers, &revoked_peers, &peer_trust),
                        connected: swarm.is_connected(relay_peer),
                        pending_dial: pending_dials.contains_key(relay_peer),
                        has_listener: relay_listeners.contains_key(relay_peer),
                        reservation_refused: relay_reservation_refused.contains_key(relay_peer),
                        hop_capable: relay_hop_capable.contains(relay_peer),
                    }) == RelayMaintainAction::Dial
                        && !reconnect_backoff_active(&reconnect_failures, relay_peer, reconnect_tick_count);
                    dial.then_some(*relay_peer)
                }).collect();
                let bootstrap_dial_candidates: Vec<PeerId> = bootstrap_peers.iter().filter_map(|(bootstrap_peer, _)| {
                    let dial = admits(bootstrap_peer, &trusted_peers, &revoked_peers, &peer_trust)
                        && !swarm.is_connected(bootstrap_peer)
                        && !pending_dials.contains_key(bootstrap_peer)
                        && !reconnect_backoff_active(&reconnect_failures, bootstrap_peer, reconnect_tick_count);
                    dial.then_some(*bootstrap_peer)
                }).collect();
                let (scheduled_dials, next_cursor) = schedule_reconnect_dials(
                    &relay_dial_candidates, &bootstrap_dial_candidates, MAX_RECONNECT_DIALS_PER_TICK, reconnect_dial_cursor,
                );
                reconnect_dial_cursor = next_cursor;
                let scheduled_dials: HashSet<PeerId> = scheduled_dials.into_iter().collect();
                let waiting = relay_dial_candidates.iter().chain(bootstrap_dial_candidates.iter())
                    .filter(|peer| !scheduled_dials.contains(peer))
                    .collect::<HashSet<_>>();
                if !waiting.is_empty() {
                    emit!("reconnect_dials_deferred selected={} waiting={}", scheduled_dials.len(), waiting.len());
                }
                for (relay_peer, address) in &relay_addresses {
                    match relay_maintain_action(RelayLinkView {
                        allowed: admits(relay_peer, &trusted_peers, &revoked_peers, &peer_trust),
                        connected: swarm.is_connected(relay_peer),
                        pending_dial: pending_dials.contains_key(relay_peer),
                        has_listener: relay_listeners.contains_key(relay_peer),
                        reservation_refused: relay_reservation_refused.contains_key(relay_peer),
                        hop_capable: relay_hop_capable.contains(relay_peer),
                    }) {
                        RelayMaintainAction::Hold => {}
                        RelayMaintainAction::Dial if !scheduled_dials.contains(relay_peer) => {}
                        RelayMaintainAction::Dial => match swarm.dial(address.clone()) {
                            Ok(()) => {
                                pending_dials.insert(*relay_peer, reconnect_now);
                                reconnect_dials_in_flight.insert(*relay_peer);
                                emit!("relay_reconnect_attempt peer={relay_peer}");
                            }
                            Err(error) => {
                                let (attempts, skips) = record_reconnect_failure(&mut reconnect_failures, *relay_peer, reconnect_tick_count);
                                emit!("relay_reconnect_error peer={relay_peer} error={error}");
                                emit!("reconnect_backoff peer={relay_peer} skip_ticks={skips} attempts={attempts}");
                            }
                        },
                        RelayMaintainAction::RequestReservation => {
                            match swarm.listen_on(address.clone().with(libp2p::multiaddr::Protocol::P2pCircuit)) {
                                Ok(listener) => {
                                    relay_listeners.insert(*relay_peer, listener);
                                    emit!("relay_reservation_requested=true relay_peer={relay_peer}");
                                }
                                Err(error) => emit!("relay_reservation_error peer={relay_peer} error={error}"),
                            }
                        }
                    }
                }
                // No configured relay, or stably behind NAT with every
                // configured reservation down: ask up to two
                // already-connected, policy-allowed bootstrap peers for
                // a reservation instead (NAT fallback).
                if auto_relay_enabled
                    && (relay_addresses.is_empty()
                        || (nat_private_stable && active_relay_reservations.is_empty()))
                {
                    let mut auto_relay_requests = 0usize;
                    for (bootstrap_peer, address) in &bootstrap_peers {
                        if auto_relay_requests >= 2 { break; }
                        if relay_listeners.contains_key(bootstrap_peer)
                            || active_relay_reservations.contains(bootstrap_peer)
                            || relay_reservation_refused.contains_key(bootstrap_peer)
                            || !relay_hop_capable.contains(bootstrap_peer) { continue; }
                        if !swarm.is_connected(bootstrap_peer)
                            || !admits(bootstrap_peer, &trusted_peers, &revoked_peers, &peer_trust) { continue; }
                        match swarm.listen_on(address.clone().with(libp2p::multiaddr::Protocol::P2pCircuit)) {
                            Ok(listener) => {
                                relay_listeners.insert(*bootstrap_peer, listener);
                                auto_relay_requests += 1;
                                emit!("auto_relay_reservation_requested=true relay_peer={bootstrap_peer}");
                            }
                            Err(error) => emit!("auto_relay_reservation_error peer={bootstrap_peer} error={error}"),
                        }
                    }
                }
                for (bootstrap_peer, address) in &bootstrap_peers {
                    if admits(bootstrap_peer, &trusted_peers, &revoked_peers, &peer_trust)
                        && !swarm.is_connected(bootstrap_peer)
                        && !pending_dials.contains_key(bootstrap_peer)
                        && scheduled_dials.contains(bootstrap_peer) {
                        match swarm.dial(address.clone()) {
                            Ok(()) => {
                                pending_dials.insert(*bootstrap_peer, reconnect_now);
                                reconnect_dials_in_flight.insert(*bootstrap_peer);
                                emit!("bootstrap_reconnect_attempt peer={bootstrap_peer}");
                            }
                            Err(error) => {
                                let (attempts, skips) = record_reconnect_failure(&mut reconnect_failures, *bootstrap_peer, reconnect_tick_count);
                                emit!("bootstrap_reconnect_error peer={bootstrap_peer} error={error}");
                                emit!("reconnect_backoff peer={bootstrap_peer} skip_ticks={skips} attempts={attempts}");
                            }
                        }
                    }
                }
                if !bootstrap_peers.is_empty() && trusted_peers.is_none() {
                    if bootstrap_refresh_blocked(bootstrap_peers.iter().filter(|(peer, _)| !swarm.is_connected(peer)).map(|(peer, _)| {
                        reconnect_backoff_active(&reconnect_failures, peer, reconnect_tick_count)
                    })) {
                        emit!("dht_bootstrap_refresh_skipped=reconnect_backoff");
                    } else {
                        match swarm.behaviour_mut().kademlia.bootstrap() {
                            Ok(query_id) => emit!("dht_bootstrap_refresh={query_id:?}"),
                            Err(error) => emit!("dht_bootstrap_refresh_skipped={error:?}"),
                        }
                    }
                }
            }
            _ = dht_walk_tick.tick(), if trusted_peers.is_none() => {
                // Random-target walk: over time this visits the whole DHT and
                // surfaces peers the node has never seen before. Skipped in
                // allowlist mode: query dials would only reach peers the
                // policy then disconnects.
                let query = swarm.behaviour_mut().kademlia.get_closest_peers(PeerId::random());
                emit!("dht_walk_started query={query:?}");
            }
            seeds = seed_rx.recv(), if seed_channel_open => {
                seed_channel_open = false;
                match seeds {
                    Some(Ok(body)) => {
                        let fetched_at = SystemTime::now()
                            .duration_since(UNIX_EPOCH)
                            .map(|duration| duration.as_secs())
                            .unwrap_or_default();
                        let mut dialed = 0usize;
                        for (seed_peer, seed_address) in parse_seed_list(&body) {
                            if seed_peer == peer_id || swarm.is_connected(&seed_peer) { continue; }
                            if !admits(&seed_peer, &trusted_peers, &revoked_peers, &peer_trust) {
                                emit!("bootstrap_seed_ignored peer={seed_peer} reason=not_in_trusted_peer_allowlist");
                                continue;
                            }
                            // A community seed file must never point this
                            // node at its own loopback/link-local realm.
                            if !discovery_address_allowed(&seed_peer, &seed_address, false) {
                                emit!("bootstrap_seed_ignored peer={seed_peer} reason=discovery_address_not_allowed");
                                continue;
                            }
                            swarm.behaviour_mut().kademlia.add_address(&seed_peer, seed_address.clone());
                            // Cap dials (and durable cache writes) at the
                            // pending-outgoing budget; remaining seeds stay
                            // in the DHT routing table for later queries.
                            if dialed >= MAX_PENDING_OUTGOING { continue; }
                            let _ = peer_cache.remember(&seed_peer.to_string(), &[seed_address.to_string()], "seed", fetched_at);
                            match swarm.dial(seed_address) {
                                Ok(()) => {
                                    dialed += 1;
                                    pending_dials.insert(seed_peer, Instant::now());
                                    emit!("bootstrap_seed_dial peer={seed_peer}");
                                }
                                Err(error) => emit!("bootstrap_seed_skipped peer={seed_peer} error={error}"),
                            }
                        }
                        if dialed > 0 { let _ = swarm.behaviour_mut().kademlia.bootstrap(); }
                        emit!("bootstrap_seed_fetch=applied dialed={dialed}");
                    }
                    Some(Err(error)) => emit!("bootstrap_seed_fetch=failed error={error}"),
                    None => {}
                }
            }
            event = swarm.select_next_some() => match event {
                SwarmEvent::NewListenAddr { listener_id, address } => {
                    let address = local_listen_address(address, peer_id);
                    emit!("listener_ready listener={listener_id:?} address={address}");
                    if let Some(relay_peer) = relay_listeners.iter()
                        .find(|(_, id)| **id == listener_id)
                        .map(|(peer, _)| *peer) {
                        emit!("relay_reserved_address={address} relay_peer={relay_peer}");
                    }
                }
                SwarmEvent::ListenerError { listener_id, error } => {
                    emit!("listener_error listener={listener_id:?} error={error}");
                }
                SwarmEvent::ListenerClosed { listener_id, addresses, reason } => {
                    emit!("listener_closed listener={listener_id:?} addresses={addresses:?} reason={reason:?}");
                    if let Some(relay_peer) = relay_listeners.iter()
                        .find(|(_, id)| **id == listener_id)
                        .map(|(peer, _)| *peer) {
                        relay_listeners.remove(&relay_peer);
                        active_relay_reservations.remove(&relay_peer);
                        reservation_tracker.forget(&relay_peer.to_string());
                        // A peer that cannot serve reservations must not be
                        // re-dialed every reconnect tick: each attempt opens a
                        // fresh connection, and the churn can starve the
                        // peer's inbound capacity for real subscribers.
                        if format!("{reason:?}").contains("Unsupported") {
                            relay_reservation_refused.insert(relay_peer, Instant::now());
                            emit!("relay_reservation_refused relay_peer={relay_peer} cooldown_seconds=1800");
                        }
                    }
                }
                SwarmEvent::Dialing { peer_id: target, connection_id } => {
                    if let Some(target_peer) = target {
                        pending_dials.entry(target_peer).or_insert_with(Instant::now);
                    }
                    emit!("outgoing_dial_started peer={target:?} connection={connection_id:?}");
                }
                SwarmEvent::OutgoingConnectionError { peer_id: target, connection_id, error } => {
                    if let Some(target_peer) = target {
                        pending_dials.remove(&target_peer);
                        let configured = bootstrap_peers.iter().any(|(peer, _)| *peer == target_peer)
                            || relay_addresses.iter().any(|(peer, _)| *peer == target_peer);
                        if configured && take_reconnect_dial(&mut reconnect_dials_in_flight, &target_peer) {
                            let (attempts, skips) = record_reconnect_failure(&mut reconnect_failures, target_peer, reconnect_tick_count);
                            emit!("reconnect_backoff peer={target_peer} skip_ticks={skips} attempts={attempts}");
                        }
                    }
                    emit!("outgoing_connection_error peer={target:?} connection={connection_id:?} error={error}");
                }
                SwarmEvent::IncomingConnectionError { connection_id, local_addr, send_back_addr, error, peer_id: denied_peer } => {
                    if let Some(peer) = denied_peer {
                        if !admits(&peer, &trusted_peers, &revoked_peers, &peer_trust) {
                            emit!("peer_rejected={peer} reason=not_in_trusted_peer_allowlist");
                        }
                    }
                    emit!("incoming_connection_error connection={connection_id:?} local={local_addr} remote={send_back_addr} error={error}");
                }
                SwarmEvent::ConnectionEstablished { peer_id, endpoint, connection_id, num_established, .. } => {
                    pending_dials.remove(&peer_id);
                    reconnect_dials_in_flight.remove(&peer_id);
                    emit!("connection_established_detail peer={peer_id} endpoint={endpoint:?} connection={connection_id:?} total={num_established}");
                    if !admits(&peer_id, &trusted_peers, &revoked_peers, &peer_trust) {
                        emit!("peer_rejected={peer_id} reason=not_in_trusted_peer_allowlist");
                        let _ = swarm.disconnect_peer_id(peer_id);
                        continue;
                    }
                    if !relay_only_allows_connection(
                        relay_only_enabled, endpoint.is_relayed(),
                        relay_peer_ids.contains(&peer_id),
                    ) {
                        emit!("peer_rejected={peer_id} reason=relay_only_direct_connection");
                        // Close only this direct connection; a relayed
                        // connection to the same peer stays up.
                        let _ = swarm.close_connection(connection_id);
                        continue;
                    }
                    reconnect_failures.remove(&peer_id);
                    peer_metrics.connected(&peer_id.to_string());
                    publish_snapshot(&peer_metrics_tx, &peer_metrics);
                    emit!("peer_connected={peer_id}");
                    emit!("peer_connection_path peer={peer_id} relayed={}", endpoint.is_relayed());
                    let connected_at = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                    if discovery_address_allowed(&peer_id, endpoint.get_remote_address(), true) {
                        if let Err(error) = peer_cache.remember(
                            &peer_id.to_string(),
                            &[endpoint.get_remote_address().to_string()],
                            "connection",
                            connected_at,
                        ) {
                            emit!("peer_cache_write_deferred peer={peer_id} error={error}");
                        }
                    }
                    if let Some((relay_peer, address)) = relay_addresses.iter()
                        .find(|(relay_peer, _)| *relay_peer == peer_id) {
                        if !relay_listeners.contains_key(relay_peer) {
                            match swarm.listen_on(address.clone().with(libp2p::multiaddr::Protocol::P2pCircuit)) {
                                Ok(listener) => { relay_listeners.insert(peer_id, listener); emit!("relay_reservation_requested=true relay_peer={peer_id}"); }
                                Err(error) => emit!("relay_reservation_error peer={peer_id} error={error}"),
                            }
                        }
                    }
                }
                SwarmEvent::ConnectionClosed { peer_id, cause, num_established, .. } => {
                    emit!("peer_disconnected={peer_id} cause={cause:?} remaining={num_established}");
                    if num_established == 0 {
                        outbound_woken_peers.remove(&peer_id);
                        // GossipSub emits Unsubscribed only for an explicit
                        // unsubscribe RPC, not on disconnect; without this
                        // cleanup both sets grow without bound under peer
                        // churn (one entry per Sybil identity, forever).
                        key_binding_subscribers.remove(&peer_id);
                        relay_hop_capable.remove(&peer_id);
                        peer_metrics.disconnected(&peer_id.to_string());
                        publish_snapshot(&peer_metrics_tx, &peer_metrics);
                        let outcome = peer_trust.note_disconnect(peer_id);
                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, peer_id, outcome);
                        active_relay_reservations.remove(&peer_id);
                        reservation_tracker.forget(&peer_id.to_string());
                        if let Some(listener) = relay_listeners.remove(&peer_id) {
                            let _ = swarm.remove_listener(listener);
                        }
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Mdns(mdns::Event::Discovered(peers))) => {
                    for (peer, address) in peers {
                        if !admits(&peer, &trusted_peers, &revoked_peers, &peer_trust) {
                            emit!("mdns_peer_ignored={peer} reason=not_in_trusted_peer_allowlist");
                            continue;
                        }
                        if !discovery_address_allowed(&peer, &address, true) { continue; }
                        let discovered_at = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                        let _ = peer_cache.remember(&peer.to_string(), &[address.to_string()], "mdns", discovered_at);
                        swarm.behaviour_mut().kademlia.add_address(&peer, address.clone());
                        if !swarm.is_connected(&peer) && !pending_dials.contains_key(&peer) {
                            match swarm.dial(address) {
                                Ok(()) => {
                                    pending_dials.insert(peer, Instant::now());
                                    emit!("mdns_peer_dial_started={peer}");
                                }
                                Err(error) => emit!("mdns_peer_dial_error peer={peer} error={error}"),
                            }
                        }
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Mdns(mdns::Event::Expired(peers))) => {
                    for (peer, address) in peers {
                        swarm.behaviour_mut().kademlia.remove_address(&peer, &address);
                        emit!("mdns_peer_expired={peer}");
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Gossipsub(gossipsub::Event::Subscribed { peer_id: subscribed_peer_id, topic })) => {
                    if !admits(&subscribed_peer_id, &trusted_peers, &revoked_peers, &peer_trust) {
                        emit!("peer_rejected={subscribed_peer_id} reason=not_in_trusted_peer_allowlist");
                        let _ = swarm.disconnect_peer_id(subscribed_peer_id);
                        continue;
                    }
                    emit!("gossipsub_subscribed peer={subscribed_peer_id} topic={}", rejection_log::log_token(topic.as_str()));
                    if topic.as_str() == ENCRYPTED_TOPIC_NAME {
                        if let Some(queue) = outbound_queue.as_mut() {
                            // Only a configured, allowed recipient's first subscription
                            // on this connection cohort can accelerate its deferred work.
                            let is_recipient = outbound_publish::recipients()
                                .is_ok_and(|recipients| recipients.contains(&subscribed_peer_id));
                            if is_recipient && outbound_woken_peers.insert(subscribed_peer_id) {
                                let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                                let woken = queue.wake_deferred_recipient(&subscribed_peer_id.to_string(), now)?;
                                if woken > 0 {
                                    emit!("outbound_observation_rearmed recipient={subscribed_peer_id} count={woken}");
                                    outbound_tick.reset_immediately();
                                }
                            }
                        }
                    }
                    // One connection subscribes to several topics. Announcing
                    // on each event floods all subscribers during cohort startup.
                    if topic.as_str() == KEY_BINDING_TOPIC_NAME {
                        key_binding_subscribers.insert(subscribed_peer_id);
                        binding_announcements.request(Instant::now());
                    }
                    if topic.as_str() == RECEIPT_SYNC_TOPIC && delivery_receipts_enabled && convergence_gate.is_some() {
                        // New sync peer (startup or partition heal):
                        // ask for its receipt digest page from offset 0.
                        let request_id = revocation_request_id(&peer_id, Some("receipt-sync-subscribed"));
                        let request = ReceiptSyncMessage::sync_request(
                            request_id.clone(), peer_id.to_string(), 0,
                        );
                        if let Ok(bytes) = encode_receipt_sync_message(&request) {
                            let _ = swarm.behaviour_mut().gossipsub.publish(receipt_sync_topic.clone(), bytes);
                            emit!("receipt_sync_request_sent request_id={request_id} reason=peer_subscribed peer={subscribed_peer_id} scope=same-host independent_hosts_verified=false live_trading_authorized=false");
                        }
                    }
                    if topic.as_str() == REVOCATION_TOPIC_NAME && revocation_registry.is_some() {
                        let request_id = revocation_request_id(&peer_id, None);
                        remember_revocation_request(&mut pending_revocation_requests, request_id.clone(), Some(subscribed_peer_id));
                        let request = serde_json::to_vec(&RevocationSyncMessage::SyncRequestPageV2 { request_id, requester_peer_id: peer_id.to_string(), after_peer_id: None })?;
                        let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), request);
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Gossipsub(gossipsub::Event::Unsubscribed { peer_id: unsubscribed_peer_id, topic })) => {
                    if topic.as_str() == KEY_BINDING_TOPIC_NAME {
                        key_binding_subscribers.remove(&unsubscribed_peer_id);
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Gossipsub(gossipsub::Event::Message {
                    propagation_source, message_id, message,
                })) => {
                    let authenticated_source = message.source.unwrap_or(propagation_source);
                    // validate_messages holds the frame in the mesh cache
                    // until this report; Reject stops honest nodes from
                    // amplifying invalid or unauthorized traffic. Local
                    // handling below still runs for evidence/trust.
                    let disposition_now = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|duration| duration.as_secs())
                        .unwrap_or_default();
                    let disposition = gossip_forwarding_disposition(
                        message.topic.as_str(),
                        &message.data,
                        &authenticated_source,
                        message.source.is_some()
                            && admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust),
                        e2ee_enabled,
                        max_observation_age,
                        disposition_now,
                        revocation_registry.as_ref().map(|registry| registry.authority_hex()),
                    );
                    swarm.behaviour_mut().gossipsub.report_message_validation_result(
                        &message_id, &propagation_source, disposition,
                    );

                    if message.topic.as_str() == SHADOW_ADVISORY_TOPIC {
                        // Advisory only: validated, deduplicated, logged.
                        // Never turned into an order or any other action.
                        if !shadow_gossip_enabled {
                            continue;
                        }
                        let source_allowed = message.source.is_some()
                            && admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust);
                        if !source_allowed {
                            emit!("shadow_advisory_rejected peer={authenticated_source} reason=publisher_not_allowed");
                            continue;
                        }
                        match decode_shadow_advisory(&message.data, &authenticated_source.to_string(), disposition_now) {
                            Ok(advisory) => {
                                if advisory_dedup.first_seen(&message.data, advisory.expires_at, disposition_now) {
                                    emit!(
                                        "shadow_advisory_received publisher={} severity={:?} symbol={} synthetic={} paper_only={} live_trading_authorized={} contributors={} message={}",
                                        advisory.publisher_peer_id, advisory.alert.severity,
                                        advisory.alert.symbol, advisory.alert.synthetic,
                                        advisory.alert.paper_only, advisory.alert.live_trading_authorized,
                                        advisory.alert.contributors.join(","), advisory.alert.message);
                                }
                            }
                            Err(reason) => emit!("shadow_advisory_rejected peer={authenticated_source} reason={reason}"),
                        }
                        continue;
                    }
                    if message.topic.as_str() == RECEIPT_TOPIC {
                        if !delivery_receipts_enabled {
                            continue;
                        }
                        // Never infer the receipt signer from the forwarding peer.
                        let source_allowed = message.source.is_some()
                            && admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust);
                        let propagation_allowed = admits(&propagation_source, &trusted_peers, &revoked_peers, &peer_trust);
                        if !source_allowed || !propagation_allowed {
                            emit!("delivery_receipt_rejected peer={authenticated_source} reason=publisher_not_allowed");
                            continue;
                        }
                        if message.data.len() > MAX_RECEIPT_BYTES {
                            emit!("delivery_receipt_rejected peer={authenticated_source} reason=receipt_too_large");
                            continue;
                        }
                        let receipt: DeliveryReceipt = match decode_delivery_receipt(&message.data) {
                            Ok(receipt) => receipt,
                            Err(reason) => {
                                emit!("delivery_receipt_rejected peer={authenticated_source} reason={reason}");
                                continue;
                            }
                        };
                        // Receipts gossip mesh-wide; most are addressed to
                        // other senders. Drop those (and receipts with no
                        // pending local attempt) before any binding lookup
                        // or signature verification.
                        if receipt.sender_peer_id != peer_id.to_string() {
                            continue;
                        }
                        if !pending_receipts.has_pending(&authenticated_source, &receipt.message_id) {
                            emit_diagnostic_lines(rejection_log_throttle.rejected(RECEIPT_TOPIC, &authenticated_source.to_string(), "receipt_no_pending_attempt", Instant::now()));
                            continue;
                        }
                        let binding_record = match peer_key_store.get(&authenticated_source.to_string()) {
                            Ok(Some(record)) => record,
                            Ok(None) => {
                                emit!("delivery_receipt_rejected peer={authenticated_source} reason=recipient_key_binding_missing");
                                continue;
                            }
                            Err(error) => {
                                emit!("delivery_receipt_rejected peer={authenticated_source} reason=key_store_error error={error}");
                                continue;
                            }
                        };
                        let receipt_now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                        let binding = match verify_key_binding(&binding_record, receipt_now, binding_record.key_epoch) {
                            Ok(binding) if binding.peer_id == authenticated_source => binding,
                            _ => {
                                emit!("delivery_receipt_rejected peer={authenticated_source} reason=recipient_key_binding_invalid");
                                continue;
                            }
                        };
                        let policy = AdmissionPolicy {
                            authenticated_source_allowed: source_allowed,
                            propagation_source_allowed: propagation_allowed,
                        };
                        // Signature verification first (Rust trust
                        // boundary); only verified behaviour reaches the
                        // convergence gate: quorum writer fence, HLC
                        // skew bound, identity-fingerprint binding, and
                        // the NodeSync equivocation guard. Any gate
                        // rejection fails closed before bridge/commit.
                        let verified = pending_receipts.verify(
                            &receipt, &authenticated_source, &peer_id,
                            &binding.identity_public_key, receipt_now, Instant::now(), policy,
                        );
                        let verified = match verified {
                            Ok(event) => {
                                let fingerprint = format!(
                                    "{:x}",
                                    Sha256::digest(binding.identity_public_key.encode_protobuf())
                                );
                                match convergence_gate.as_mut() {
                                    Some(gate) => gate
                                        .admit_verified_receipt(
                                            &event.recipient_peer_id,
                                            &fingerprint,
                                            &event.message_id,
                                            &event.envelope_sha256,
                                            event.accepted_at,
                                            receipt_now,
                                        )
                                        .map(|_outcome| event),
                                    None => Err("convergence_gate_fenced"),
                                }
                            }
                            Err(reason) => Err(reason),
                        };
                        match verified {
                            Ok(event) => {
                                peer_metrics.verified_receipt(&event.recipient_peer_id, &event.message_id, Instant::now());
                                publish_snapshot(&peer_metrics_tx, &peer_metrics);
                                if let Some(bridge) = receipt_bridge.as_mut() {
                                    // Spool the verified event before dropping the pending attempt.
                                    match bridge.enqueue(&event) {
                                        Ok(()) => {
                                            match pending_receipts.commit_verified(&event, Instant::now()) {
                                                Ok(()) => {
                                                    if event.recipient_peer_id == authenticated_source.to_string() {
                                                        let outcome = peer_trust.note_verified_receipt(authenticated_source, &event.message_id);
                                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                                    }
                                                    emit!(
                                                        "observation_delivery_acknowledged recipient={} message_id={} envelope_sha256={} admission=validated_decrypted_replay_recorded",
                                                        receipt.recipient_peer_id, receipt.message_id, receipt.envelope_sha256,
                                                    );
                                                }
                                                Err(reason) => emit!("verified_receipt_pending_commit_failed event_id={} reason={reason}", event.event_id),
                                            }
                                            match bridge.transmit(&event, Duration::from_secs(1)) {
                                                Ok(disposition) => emit!("verified_receipt_ledger_confirmed event_id={} disposition={disposition}", event.event_id),
                                                Err(reason) => emit!("verified_receipt_ledger_deferred event_id={} reason={reason}", event.event_id),
                                            }
                                        }
                                        Err(reason) => emit!("delivery_receipt_rejected peer={authenticated_source} reason=spool_failed detail={reason}"),
                                    }
                                } else {
                                    match pending_receipts.commit_verified(&event, Instant::now()) {
                                        Ok(()) => {
                                            if event.recipient_peer_id == authenticated_source.to_string() {
                                                let outcome = peer_trust.note_verified_receipt(authenticated_source, &event.message_id);
                                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                            }
                                            emit!(
                                                "observation_delivery_acknowledged recipient={} message_id={} envelope_sha256={} admission=validated_decrypted_replay_recorded",
                                                receipt.recipient_peer_id, receipt.message_id, receipt.envelope_sha256,
                                            );
                                        }
                                        Err(reason) => emit!("delivery_receipt_rejected peer={authenticated_source} reason={reason}"),
                                    }
                                }
                            }
                            Err(reason) => {
                                if reason == "receipt_signature_invalid" {
                                    let outcome = peer_trust.note_malformed(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                } else if reason == "receipt_equivocation" {
                                    let outcome = peer_trust.note_equivocation(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                } else if reason == "identity_rebind"
                                    || reason == "fingerprint_already_bound"
                                {
                                    let outcome = peer_trust.note_identity_rebind(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                }
                                emit!("delivery_receipt_rejected peer={authenticated_source} reason={reason}");
                            }
                        }
                        continue;
                    }

                    if message.topic.as_str() == RECEIPT_SYNC_TOPIC {
                        // Receipt anti-entropy (partition recovery /
                        // multi-node sync). Digest pages are planning
                        // input only: reconcile reports missing keys
                        // and poisons equivocated ones, but no receipt
                        // commits here -- requested copies still pass
                        // signature verification and the convergence
                        // gate on the receipt topic.
                        if !delivery_receipts_enabled {
                            continue;
                        }
                        let source_allowed = message.source.is_some()
                            && admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust);
                        if !source_allowed {
                            emit_diagnostic_lines(rejection_log_throttle.rejected(RECEIPT_SYNC_TOPIC, &authenticated_source.to_string(), "peer_not_allowed", Instant::now()));
                            continue;
                        }
                        let decoded_sync = decode_receipt_sync_message(&message.data);
                        match decoded_sync {
                            Ok(ReceiptSyncMessage::SyncRequest { request_id, requester_peer_id, offset, .. }) => {
                                if requester_peer_id != authenticated_source.to_string() {
                                    let outcome = peer_trust.note_malformed(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                    emit!("receipt_sync_request_rejected source={propagation_source} reason=invalid_request_binding");
                                    continue;
                                }
                                if !receipt_sync_responder.allow(&authenticated_source, 1, Instant::now()) {
                                    emit_diagnostic_lines(rejection_log_throttle.rejected(RECEIPT_SYNC_TOPIC, &authenticated_source.to_string(), "receipt_sync_rate_limited", Instant::now()));
                                    continue;
                                }
                                if let Some(gate) = convergence_gate.as_ref() {
                                    let digests = gate.receipt_digest_page(offset, RECEIPT_SYNC_PAGE_SIZE);
                                    let count = digests.len();
                                    let page = ReceiptSyncMessage::digest_page(
                                        request_id.clone(), requester_peer_id,
                                        peer_id.to_string(), offset, digests,
                                    );
                                    match encode_receipt_sync_message(&page) {
                                        Ok(bytes) => {
                                            let _ = swarm.behaviour_mut().gossipsub.publish(receipt_sync_topic.clone(), bytes);
                                            emit!("receipt_sync_page_sent request_id={request_id} requester={authenticated_source} offset={offset} entries={count} scope=same-host independent_hosts_verified=false live_trading_authorized=false");
                                        }
                                        Err(reason) => emit!("receipt_sync_page_deferred request_id={request_id} reason={reason}"),
                                    }
                                }
                            }
                            Ok(page @ ReceiptSyncMessage::DigestPage { .. }) => {
                                let ReceiptSyncMessage::DigestPage { request_id, requester_peer_id, responder_peer_id, offset, next_offset, .. } = &page else { continue; };
                                let (request_id, requester_peer_id, responder_peer_id, offset, next_offset) =
                                    (request_id.clone(), requester_peer_id.clone(), responder_peer_id.clone(), *offset, *next_offset);
                                if responder_peer_id != authenticated_source.to_string() {
                                    let outcome = peer_trust.note_malformed(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                    emit!("receipt_sync_page_rejected source={propagation_source} reason=invalid_responder_binding");
                                    continue;
                                }
                                // Pages addressed to other requesters are
                                // not our catch-up state.
                                if requester_peer_id != peer_id.to_string() {
                                    continue;
                                }
                                let tuples = page.digest_tuples();
                                if let Some(gate) = convergence_gate.as_mut() {
                                    match gate.reconcile_receipt_page(&tuples) {
                                        Ok(plan) => {
                                            emit!("receipt_sync_reconciled request_id={request_id} responder={authenticated_source} offset={offset} already_have={} request_missing={} equivocated={} scope=same-host independent_hosts_verified=false live_trading_authorized=false",
                                                plan.already_have, plan.request_missing.len(), plan.equivocated.len());
                                            if !plan.equivocated.is_empty() {
                                                let outcome = peer_trust.note_equivocation(authenticated_source);
                                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                            }
                                        }
                                        Err(reason) => emit!("receipt_sync_reconcile_rejected request_id={request_id} responder={authenticated_source} reason={reason}"),
                                    }
                                }
                                if let Some(next) = next_offset {
                                    let request = ReceiptSyncMessage::sync_request(
                                        request_id.clone(), peer_id.to_string(), next,
                                    );
                                    if let Ok(bytes) = encode_receipt_sync_message(&request) {
                                        let _ = swarm.behaviour_mut().gossipsub.publish(receipt_sync_topic.clone(), bytes);
                                    }
                                }
                            }
                            Err(reason) => {
                                emit_diagnostic_lines(rejection_log_throttle.rejected(RECEIPT_SYNC_TOPIC, &authenticated_source.to_string(), reason, Instant::now()));
                            }
                        }
                        continue;
                    }

                    if message.topic.as_str() == KEY_BINDING_TOPIC_NAME {
                        if !admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust) {
                            emit_diagnostic_lines(rejection_log_throttle.rejected(KEY_BINDING_TOPIC_NAME, &authenticated_source.to_string(), "peer_not_allowed", Instant::now()));
                            continue;
                        }
                        match decode_key_binding(&message.data) {
                            Ok(record) => {
                                let peer_key = authenticated_source.to_string();
                                let existing = match peer_key_store.get(&peer_key) {
                                    Ok(existing) => existing,
                                    Err(error) => {
                                        emit!("key_binding_rejected peer={authenticated_source} reason=key_store_error error={error}");
                                        continue;
                                    }
                                };
                                let minimum_epoch = existing.as_ref()
                                    .map(|binding| binding.key_epoch).unwrap_or(1);
                                let binding_now = SystemTime::now()
                                    .duration_since(UNIX_EPOCH)
                                    .map(|duration| duration.as_secs())
                                    .unwrap_or_default();
                                match verify_key_binding(&record, binding_now, minimum_epoch) {
                                    Ok(verified) if verified.peer_id == authenticated_source => {
                                        if !binding_refresh_needed(existing.as_ref(), &record, binding_now) {
                                            // Verified re-announcement that does
                                            // not meaningfully extend validity:
                                            // no durable write; log acceptance
                                            // once per peer per process.
                                            if note_binding_accepted_logged(&mut binding_accepted_logged, authenticated_source) {
                                                emit!("key_binding_accepted peer={authenticated_source} epoch={} durable=true", verified.key_epoch);
                                            }
                                            continue;
                                        }
                                        match peer_key_store.upsert_verified(&record) {
                                            Ok(()) => {
                                                let outcome = peer_trust.note_verified_epoch(authenticated_source, verified.key_epoch);
                                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                                note_binding_accepted_logged(&mut binding_accepted_logged, authenticated_source);
                                                emit!("key_binding_accepted peer={authenticated_source} epoch={} durable=true", verified.key_epoch);
                                            }
                                            Err(error) => emit!("key_binding_rejected peer={authenticated_source} reason=durable_store_rejected error={error}"),
                                        }
                                    }
                                    Ok(_) => {
                                        let outcome = peer_trust.note_malformed(authenticated_source);
                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        emit!("key_binding_rejected peer={authenticated_source} reason=publisher_peer_id_mismatch");
                                    }
                                    Err(error) => {
                                        if error == "key_binding_epoch_rollback" {
                                            let outcome = peer_trust.note_epoch_rollback(authenticated_source, record.key_epoch, minimum_epoch);
                                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        } else if error == "key_binding_signature_invalid"
                                            || error == "key_binding_peer_id_mismatch"
                                        {
                                            // The gossip signer is the record's
                                            // claimed publisher; a bad signature
                                            // or identity mismatch is the
                                            // source's own malformed traffic.
                                            // Expiry/clock errors are not
                                            // penalized.
                                            let outcome = peer_trust.note_malformed(authenticated_source);
                                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        }
                                        emit!("key_binding_rejected peer={authenticated_source} reason={error}");
                                    }
                                }
                            }
                            Err(error) => {
                                let outcome = peer_trust.note_malformed(authenticated_source);
                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                emit!("key_binding_rejected peer={authenticated_source} reason=invalid_record error={error}");
                            }
                        }
                        continue;
                    }
                    if message.topic.as_str() == ENCRYPTED_TOPIC_NAME {
                        if !e2ee_enabled {
                            emit!("encrypted_message_ignored reason=e2ee_disabled");
                            continue;
                        }
                        let parsed_envelope = if !admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust) {
                            Err(())
                        } else {
                            run_if_peer_allowed(
                                &authenticated_source, &trusted_peers, &revoked_peers,
                                || decode_encrypted_envelope(&message.data),
                            )
                        };
                        let parsed_envelope = match parsed_envelope {
                            Ok(parsed) => parsed,
                            Err(()) => {
                                emit_diagnostic_lines(rejection_log_throttle.rejected(ENCRYPTED_TOPIC_NAME, &authenticated_source.to_string(), "peer_not_allowed", Instant::now()));
                                continue;
                            }
                        };
                        match parsed_envelope {
                            Ok(envelope) if envelope.sender_peer_id == authenticated_source.to_string()
                                && envelope.recipient_peer_id == peer_id.to_string() => {
                                let binding_record = match peer_key_store.get(&authenticated_source.to_string()) {
                                    Ok(Some(record)) => record,
                                    Ok(None) => {
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason=sender_key_binding_missing");
                                        continue;
                                    }
                                    Err(error) => {
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason=key_store_error error={error}");
                                        continue;
                                    }
                                };
                                let sender_binding = match verify_key_binding(
                                    &binding_record,
                                    SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs(),
                                    envelope.sender_key_epoch,
                                ) {
                                    Ok(binding) if binding.key_epoch == envelope.sender_key_epoch => binding,
                                    _ => {
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason=sender_key_binding_invalid");
                                        continue;
                                    }
                                };
                                let plaintext = match decrypt_for_recipient(
                                    &envelope, &sender_binding, &peer_id, transport_key_epoch,
                                    transport_key.private_key(),
                                    SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs(),
                                ) {
                                    Ok(plaintext) => plaintext,
                                    Err(error) => {
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason={error}");
                                        continue;
                                    }
                                };
                                match admit_decrypted_observation(
                                    &plaintext, &format!("{}:{}", envelope.sender_peer_id, envelope.message_id),
                                    max_observation_age, &mut replay_guard,
                                ) {
                                    Ok(observation) => {
                                        emit!(
                                            "encrypted_observation_received peer={} instrument={} provider={} observed_at={} payload_sha256={} payload_bytes={}",
                                            authenticated_source,
                                            rejection_log::log_token(&observation.instrument),
                                            rejection_log::log_token(&observation.provider),
                                            observation.observed_at, observation.payload_sha256, observation.payload.len()
                                        );
                                        if delivery_receipts_enabled {
                                            // Admit and sync the replay journal before attesting reception.
                                            // Only ciphertext metadata is put on the receipt topic.
                                            let envelope_sha256 = format!("{:x}", Sha256::digest(&message.data));
                                            let accepted_at = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                                            match create_receipt(
                                                &key, &authenticated_source, &envelope.message_id,
                                                &envelope_sha256, accepted_at,
                                            ) {
                                                Ok(receipt) => {
                                                    let bytes = serde_json::to_vec(&receipt)?;
                                                    match swarm.behaviour_mut().gossipsub.publish(receipt_topic.clone(), bytes) {
                                                        Ok(_) => emit!(
                                                            "delivery_receipt_published sender={authenticated_source} recipient={peer_id} message_id={} envelope_sha256={envelope_sha256}",
                                                            envelope.message_id,
                                                        ),
                                                        Err(error) => emit!("delivery_receipt_deferred sender={authenticated_source} reason=publish_failed error={error}"),
                                                    }
                                                }
                                                Err(reason) => emit!("delivery_receipt_deferred sender={authenticated_source} reason={reason}"),
                                            }
                                        }
                                    }
                                    Err(EncryptedObservationError::Invalid(reason)) => {
                                        let outcome = peer_trust.note_malformed(authenticated_source);
                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason=invalid_plaintext_observation detail={reason}");
                                    }
                                    Err(EncryptedObservationError::Replay) => {
                                        let outcome = peer_trust.note_replay(authenticated_source);
                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        emit!("encrypted_message_rejected peer={authenticated_source} reason=replay_detected");
                                    }
                                    Err(EncryptedObservationError::Storage(error)) => emit!("encrypted_message_rejected peer={authenticated_source} reason=replay_store_error error={error}"),
                                }
                            }
                            Ok(_) => emit!("encrypted_message_discarded reason=not_for_this_recipient_or_sender_mismatch"),
                            Err(error) => {
                                let outcome = peer_trust.note_malformed(authenticated_source);
                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                emit!("encrypted_message_rejected peer={authenticated_source} reason=invalid_envelope error={error}");
                            }
                        }
                        continue;
                    }

                    if message.topic.as_str() == REVOCATION_TOPIC_NAME {
                        let authenticated_source = message.source.unwrap_or(propagation_source);
                        if !admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust) {
                            emit_diagnostic_lines(rejection_log_throttle.rejected(REVOCATION_TOPIC_NAME, &authenticated_source.to_string(), "peer_not_allowed", Instant::now()));
                            continue;
                        }
                        let Some(registry) = revocation_registry.as_mut() else {
                            emit_diagnostic_lines(rejection_log_throttle.rejected(REVOCATION_TOPIC_NAME, &authenticated_source.to_string(), "revocation_sync_disabled", Instant::now()));
                            continue;
                        };
                        pending_revocation_requests.retain(|_, request| request.created.elapsed() <= REVOCATION_REQUEST_TTL);
                        match decode_sync_message_bytes(&message.data) {
                            Ok(RevocationSyncMessage::SyncRequest) => {
                                if !revocation_responder.allow(&authenticated_source, 16, Instant::now()) {
                                    emit_diagnostic_lines(rejection_log_throttle.rejected(REVOCATION_TOPIC_NAME, &authenticated_source.to_string(), "revocation_sync_rate_limited", Instant::now()));
                                    continue;
                                }
                                let records = registry.records();
                                let count = records.len();
                                let snapshot = RevocationSyncMessage::Snapshot(records);
                                match serde_json::to_vec(&snapshot) {
                                    Ok(bytes) if bytes.len() <= 2 * 1024 * 1024 => {
                                        let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), bytes);
                                        emit!("revocation_sync_snapshot_sent requester={propagation_source} records={count}");
                                    }
                                    Ok(_) => emit!("revocation_sync_snapshot_deferred requester={propagation_source} records={count} reason=snapshot_exceeds_gossip_limit_use_v2_paging"),
                                    Err(error) => emit!("revocation_sync_snapshot_deferred requester={propagation_source} error={error}"),
                                }
                            }
                            Ok(RevocationSyncMessage::SyncRequestPage { after_peer_id }) => {
                                if !revocation_responder.allow(&authenticated_source, 1, Instant::now()) {
                                    emit_diagnostic_lines(rejection_log_throttle.rejected(REVOCATION_TOPIC_NAME, &authenticated_source.to_string(), "revocation_sync_rate_limited", Instant::now()));
                                    continue;
                                }
                                let (records, next_cursor) = registry.page_after(after_peer_id.as_deref(), REVOCATION_SYNC_PAGE_SIZE);
                                let count = records.len();
                                let page = RevocationSyncMessage::SnapshotPage { records, next_cursor: next_cursor.clone() };
                                match serde_json::to_vec(&page) {
                                    Ok(bytes) => {
                                        let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), bytes);
                                        emit!("revocation_sync_page_sent requester={propagation_source} records={count} next_page={}", next_cursor.is_some());
                                    }
                                    Err(error) => emit!("revocation_sync_page_deferred requester={propagation_source} error={error}"),
                                }
                            }
                            Ok(RevocationSyncMessage::SyncRequestPageV2 { request_id, requester_peer_id, after_peer_id }) => {
                                if requester_peer_id != authenticated_source.to_string() || request_id.len() != 64 || !request_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                                    let outcome = peer_trust.note_malformed(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                    emit!("revocation_sync_request_rejected source={propagation_source} reason=invalid_request_binding");
                                    continue;
                                }
                                if !revocation_responder.allow(&authenticated_source, 1, Instant::now()) {
                                    emit_diagnostic_lines(rejection_log_throttle.rejected(REVOCATION_TOPIC_NAME, &authenticated_source.to_string(), "revocation_sync_rate_limited", Instant::now()));
                                    continue;
                                }
                                let (records, next_cursor) = registry.page_after(after_peer_id.as_deref(), REVOCATION_SYNC_PAGE_SIZE);
                                let count = records.len();
                                let page = RevocationSyncMessage::SnapshotPageV2 {
                                    request_id: request_id.clone(), requester_peer_id,
                                    responder_peer_id: peer_id.to_string(), records, next_cursor: next_cursor.clone(),
                                };
                                match serde_json::to_vec(&page) {
                                    Ok(bytes) => {
                                        let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), bytes);
                                        emit!("revocation_sync_page_v2_sent request_id={request_id} requester={propagation_source} records={count} next_page={}", next_cursor.is_some());
                                    }
                                    Err(error) => emit!("revocation_sync_page_v2_deferred request_id={request_id} error={error}"),
                                }
                            }
                            Ok(RevocationSyncMessage::Record(record)) => {
                                match apply_synced_revocation(registry, record.clone(), true) {
                                    Ok(SyncedRevocation::Applied(peer)) => {
                                        let sequence = record.sequence;
                                        deny_peer(&mut revoked_peers, peer);
                                        swarm.behaviour_mut().peer_blocklist.block_peer(peer);
                                        let _ = peer_cache.remove(&record.peer_id);
                                        if let Ok(bytes) = serde_json::to_vec(&RevocationSyncMessage::Record(record)) {
                                            let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), bytes);
                                        }
                                        let outcome = peer_trust.note_signed_revocation(peer, sequence);
                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, peer, outcome);
                                        emit!("signed_peer_revocation_applied peer={peer} source={propagation_source}");
                                        let _ = swarm.disconnect_peer_id(peer);
                                    }
                                    Ok(SyncedRevocation::StaleOrReplay) => emit!("revocation_record_ignored reason=replay_or_stale"),
                                    Err(error) => {
                                        let outcome = peer_trust.note_malformed(authenticated_source);
                                        record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                        emit!("revocation_record_rejected source={propagation_source} error={error}");
                                    }
                                }
                            }
                            Ok(RevocationSyncMessage::Snapshot(records)) => {
                                match apply_synced_revocations(registry, records, true) {
                                    Ok(outcome) => {
                                        let applied = outcome.applied.len();
                                        if outcome.invalid > 0 {
                                            let trust_outcome = peer_trust.note_malformed(authenticated_source);
                                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, trust_outcome);
                                        }
                                        enforce_applied_revocations(&mut swarm, &peer_cache, &mut revoked_peers, &mut peer_trust, outcome.applied, propagation_source);
                                        emit!("revocation_sync_snapshot_applied source={propagation_source} applied={applied} stale={} invalid={}", outcome.stale, outcome.invalid);
                                    }
                                    Err(error) => emit!("revocation_sync_snapshot_deferred source={propagation_source} error={error}"),
                                }
                            }
                            Ok(RevocationSyncMessage::SnapshotPageV2 { request_id, requester_peer_id, responder_peer_id, records, next_cursor }) => {
                                if requester_peer_id != peer_id.to_string()
                                    || responder_peer_id != authenticated_source.to_string()
                                    || !admit_revocation_response(&mut pending_revocation_requests, &request_id, authenticated_source) {
                                    emit!("revocation_sync_response_rejected source={propagation_source} reason=unmatched_or_wrong_peer_binding");
                                    continue;
                                }
                                // The request stays pending for other
                                // responders until its TTL; this responder
                                // is recorded so its replayed page cannot
                                // retrigger apply/publish work.
                                match apply_synced_revocations(registry, records, true) {
                                    Ok(outcome) => {
                                        let applied = outcome.applied.len();
                                        if outcome.invalid > 0 {
                                            let trust_outcome = peer_trust.note_malformed(authenticated_source);
                                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, trust_outcome);
                                        }
                                        enforce_applied_revocations(&mut swarm, &peer_cache, &mut revoked_peers, &mut peer_trust, outcome.applied, propagation_source);
                                        emit!("revocation_sync_page_v2_applied request_id={request_id} source={propagation_source} applied={applied} stale={} invalid={} has_more={}", outcome.stale, outcome.invalid, next_cursor.is_some());
                                    }
                                    Err(error) => {
                                        emit!("revocation_sync_page_v2_deferred request_id={request_id} error={error}");
                                        continue;
                                    }
                                }
                                if let Some(cursor) = next_cursor {
                                    let next_id = revocation_request_id(&peer_id, Some(&cursor));
                                    remember_revocation_request(&mut pending_revocation_requests, next_id.clone(), Some(authenticated_source));
                                    let request = RevocationSyncMessage::SyncRequestPageV2 {
                                        request_id: next_id, requester_peer_id: peer_id.to_string(), after_peer_id: Some(cursor),
                                    };
                                    match serde_json::to_vec(&request) {
                                        Ok(bytes) => {
                                            let _ = swarm.behaviour_mut().gossipsub.publish(revocation_topic.clone(), bytes);
                                        }
                                        Err(error) => emit!("revocation_sync_next_page_deferred error={error}"),
                                    }
                                }
                            }
                            Ok(RevocationSyncMessage::SnapshotPage { .. }) => {
                                emit!("revocation_sync_response_rejected source={propagation_source} reason=legacy_unbound_page");
                            }
                            Err(error) => {
                                let outcome = peer_trust.note_malformed(authenticated_source);
                                record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                emit!("revocation_sync_message_rejected peer={propagation_source} error={error}");
                            }
                        }
                        continue;
                    }
                    if !admits(&propagation_source, &trusted_peers, &revoked_peers, &peer_trust)
                        || !admits(&authenticated_source, &trusted_peers, &revoked_peers, &peer_trust) {
                        emit!("message_rejected peer={authenticated_source} reason=not_in_trusted_peer_allowlist");
                        continue;
                    }
                    if e2ee_enabled {
                        emit!("plaintext_message_rejected peer={propagation_source} reason=e2ee_required");
                        continue;
                    }
                    match parse_observation(&message.data, max_observation_age) {
                        Ok(envelope) => {
                            match replay_guard.record_if_new(&envelope) {
                                Ok(true) => emit!(
                                    "observation_received peer={} instrument={} provider={} observed_at={} payload_sha256={} payload_bytes={}",
                                    propagation_source,
                                    rejection_log::log_token(&envelope.instrument),
                                    rejection_log::log_token(&envelope.provider),
                                    envelope.observed_at, envelope.payload_sha256, envelope.payload.len()
                                ),
                                Ok(false) => {
                                    let outcome = peer_trust.note_replay(authenticated_source);
                                    record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                                    emit!("message_rejected peer={propagation_source} reason=replay_detected");
                                }
                                Err(error) => {
                                    eprintln!("message_rejected peer={propagation_source} reason=replay_store_error error={error}");
                                    continue;
                                }
                            }
                        }
                        _ => {
                            let outcome = peer_trust.note_malformed(authenticated_source);
                            record_trust(&mut peer_trust, &mut swarm, &peer_cache, &revoked_peers, authenticated_source, outcome);
                            eprintln!("rejected_message peer={propagation_source} reason=invalid_envelope");
                        }
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Relay(relay::client::Event::ReservationReqAccepted { relay_peer_id, renewal, .. })) => {
                    if (relay_addresses.iter().any(|(configured, _)| *configured == relay_peer_id)
                        || relay_listeners.contains_key(&relay_peer_id))
                        && admits(&relay_peer_id, &trusted_peers, &revoked_peers, &peer_trust) {
                        active_relay_reservations.insert(relay_peer_id);
                        let confirmed_ms = SystemTime::now()
                            .duration_since(UNIX_EPOCH)
                            .map(|duration| duration.as_millis() as u64)
                            .unwrap_or_default();
                        let _ = reservation_tracker.confirm(&relay_peer_id.to_string(), confirmed_ms);
                        emit!("relay_reservation_accepted=true relay_peer={relay_peer_id} renewal={renewal} active_reservations={}", active_relay_reservations.len());
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Relay(event)) => {
                    emit!("relay_client_event={event:?}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::RelayServer(event)) => {
                    emit!("relay_server_event={event:?}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::Autonat(autonat::Event::StatusChanged { old, new })) => {
                    emit!("autonat_status old={old:?} new={new:?}");
                    // NAT/relay policy: a stable private verdict with no
                    // live reservation must obtain one (configured relay
                    // maintain loop, or bootstrap fallback on the
                    // reconnect tick); public keeps any reservation as
                    // fallback. Same-host policy only, not host evidence.
                    let status = match new {
                        autonat::NatStatus::Public(_) => NatStatus::Public,
                        autonat::NatStatus::Private => NatStatus::Private,
                        autonat::NatStatus::Unknown => NatStatus::Unknown,
                    };
                    let action = nat_tracker.observe(status, active_relay_reservations.len());
                    nat_private_stable = nat_tracker.stable_status() == NatStatus::Private;
                    let action_label = match action {
                        NatRelayAction::EnsureRelayReservation => "ensure_relay_reservation",
                        NatRelayAction::HoldRelayFallback => "hold_relay_fallback",
                        NatRelayAction::DirectPreferred => "direct_preferred",
                        NatRelayAction::ProbeNat => "probe_nat",
                    };
                    emit!("nat_relay_policy action={action_label} stable_status={:?} active_reservations={} scope=same-host independent_hosts_verified=false live_trading_authorized=false", nat_tracker.stable_status(), active_relay_reservations.len());
                }
                SwarmEvent::Behaviour(BehaviourEvent::Autonat(event)) => {
                    emit!("autonat_event={event:?}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::Dcutr(dcutr::Event { remote_peer_id, result })) => {
                    match result {
                        Ok(_) => emit!("hole_punch_succeeded peer={remote_peer_id}"),
                        Err(error) => emit!("hole_punch_failed peer={remote_peer_id} error={error}"),
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Upnp(upnp::Event::NewExternalAddr { external_addr: address, .. })) => {
                    // Router-supplied, so validate before advertising:
                    // a confused/hostile LAN gateway must not make this
                    // node advertise loopback, link-local/metadata,
                    // CGNAT, multicast or circuit endpoints as its
                    // reachable address. Then cap distinct advertised
                    // addresses so the external set stays bounded.
                    if !acceptable_external_address(&address) {
                        emit!("upnp_external_address_ignored={address} reason=invalid_external_address");
                    } else if upnp_external_addresses.contains(&address)
                        || upnp_external_addresses.len() < 4
                    {
                        upnp_external_addresses.insert(address.clone());
                        swarm.add_external_address(address.clone());
                        emit!("upnp_external_address={address}");
                    } else {
                        emit!("upnp_external_address_ignored={address} reason=external_address_cap");
                    }
                }
                SwarmEvent::Behaviour(BehaviourEvent::Upnp(upnp::Event::ExpiredExternalAddr { external_addr: address, .. })) => {
                    upnp_external_addresses.remove(&address);
                    swarm.remove_external_address(&address);
                    emit!("upnp_external_address_expired={address}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::Upnp(event)) => {
                    emit!("upnp_event={event:?}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::Kademlia(kad::Event::OutboundQueryProgressed {
                    result: kad::QueryResult::GetClosestPeers(Ok(found)),
                    ..
                })) => {
                    // Random-walk result: feed every discovered peer back into the
                    // DHT and dial a bounded number of new, policy-allowed peers so
                    // the mesh grows across the internet without operator action.
                    let mut dialed = 0usize;
                    for peer_info in &found.peers {
                        let discovered = peer_info.peer_id;
                        if discovered == peer_id || swarm.is_connected(&discovered) || pending_dials.contains_key(&discovered) { continue; }
                        if !admits(&discovered, &trusted_peers, &revoked_peers, &peer_trust) {
                            emit!("dht_peer_ignored peer={discovered} reason=not_in_trusted_peer_allowlist");
                            continue;
                        }
                        let addrs: Vec<Multiaddr> = peer_info.addrs.iter()
                            .filter(|address| discovery_address_allowed(&discovered, address, false))
                            .take(4)
                            .cloned()
                            .collect();
                        if addrs.is_empty() { continue; }
                        for address in &addrs {
                            swarm.behaviour_mut().kademlia.add_address(&discovered, address.clone());
                        }
                        let discovered_at = SystemTime::now()
                            .duration_since(UNIX_EPOCH)
                            .map(|duration| duration.as_secs())
                            .unwrap_or_default();
                        let cache_addresses: Vec<String> = addrs.iter().map(ToString::to_string).collect();
                        let _ = peer_cache.remember(&discovered.to_string(), &cache_addresses, "dht", discovered_at);
                        if dialed >= 4 { continue; }
                        let dial = DialOpts::peer_id(discovered)
                            .addresses(addrs)
                            .build();
                        match swarm.dial(dial) {
                            Ok(()) => {
                                dialed += 1;
                                pending_dials.insert(discovered, Instant::now());
                                emit!("dht_peer_dial_started peer={discovered}");
                            }
                            Err(error) => emit!("dht_peer_dial_skipped peer={discovered} error={error}"),
                        }
                    }
                    emit!("dht_walk_finished peers_found={} dialed={dialed}", found.peers.len());
                }
                SwarmEvent::Behaviour(BehaviourEvent::Kademlia(
                    kad::Event::InboundRequest { .. },
                )) => {
                    // Peer-controlled and arbitrarily frequent (FindNode,
                    // rejected PutRecord/AddProvider): logging each one
                    // is a log-flood vector. The zero-capacity store
                    // already refused any record/provider write.
                }
                SwarmEvent::Behaviour(BehaviourEvent::Kademlia(event)) => {
                    println!("dht_event={event:?}");
                }
                SwarmEvent::Behaviour(BehaviourEvent::Identify(identify::Event::Received { peer_id: identified_peer, info, .. })) => {
                    // Feed observed listen addresses into the DHT so the routing
                    // table keeps growing from real peers, not just bootstrap config.
                    if identified_peer == peer_id { continue; }
                    if !admits(&identified_peer, &trusted_peers, &revoked_peers, &peer_trust) {
                        emit!("identify_ignored peer={identified_peer} reason=not_in_trusted_peer_allowlist");
                        continue;
                    }
                    let listen_addrs: Vec<Multiaddr> = info.listen_addrs.iter()
                        .filter(|address| discovery_address_allowed(&identified_peer, address, false))
                        .take(8)
                        .cloned()
                        .collect();
                    let added = listen_addrs.len();
                    for address in &listen_addrs {
                        swarm.behaviour_mut().kademlia.add_address(&identified_peer, address.clone());
                    }
                    let identified_at = SystemTime::now()
                        .duration_since(UNIX_EPOCH)
                        .map(|duration| duration.as_secs())
                        .unwrap_or_default();
                    if !listen_addrs.is_empty() {
                        let cache_addresses: Vec<String> = listen_addrs.iter().map(ToString::to_string).collect();
                        let _ = peer_cache.remember(&identified_peer.to_string(), &cache_addresses, "identify", identified_at);
                    }
                    let advertises_relay_hop = info.protocols.iter()
                        .any(|protocol| *protocol == libp2p::relay::HOP_PROTOCOL_NAME);
                    if advertises_relay_hop {
                        relay_hop_capable.insert(identified_peer);
                    } else {
                        relay_hop_capable.remove(&identified_peer);
                    }
                    emit!("identify_received peer={identified_peer} agent={} dht_addrs_added={added} relay_hop={advertises_relay_hop}", rejection_log::log_token(&info.agent_version));
                }
                SwarmEvent::Behaviour(BehaviourEvent::Identify(
                    identify::Event::Sent { .. } | identify::Event::Pushed { .. },
                )) => {
                    // Routine per-connection chatter; Received is logged
                    // above and Error below. Logging every Sent lets
                    // connection churn flood the log.
                }
                SwarmEvent::Behaviour(BehaviourEvent::Identify(event)) => {
                    println!("identify_event={event:?}");
                }
                _ => {}
            },
            stdin_line = stdin_rx.recv(), if stdin_open => match stdin_line {
                Some(StdinLine::Oversized) => {
                    eprintln!("publish_rejected reason=stdin_line_too_large");
                }
                Some(StdinLine::InvalidUtf8) => {
                    eprintln!("publish_rejected reason=stdin_line_invalid_utf8");
                }
                Some(StdinLine::Line(line)) if !line.trim().is_empty() => {
                    let envelope = match parse_observation(line.as_bytes(), max_observation_age) {
                        Ok(envelope) => envelope,
                        Err(reason) => {
                            eprintln!("publish_rejected reason={reason}");
                            continue;
                        }
                    };
                    if e2ee_enabled {
                        let recipients = match outbound_publish::recipients() {
                            Ok(recipients) => recipients,
                            Err(reason) => {
                                emit!("publish_rejected reason={reason}");
                                continue;
                            }
                        };
                        let plaintext = serde_json::to_vec(&envelope)?;
                        for recipient in recipients {
                            if !admits(&recipient, &trusted_peers, &revoked_peers, &peer_trust) {
                                emit!("publish_rejected recipient={recipient} reason=recipient_not_allowed");
                                continue;
                            }
                            if let Some(queue) = outbound_queue.as_mut() {
                                let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
                                match queue.enqueue(&recipient.to_string(), &plaintext, now) {
                                    Ok(inserted) => emit!("outbound_observation_queued recipient={recipient} duplicate={}", !inserted),
                                    Err(reason) => emit!("publish_rejected recipient={recipient} reason={reason}"),
                                }
                            } else {
                                // Preserve the existing direct path when queue storage is unconfigured.
                                let _ = outbound_publish::Publisher {
                                    swarm: &mut swarm, topic: &encrypted_topic, identity: &key,
                                    transport_key_epoch, key_store: &peer_key_store,
                                    trusted: &trusted_peers, revoked: &revoked_peers, peer_trust: &peer_trust,
                                    max_observation_age,
                                    queue_enqueued_at: None,
                                    queue_storage: None,
                                    receipts_enabled: delivery_receipts_enabled,
                                    pending_receipts: &mut pending_receipts, peer_metrics: &mut peer_metrics,
                                    peer_metrics_tx: &peer_metrics_tx,
                                }.send(recipient, &plaintext)?;
                            }
                        }
                    } else {
                        match swarm.behaviour_mut().gossipsub.publish(topic.clone(), line.into_bytes()) {
                            Ok(_) => emit!("observation_published"),
                            Err(error) => emit!("observation_publish_deferred error={error}"),
                        }
                    }
                }
                Some(StdinLine::Line(_)) => {}
                None => {
                    emit!("stdin_eof=ignored_daemon_mode");
                    stdin_open = false;
                }
            }
        }
    }

    // The stdin reader blocks on a pipe that may never reach EOF;
    // abort it so runtime shutdown cannot hang on SIGTERM/SIGINT.
    stdin_reader.abort();
    Ok(())
}
