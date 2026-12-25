//! Transport-level websocket limits for the public-feed observers.
//!
//! Each observer also checks `text.len() > 64 KiB` before JSON
//! parsing, but that check runs *after* tungstenite has allocated
//! the whole message: its defaults admit a 64 MiB message built
//! from 16 MiB frames, so a hostile or broken feed could force a
//! 64 MiB allocation per connection before the length check ever
//! ran. Passing [`bounded_ws_config`] to
//! `connect_async_with_config` makes the same 64 KiB cap apply at
//! the transport layer, before allocation. Real Binance
//! trade/depth frames are well under 1 KiB.
//!
//! PAPER-ONLY: these feeds are read-only public market data; the
//! limits change no authorization (`live_trading_authorized=false`).

use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;

/// Hard cap on one websocket message/frame, matching every
/// observer's post-hoc `MAX_FRAME_BYTES` check.
pub const MAX_WS_FRAME_BYTES: usize = 64 * 1024;

/// Websocket config that fails closed at [`MAX_WS_FRAME_BYTES`]
/// instead of tungstenite's 64 MiB message / 16 MiB frame defaults.
/// The read buffer is capped at the same bound (it is eagerly
/// allocated), and the write buffer — only auto pong/close frames
/// are ever sent — cannot grow without limit on a dead socket.
pub fn bounded_ws_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .read_buffer_size(MAX_WS_FRAME_BYTES)
        .max_write_buffer_size(MAX_WS_FRAME_BYTES)
        .max_message_size(Some(MAX_WS_FRAME_BYTES))
        .max_frame_size(Some(MAX_WS_FRAME_BYTES))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn config_caps_message_frame_and_buffers_at_observer_limit() {
        let config = bounded_ws_config();
        assert_eq!(config.max_message_size, Some(MAX_WS_FRAME_BYTES));
        assert_eq!(config.max_frame_size, Some(MAX_WS_FRAME_BYTES));
        assert_eq!(config.read_buffer_size, MAX_WS_FRAME_BYTES);
        assert_eq!(config.max_write_buffer_size, MAX_WS_FRAME_BYTES);
        assert_eq!(MAX_WS_FRAME_BYTES, 64 * 1024);
        // The defaults this replaces are three orders of magnitude
        // larger; pin that contrast so a tungstenite upgrade that
        // changes defaults is noticed here, not in production.
        let default = WebSocketConfig::default();
        assert_eq!(default.max_message_size, Some(64 << 20));
        assert_eq!(default.max_frame_size, Some(16 << 20));
    }
}
