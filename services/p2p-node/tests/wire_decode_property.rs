//! Deterministic property/mutation regressions for the P2P wire decoders
//! (#380 fuzz/property slice). No new dependencies and no libFuzzer: a
//! fixed-seed xorshift drives random and mutated frames through the same
//! screens the gossip handlers and fuzz targets call. Invariants: decoders
//! never panic on untrusted bytes, unknown topics and oversize frames are
//! always rejected, and every proper truncation / digest mutation of a
//! valid frame is rejected. This is repeatable internal testing, not a
//! fuzz campaign and not an independent audit.

use osiris_p2p_node::delivery_receipt::RECEIPT_TOPIC;
use osiris_p2p_node::wire_decode::{
    decode_delivery_receipt, decode_observation, decode_revocation_sync, screen_gossip_payload,
    ENCRYPTED_TOPIC, KEY_BINDING_TOPIC, MAX_OBSERVATION_BYTES, OBSERVATION_TOPIC, REVOCATION_TOPIC,
};

struct XorShift(u64);

impl XorShift {
    fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }
    fn bytes(&mut self, len: usize) -> Vec<u8> {
        (0..len).map(|_| (self.next() >> 32) as u8).collect()
    }
    fn below(&mut self, bound: usize) -> usize {
        (self.next() % bound as u64) as usize
    }
}

const TOPICS: [&str; 5] = [
    KEY_BINDING_TOPIC,
    ENCRYPTED_TOPIC,
    RECEIPT_TOPIC,
    REVOCATION_TOPIC,
    OBSERVATION_TOPIC,
];

// sha256("test-payload"); observed_at is historical, so research-mode
// decode (no freshness window) is the accepting path under test.
fn valid_observation() -> Vec<u8> {
    br#"{"schema":"osiris.observation.v1","instrument":"BTC-USD","observed_at":"2026-11-03T00:00:00Z","provider":"coinbase-public","payload_sha256":"6f06dd0e26608013eff30bb1e951cda7de3fdd9e78e907470e0dd5c0ed25e273","payload":"test-payload"}"#
        .to_vec()
}

#[test]
fn random_bytes_never_panic_and_unknown_topics_always_reject() {
    let mut rng = XorShift(0x3805_eed1_2026_1222);
    for _ in 0..4_000 {
        let len = rng.below(600);
        let frame = rng.bytes(len);
        for topic in TOPICS {
            // A panic here is a decoder bug; Ok/Err are both acceptable
            // for arbitrary bytes, rejection is asserted separately below.
            let _ = screen_gossip_payload(topic, &frame);
        }
        assert!(screen_gossip_payload("osiris/unknown/1", &frame).is_err());
        assert!(screen_gossip_payload("", &frame).is_err());
    }
}

#[test]
fn structured_json_mutations_never_panic() {
    let mut rng = XorShift(0x3805_eed2_2026_1222);
    let templates: Vec<Vec<u8>> = vec![
        valid_observation(),
        br#"{"kind":"sync_request"}"#.to_vec(),
        br#"{"kind":"snapshot","payload":[]}"#.to_vec(),
        br#"{"schema":"osiris.p2p.delivery-receipt.v1"}"#.to_vec(),
        br#"{"schema":"osiris.p2p.key-binding.v1"}"#.to_vec(),
        br#"{"schema":"osiris.p2p.encrypted-envelope.v1"}"#.to_vec(),
    ];
    for _ in 0..4_000 {
        let mut frame = templates[rng.below(templates.len())].clone();
        for _ in 0..=rng.below(8) {
            match rng.below(3) {
                0 if !frame.is_empty() => {
                    let at = rng.below(frame.len());
                    frame[at] = rng.next() as u8;
                }
                1 => {
                    let at = rng.below(frame.len() + 1);
                    frame.insert(at, rng.next() as u8);
                }
                _ if frame.len() > 1 => {
                    frame.remove(rng.below(frame.len()));
                }
                _ => {}
            }
        }
        for topic in TOPICS {
            let _ = screen_gossip_payload(topic, &frame);
        }
    }
}

#[test]
fn every_proper_truncation_of_valid_frames_is_rejected() {
    let observation = valid_observation();
    assert!(decode_observation(&observation, None).is_ok());
    for cut in 0..observation.len() {
        assert!(
            decode_observation(&observation[..cut], None).is_err(),
            "observation truncated to {cut} bytes accepted"
        );
    }
    let sync = br#"{"kind":"sync_request"}"#;
    assert!(decode_revocation_sync(sync).is_ok());
    for cut in 0..sync.len() {
        assert!(
            decode_revocation_sync(&sync[..cut]).is_err(),
            "revocation sync truncated to {cut} bytes accepted"
        );
    }
}

#[test]
fn digest_and_payload_mutations_of_valid_observation_are_rejected() {
    let frame = valid_observation();
    let text = String::from_utf8(frame).unwrap();
    // Flip each hex digit of the declared digest in turn.
    let digest_start = text.find("6f06dd").unwrap();
    for offset in 0..64 {
        let mut mutated = text.clone().into_bytes();
        let at = digest_start + offset;
        mutated[at] = if mutated[at] == b'0' { b'1' } else { b'0' };
        assert!(
            decode_observation(&mutated, None).is_err(),
            "digest mutation at {offset} accepted"
        );
    }
    // Any payload change without a matching digest change is rejected.
    let mutated = text.replace("test-payload", "test-payloae");
    assert!(decode_observation(mutated.as_bytes(), None).is_err());
    // Duplicate keys and deep nesting must not smuggle a second value in.
    let duplicate = text.replace(
        "\"payload\":\"test-payload\"",
        "\"payload\":\"evil\",\"payload\":\"test-payload\"",
    );
    assert!(decode_observation(duplicate.as_bytes(), None).is_err());
    let nested = format!("{}{}", "[".repeat(512), "]".repeat(512));
    assert!(decode_observation(nested.as_bytes(), None).is_err());
}

#[test]
fn oversize_frames_are_rejected_for_every_topic() {
    let mut rng = XorShift(0x3805_eed3_2026_1222);
    for topic in TOPICS {
        for extra in [1usize, 4096, 1 << 20] {
            let frame = rng.bytes(MAX_OBSERVATION_BYTES + extra);
            assert!(
                screen_gossip_payload(topic, &frame).is_err(),
                "{topic} accepted {}-byte frame",
                frame.len()
            );
        }
    }
    assert!(decode_delivery_receipt(&vec![b'x'; MAX_OBSERVATION_BYTES + 1]).is_err());
}
