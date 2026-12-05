#![no_main]

use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    // Application key-binding handshake. This does not fuzz libp2p Noise.
    let _ = osiris_p2p_node::wire_decode::screen_key_binding_handshake(data);
});
