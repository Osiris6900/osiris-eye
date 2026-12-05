//! Process-local admission integration for peer trust.
//!
//! One OS process drives the real key-binding, key-store, and signed-revocation
//! code, then applies those authenticated results to reputation and quarantine.
//! This is not a multi-host measurement and does not authorize live trading.

#[path = "../src/e2ee.rs"]
mod e2ee;
#[path = "../src/peer_auth.rs"]
mod peer_auth;
#[path = "../src/peer_key_store.rs"]
mod peer_key_store;
#[path = "../src/peer_trust.rs"]
mod peer_trust;
#[path = "../src/revocation.rs"]
mod revocation;

use ed25519_dalek::{Signer, SigningKey};
use e2ee::{create_key_binding, decrypt_for_recipient, encrypt_for_recipient, verify_key_binding, TransportKeyPair};
use libp2p::{identity, PeerId};
use peer_auth::{deny_peer, is_peer_allowed, run_if_peer_allowed};
use peer_key_store::PeerKeyStore;
use peer_trust::{PeerTrust, QuarantineReason, TrustEffect, SCORE_MIN, SCORE_NEUTRAL};
use revocation::{apply_synced_revocation, RevocationRegistry, RevocationSyncMessage, SignedRevocationRecord, SyncedRevocation};
use serde::Serialize;
use std::{collections::HashSet, fs, time::{SystemTime, UNIX_EPOCH}};

const SCHEMA: &str = "osiris.revocation.v1";

#[derive(Serialize)]
struct SigningPayload<'a> {
    schema: &'a str,
    authority_key: &'a str,
    peer_id: &'a str,
    sequence: u64,
    issued_at: u64,
    reason_code: &'a str,
}

fn encode_hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn signed_revocation(key: &SigningKey, peer: PeerId, sequence: u64) -> SignedRevocationRecord {
    let authority_key = encode_hex(key.verifying_key().as_bytes());
    let mut record = SignedRevocationRecord {
        schema: SCHEMA.into(),
        authority_key,
        peer_id: peer.to_string(),
        sequence,
        issued_at: 1_700_000_000,
        reason_code: "operator_compromise".into(),
        signature: String::new(),
    };
    let payload = serde_json::to_vec(&SigningPayload {
        schema: &record.schema,
        authority_key: &record.authority_key,
        peer_id: &record.peer_id,
        sequence: record.sequence,
        issued_at: record.issued_at,
        reason_code: &record.reason_code,
    }).unwrap();
    record.signature = encode_hex(&key.sign(&payload).to_bytes());
    record
}

fn temp_path(label: &str, suffix: &str) -> std::path::PathBuf {
    let nonce = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    std::env::temp_dir().join(format!("osiris-trust-{label}-{}-{nonce}.{suffix}", std::process::id()))
}

fn admits(peer: &PeerId, trusted: &Option<HashSet<PeerId>>, revoked: &Option<HashSet<PeerId>>, trust: &PeerTrust) -> bool {
    trust.admits(peer, is_peer_allowed(peer, trusted, revoked))
}

