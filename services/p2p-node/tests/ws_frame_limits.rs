//! Transport-level websocket frame limits.
//!
//! Every observer caps a text frame at 64 KiB *after* tungstenite has
//! already allocated the whole message (its defaults admit a 64 MiB
//! message / 16 MiB frame), so the post-hoc length check does not
//! bound allocation from a hostile or broken feed. Each connect site
//! must therefore pass the shared bounded `WebSocketConfig` via
//! `connect_async_with_config`; a bare `connect_async(` anywhere in
//! `src/` reopens the gap and fails this guard.

use std::path::PathBuf;

fn rust_sources(dir: &PathBuf, out: &mut Vec<PathBuf>) {
    for entry in std::fs::read_dir(dir).expect("read src dir") {
        let path = entry.expect("dir entry").path();
        if path.is_dir() {
            rust_sources(&path, out);
        } else if path.extension().is_some_and(|ext| ext == "rs") {
            out.push(path);
        }
    }
}

#[test]
fn no_websocket_connect_uses_tungstenite_default_limits() {
    let src = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("src");
    let mut files = Vec::new();
    rust_sources(&src, &mut files);
    assert!(!files.is_empty());

    let mut offenders = Vec::new();
    let mut bounded_sites = 0usize;
    for path in &files {
        let text = std::fs::read_to_string(path).expect("read source");
        for (index, line) in text.lines().enumerate() {
            // `connect_async_with_config(` is the bounded entry point;
            // any other `connect_async(` is the 64 MiB-default one.
            let mut rest = line;
            while let Some(pos) = rest.find("connect_async") {
                let after = &rest[pos + "connect_async".len()..];
                if after.starts_with("_with_config(") {
                    bounded_sites += 1;
                } else if after.starts_with('(') {
                    offenders.push(format!("{}:{}", path.display(), index + 1));
                }
                rest = after;
            }
        }
    }
    assert!(
        offenders.is_empty(),
        "bare connect_async (tungstenite 64 MiB default) at: {offenders:?}"
    );
    // The eight known feed observers/pipeline must stay wired to the
    // bounded config; dropping one silently is also a failure.
    assert!(
        bounded_sites >= 8,
        "expected at least 8 bounded websocket connect sites, found {bounded_sites}"
    );
}


#[test]
fn bounded_config_caps_message_and_frame_at_the_observer_limit() {
    let config = osiris_p2p_node::ws_config::bounded_ws_config();
    assert_eq!(
        config.max_message_size,
        Some(osiris_p2p_node::ws_config::MAX_WS_FRAME_BYTES)
    );
    assert_eq!(
        config.max_frame_size,
        Some(osiris_p2p_node::ws_config::MAX_WS_FRAME_BYTES)
    );
    assert_eq!(osiris_p2p_node::ws_config::MAX_WS_FRAME_BYTES, 64 * 1024);
}
