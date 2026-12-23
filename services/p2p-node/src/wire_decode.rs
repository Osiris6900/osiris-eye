//! Fail-closed byte entry points for P2P application messages.
//!
//! Gossip handlers, malformed-message tests, and fuzz targets share these
//! functions. They do not dial peers, write the replay journal, or authorize
//! execution. Signature screens reject malformed frames; they are not peer
//! admission. Noise handshake bytes stay inside libp2p and are not reimplemented
//! here. The application handshake covered by this module is the signed
//! X25519 key-binding record.

use crate::delivery_receipt::decode_receipt_bytes;
use crate::e2ee::{screen_encrypted_envelope_bytes, screen_key_binding_bytes};
use crate::observation::parse_observation;
use crate::revocation::screen_sync_message_bytes;

pub use crate::delivery_receipt::{
    decode_receipt_bytes as decode_delivery_receipt, MAX_RECEIPT_BYTES,
};
pub use crate::e2ee::{
    decode_encrypted_envelope_bytes as decode_encrypted_envelope,
    decode_key_binding_bytes as decode_key_binding,
    screen_encrypted_envelope_bytes as screen_encrypted_envelope,
    screen_key_binding_bytes as screen_key_binding_handshake, MAX_ENVELOPE_BYTES,
    MAX_KEY_BINDING_BYTES,
};
pub use crate::observation::{parse_observation as decode_observation, MAX_OBSERVATION_BYTES};
pub use crate::revocation::{
    decode_sync_message_bytes as decode_revocation_sync,
    screen_sync_message_bytes as screen_revocation_sync, MAX_SYNC_MESSAGE_BYTES,
};

pub const OBSERVATION_TOPIC: &str = "osiris/observations/1";
pub const REVOCATION_TOPIC: &str = "osiris/revocations/1";
pub const KEY_BINDING_TOPIC: &str = "osiris/e2ee/key-bindings/1";
pub const ENCRYPTED_TOPIC: &str = "osiris/e2ee/messages/1";

/// Run every structural screen. `Err` is a rejection. A panic is a decoder bug.
/// Success does not admit the peer or decrypt the payload.
pub fn screen_gossip_payload(topic: &str, bytes: &[u8]) -> Result<(), &'static str> {
    match topic {
        KEY_BINDING_TOPIC => screen_key_binding_bytes(bytes).map(|_| ()),
        ENCRYPTED_TOPIC => screen_encrypted_envelope_bytes(bytes),
        crate::delivery_receipt::RECEIPT_TOPIC => decode_receipt_bytes(bytes).map(|_| ()),
        REVOCATION_TOPIC => screen_sync_message_bytes(bytes),
        OBSERVATION_TOPIC => screen_observation_bytes(bytes),
        _ => Err("unsupported_topic"),
    }
}

