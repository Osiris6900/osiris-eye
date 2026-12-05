#![no_main]

use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let _ = osiris_p2p_node::wire_decode::screen_encrypted_envelope(data);
});
