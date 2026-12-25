//! Receipt verifier, wire decoders, and local ledger bridge shared by the node and tests.
//!
//! The swarm stays in the node binary. This library exposes the real receipt
//! checks, application message decoders, and the authenticated spool so a test
//! or fuzzer can drive them without mocking verification.
//!
//! Production code must fail closed with errors, never panic on
//! untrusted input: unwrap/expect are denied outside tests.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

/// Unicode format/bidi controls (category Cf and friends) that
/// `char::is_control` (Cc only) misses. In peer-controlled text these
/// reorder or hide log output, so token validators reject/strip them.
pub(crate) fn is_format_char(ch: char) -> bool {
    matches!(ch,
        '\u{00ad}' | '\u{061c}' | '\u{180e}'
        | '\u{200b}'..='\u{200f}'
        | '\u{202a}'..='\u{202e}'
        | '\u{2060}'..='\u{2064}'
        | '\u{2066}'..='\u{2069}'
        | '\u{feff}'
        | '\u{fff9}'..='\u{fffb}')
}

pub mod env_config;
pub mod header_hygiene;
pub mod keyless_archive;
pub mod seraphim_monitor;
pub mod shadow_advisory;
pub mod spec_events;
pub mod spec_pipeline;
pub mod world_weaver;
pub mod convergence;
pub mod partition;
pub mod delivery_receipt;
pub mod identity_file;
pub mod e2ee;
pub mod metrics_publish;
pub mod nat_traversal;
pub mod observation;
pub mod outbound_queue;
pub mod observation_policy;
pub mod paper_signal;
pub mod peer_metrics;
pub mod receipt_claim;
pub mod receipt_sync;
pub mod revocation;
pub mod wire_decode;
pub mod ws_config;

#[cfg(target_os = "linux")]
pub mod verified_receipt_bridge;

#[cfg(not(target_os = "linux"))]
pub mod verified_receipt_bridge {
    //! The peer-credential bridge is Linux-only. Configuring it elsewhere fails closed.
    //! This stub must keep method parity with the Linux implementation so
    //! every binary (including `verified-receipt-bridge`) still compiles on
    //! Windows/macOS; each method refuses at runtime instead of silently
    //! downgrading to unauthenticated delivery.
    use crate::delivery_receipt::VerifiedReceiptEvent;
    use std::path::Path;
    use std::time::Duration;

    pub struct VerifiedReceiptBridge;

    impl VerifiedReceiptBridge {
        pub fn open(
            _socket_path: &Path,
            _spool_path: &Path,
            _listener_pid: i32,
        ) -> Result<Self, String> {
            Err("linux_peer_credentials_required".into())
        }

        pub fn open_configured(
            _receipts_enabled: bool,
            socket: Option<&str>,
            spool: Option<&str>,
            listener_pid: Option<&str>,
        ) -> Result<Option<Self>, String> {
            if socket.is_none() && spool.is_none() && listener_pid.is_none() {
                Ok(None)
            } else {
                Err("linux_peer_credentials_required".into())
            }
        }

        pub fn enqueue(&mut self, _event: &VerifiedReceiptEvent) -> Result<(), String> {
            Err("linux_peer_credentials_required".into())
        }

        pub fn transmit(
            &mut self,
            _event: &VerifiedReceiptEvent,
            _timeout: Duration,
        ) -> Result<String, String> {
            Err("linux_peer_credentials_required".into())
        }

        pub fn pending_events(&self, _limit: usize) -> Result<Vec<VerifiedReceiptEvent>, String> {
            Err("linux_peer_credentials_required".into())
        }

        pub fn unacked_count(&self) -> Result<i64, String> {
            Err("linux_peer_credentials_required".into())
        }
    }

    #[cfg(test)]
    mod tests {
        use super::VerifiedReceiptBridge;
        use std::path::Path;

        #[test]
        fn stub_refuses_to_open_without_linux_peer_credentials() {
            let error = VerifiedReceiptBridge::open(
                Path::new("/tmp/receipt.sock"),
                Path::new("/tmp/spool.sqlite3"),
                42,
            )
            .err()
            .expect("non-Linux bridge must fail closed");
            assert_eq!(error, "linux_peer_credentials_required");
        }
    }
}