#[test]
fn process_local_rotation_rollback_and_revocation_gate_admission() {
    let now = 1_700_000_100u64;
    let sender = identity::Keypair::generate_ed25519();
    let sender_epoch1 = TransportKeyPair::generate();
    let recipient = identity::Keypair::generate_ed25519();
    let recipient_transport = TransportKeyPair::generate();
    let sender_peer = PeerId::from(sender.public());
    let recipient_peer = PeerId::from(recipient.public());
    let trusted = Some(HashSet::from([sender_peer]));
    let revoked = None;
    let store_path = temp_path("keys", "sqlite3");
    let trust_path = temp_path("quarantine", "json");
    let registry_path = temp_path("revocation", "json");

    let epoch1 = create_key_binding(&sender, &sender_epoch1.public_key, 1, now - 10, now + 600).unwrap();
    let binding1 = verify_key_binding(&epoch1, now, 1).unwrap();
    let mut store = PeerKeyStore::open(store_path.clone()).unwrap();
    store.upsert_verified(&epoch1).unwrap();
    let mut trust = PeerTrust::open(Some(trust_path.clone())).unwrap();
    assert_eq!(trust.note_verified_epoch(sender_peer, binding1.key_epoch).unwrap(), TrustEffect::Unchanged);
    assert_eq!(trust.score(&sender_peer), SCORE_NEUTRAL);
    assert!(admits(&sender_peer, &trusted, &revoked, &trust));

    let envelope = encrypt_for_recipient(
        &sender, 1, &recipient_peer.to_string(), &recipient_transport.public_key,
        1, b"process-local-observation", now, now + 120,
    ).unwrap();
    let recipient_secret = x25519_dalek::StaticSecret::from(recipient_transport.private_bytes());
    let mut decrypts = 0u32;
    let plaintext = if admits(&sender_peer, &trusted, &revoked, &trust) {
        run_if_peer_allowed(&sender_peer, &trusted, &revoked, || {
            decrypts += 1;
            decrypt_for_recipient(&envelope, &binding1, &recipient_peer, 1, &recipient_secret, now).unwrap()
        }).unwrap()
    } else {
        panic!("allowlisted peer was quarantined before any abuse");
    };
    assert_eq!(plaintext, b"process-local-observation");
    assert_eq!(decrypts, 1);

    // Honest transport-key rotation keeps the PeerId and does not buy score.
    let sender_epoch2 = TransportKeyPair::generate();
    let epoch2 = create_key_binding(&sender, &sender_epoch2.public_key, 2, now, now + 600).unwrap();
    let binding2 = verify_key_binding(&epoch2, now, 1).unwrap();
    store.upsert_verified(&epoch2).unwrap();
    assert_eq!(trust.note_verified_epoch(sender_peer, binding2.key_epoch).unwrap(), TrustEffect::Unchanged);
    assert_eq!(trust.score(&sender_peer), SCORE_NEUTRAL);
    assert!(admits(&sender_peer, &trusted, &revoked, &trust));

    // Restart the durable key store in this same process. A lower epoch fails closed.
    drop(store);
    let mut restarted_store = PeerKeyStore::open(store_path.clone()).unwrap();
    let stored = restarted_store.get(&sender_peer.to_string()).unwrap().unwrap();
    assert_eq!(stored.key_epoch, 2);
    match verify_key_binding(&epoch1, now, stored.key_epoch) {
        Err("key_binding_epoch_rollback") => {}
        Err(error) => panic!("unexpected rollback error: {error}"),
        Ok(_) => panic!("rolled-back key binding was accepted"),
    }
    let rollback_error = restarted_store.upsert_verified(&epoch1).unwrap_err().to_string();
    assert!(rollback_error.contains("rollback"), "{rollback_error}");
    assert_eq!(trust.note_epoch_rollback(sender_peer, epoch1.key_epoch, stored.key_epoch).unwrap(), TrustEffect::Quarantined);
    assert_eq!(trust.reason(&sender_peer), Some(QuarantineReason::EpochRollback));
    assert!(!admits(&sender_peer, &trusted, &revoked, &trust));
    let mut entered = false;
    if admits(&sender_peer, &trusted, &revoked, &trust) {
        run_if_peer_allowed(&sender_peer, &trusted, &revoked, || { entered = true; }).unwrap();
    }
    assert!(!entered);

    // Quarantine tombstone survives a process-local reopen. Credit does not.
    drop(trust);
    let mut trust = PeerTrust::open(Some(trust_path.clone())).unwrap();
    assert!(trust.is_quarantined(&sender_peer));
    assert_eq!(trust.score(&sender_peer), SCORE_MIN);
    assert!(!trust.report().multi_host_measured);
    assert!(!trust.report().live_trading_authorized);

    // A later higher epoch clears the sticky rollback reason only.
    // Admission stays denied until the score quarantine itself recovers.
    let sender_epoch3 = TransportKeyPair::generate();
    let epoch3 = create_key_binding(&sender, &sender_epoch3.public_key, 3, now + 1, now + 600).unwrap();
    let binding3 = verify_key_binding(&epoch3, now + 1, 2).unwrap();
    restarted_store.upsert_verified(&epoch3).unwrap();
    assert_eq!(trust.note_verified_epoch(sender_peer, binding3.key_epoch).unwrap(), TrustEffect::Unchanged);
    assert_eq!(trust.reason(&sender_peer), Some(QuarantineReason::ScoreThreshold));
    assert!(!admits(&sender_peer, &trusted, &revoked, &trust));

    // Forged revocation does not enter the registry or the trust record.
    let authority = SigningKey::from_bytes(&[81u8; 32]);
    let attacker = SigningKey::from_bytes(&[82u8; 32]);
    let authority_hex = encode_hex(authority.verifying_key().as_bytes());
    let mut registry = RevocationRegistry::open(registry_path.clone(), authority_hex).unwrap();
    assert!(registry.apply(signed_revocation(&attacker, sender_peer, 1), true).is_err());
    assert!(registry.revoked_peer_ids().unwrap().is_empty());
    assert_ne!(trust.reason(&sender_peer), Some(QuarantineReason::SignedRevocation));

    let record = signed_revocation(&authority, sender_peer, 7);
    let bytes = serde_json::to_vec(&RevocationSyncMessage::Record(record)).unwrap();
    let RevocationSyncMessage::Record(decoded) = serde_json::from_slice(&bytes).unwrap() else {
        panic!("revocation record did not round-trip");
    };
    assert_eq!(apply_synced_revocation(&mut registry, decoded.clone(), true).unwrap(), SyncedRevocation::Applied(sender_peer));
    let mut revoked = Some(HashSet::new());
    deny_peer(&mut revoked, sender_peer);
    // The peer is already quarantined, so the effect stays unchanged while the
    // reason becomes the signed revocation. Decay must not clear that reason.
    assert_eq!(trust.note_signed_revocation(sender_peer, decoded.sequence).unwrap(), TrustEffect::Unchanged);
    assert_eq!(trust.reason(&sender_peer), Some(QuarantineReason::SignedRevocation));
    assert!(!admits(&sender_peer, &trusted, &revoked, &trust));
    assert!(!is_peer_allowed(&sender_peer, &trusted, &revoked));
    // Receipt credit cannot outrank a signed revocation, including after decay.
    trust.note_verified_receipt(sender_peer, "post-revoke-receipt").unwrap();
    for _ in 0..30 {
        trust.decay_tick().unwrap();
    }
    assert_eq!(trust.score(&sender_peer), SCORE_MIN);
    assert!(!admits(&sender_peer, &trusted, &Some(HashSet::new()), &trust));

    let advisory = br#"{"schema":"osiris.p2p_network_intelligence.v1","peers":[]}"#;
    assert!(trust.reject_unauthenticated_snapshot(advisory).is_err());
    assert_eq!(trust.score(&sender_peer), SCORE_MIN);

    let _ = fs::remove_file(&store_path);
    let _ = fs::remove_file(&trust_path);
    let _ = fs::remove_file(&registry_path);
}
