#![no_main]

use libfuzzer_sys::fuzz_target;

// Topic-dispatch entry point the node actually calls for gossip frames.
// First byte selects the topic (including unknown topics); the rest is the
// untrusted frame. Success is only a structural screen, never admission.
fuzz_target!(|data: &[u8]| {
    let Some((selector, frame)) = data.split_first() else {
        return;
    };
    let topic = match selector % 6 {
        0 => osiris_p2p_node::wire_decode::KEY_BINDING_TOPIC,
        1 => osiris_p2p_node::wire_decode::ENCRYPTED_TOPIC,
        2 => osiris_p2p_node::delivery_receipt::RECEIPT_TOPIC,
        3 => osiris_p2p_node::wire_decode::REVOCATION_TOPIC,
        4 => osiris_p2p_node::wire_decode::OBSERVATION_TOPIC,
        _ => "osiris/unknown/1",
    };
    let _ = osiris_p2p_node::wire_decode::screen_gossip_payload(topic, frame);
});