/// Exercise research-mode parsing and one fixed freshness window.
/// Both calls run so a fuzzer still reaches the freshness branch when the
/// frame is not valid JSON. Neither call writes the replay journal.
pub fn screen_observation_bytes(bytes: &[u8]) -> Result<(), &'static str> {
    let research = parse_observation(bytes, None);
    let fresh = parse_observation(bytes, Some(300));
    research.and(fresh).map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::e2ee::{create_key_binding, encrypt_for_recipient, TransportKeyPair};
    use crate::observation::ObservationEnvelope;
    use base64::engine::general_purpose::STANDARD_NO_PAD;
    use base64::Engine as _;
    use libp2p::{identity, PeerId};
    use sha2::{Digest, Sha256};

    fn reject(result: Result<impl std::fmt::Debug, &'static str>, label: &str) {
        assert!(
            result.is_err(),
            "{label} accepted malformed bytes: {result:?}"
        );
    }

    fn garbage() -> Vec<Vec<u8>> {
        vec![
            Vec::new(),
            b"\xff\xfe".to_vec(),
            b"{".to_vec(),
            b"null".to_vec(),
            b"[]".to_vec(),
            b"0".to_vec(),
            b"\"\"".to_vec(),
            b"{\"schema\":".to_vec(),
            "{".repeat(64).into_bytes(),
        ]
    }

    fn observation() -> ObservationEnvelope {
        ObservationEnvelope {
            schema: "osiris.observation.v1".into(),
            instrument: "BTC-USD".into(),
            observed_at: "2026-11-03T00:00:00Z".into(),
            provider: "coinbase-public".into(),
            payload_sha256: format!("{:x}", Sha256::digest(b"test-payload")),
            payload: "test-payload".into(),
        }
    }

    #[test]
    fn malformed_frames_are_rejected_for_every_topic() {
        let topics = [
            KEY_BINDING_TOPIC,
            ENCRYPTED_TOPIC,
            crate::delivery_receipt::RECEIPT_TOPIC,
            REVOCATION_TOPIC,
            OBSERVATION_TOPIC,
        ];
        for topic in topics {
            for frame in garbage() {
                reject(screen_gossip_payload(topic, &frame), topic);
            }
            reject(
                screen_gossip_payload(topic, &vec![b'A'; 3 * 1024 * 1024]),
                topic,
            );
        }
        reject(
            screen_gossip_payload("osiris/unknown/1", b"{}"),
            "unknown topic",
        );
    }

    #[test]
    fn signed_key_binding_round_trips_and_mutation_fails_closed() {
        let identity_key = identity::Keypair::generate_ed25519();
        let transport = TransportKeyPair::generate();
        let record = create_key_binding(&identity_key, &transport.public_key, 1, 100, 200).unwrap();
        let bytes = serde_json::to_vec(&record).unwrap();
        assert!(bytes.len() < MAX_KEY_BINDING_BYTES);
        let screened = screen_key_binding_handshake(&bytes).unwrap();
        assert_eq!(screened.peer_id, record.peer_id);
        let mut unknown = serde_json::to_value(&record).unwrap();
        unknown["extra"] = serde_json::json!(1);
        reject(
            screen_key_binding_handshake(&serde_json::to_vec(&unknown).unwrap()),
            "unknown key-binding field",
        );
        let mut bad_sig = record.clone();
        bad_sig.signature = STANDARD_NO_PAD.encode([9u8; 64]);
        reject(
            screen_key_binding_handshake(&serde_json::to_vec(&bad_sig).unwrap()),
            "replaced key-binding signature",
        );
    }

    #[test]
    fn encrypted_envelope_screen_accepts_a_real_frame_and_rejects_truncation() {
        let sender = identity::Keypair::generate_ed25519();
        let recipient = identity::Keypair::generate_ed25519();
        let recipient_transport = TransportKeyPair::generate();
        let recipient_peer = PeerId::from(recipient.public());
        let envelope = encrypt_for_recipient(
            &sender,
            1,
            &recipient_peer.to_string(),
            &recipient_transport.public_key,
            1,
            b"observation",
            150,
            180,
        )
        .unwrap();
        let bytes = serde_json::to_vec(&envelope).unwrap();
        assert!(bytes.len() < MAX_ENVELOPE_BYTES);
        screen_encrypted_envelope(&bytes).unwrap();
        let mut truncated = bytes.clone();
        truncated.truncate(24);
        reject(screen_encrypted_envelope(&truncated), "truncated envelope");
        let mut value = serde_json::to_value(&envelope).unwrap();
        value["nonce"] = serde_json::json!("AAAA");
        reject(
            screen_encrypted_envelope(&serde_json::to_vec(&value).unwrap()),
            "short nonce",
        );
    }

    #[test]
    fn observation_bytes_reject_shape_errors_and_unknown_fields() {
        let bytes = serde_json::to_vec(&observation()).unwrap();
        decode_observation(&bytes, None).unwrap();
        assert!(
            screen_observation_bytes(&bytes).is_err(),
            "historical fixture is outside a 300s window"
        );
        reject(decode_observation(b"", None), "empty observation");
        reject(decode_observation(b"\xff", None), "non-utf8 observation");
        reject(
            decode_observation(&vec![b'{'; MAX_OBSERVATION_BYTES + 1], None),
            "oversize observation",
        );
        let mut missing = serde_json::to_value(&observation()).unwrap();
        missing.as_object_mut().unwrap().remove("payload_sha256");
        reject(
            decode_observation(&serde_json::to_vec(&missing).unwrap(), None),
            "missing digest",
        );
        // Unknown fields are rejected, matching every other wire
        // envelope: an unsigned extra field (e.g. a live-trading claim)
        // must never ride along ignored by Rust but seen downstream.
        // Every in-repo producer emits exactly the six schema fields.
        let mut extra = serde_json::to_value(&observation()).unwrap();
        extra["live_trading_authorized"] = serde_json::json!(true);
        reject(
            decode_observation(&serde_json::to_vec(&extra).unwrap(), None),
            "unknown observation field",
        );
    }

    #[test]
    fn revocation_and_receipt_frames_reject_wrong_shape_before_admission() {
        reject(
            decode_revocation_sync(b"{\"kind\":\"not_a_message\"}"),
            "unknown revocation kind",
        );
        reject(
            decode_revocation_sync(b"{\"kind\":\"snapshot\",\"payload\":[{}]}"),
            "empty revocation record",
        );
        let record = r#"{"schema":"","authority_key":"","peer_id":"","sequence":0,"issued_at":0,"reason_code":"","signature":""}"#;
        let mut page = br#"{"kind":"snapshot","payload":["#.to_vec();
        for index in 0..16_385 {
            if index > 0 {
                page.push(b',');
            }
            page.extend_from_slice(record.as_bytes());
        }
        page.extend_from_slice(b"]}");
        assert!(
            page.len() <= MAX_SYNC_MESSAGE_BYTES,
            "fixture must reach the record cap, not the byte cap"
        );
        assert_eq!(
            decode_revocation_sync(&page).err(),
            Some("revocation_sync_too_many_records")
        );
        assert!(decode_revocation_sync(br#"{"kind":"sync_request"}"#).is_ok());
        reject(
            decode_delivery_receipt(br#"{"schema":"osiris.p2p.delivery-receipt.v1"}"#),
            "partial receipt",
        );
        reject(
            decode_delivery_receipt(&vec![b'x'; MAX_RECEIPT_BYTES + 1]),
            "oversize receipt",
        );
    }
}
