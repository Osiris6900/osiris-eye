//! Runtime Rust verifier for `osiris.paper-signal.v2` (paper-only).
//!
//! The paper-signal HMAC/freshness checks existed only as a library
//! (`osiris_p2p_node::paper_signal`) exercised by tests; no running
//! process ever invoked the Rust side, so the "Python proposes, Rust
//! verifies" boundary was not wired at runtime. This binary is that
//! wiring point: quant-api invokes it (digest-pinned, see
//! `osiris_api.rust_trust_boundary`) and requires its verdict to agree
//! with the Python verifier before a signal can be approved.
//!
//! Contract: one JSON paper-signal object on stdin (max 64 KiB), the
//! HMAC secret in `OSIRIS_OBSERVATION_HMAC_KEY` (never argv, never
//! echoed), and the server clock as `--now <epoch-seconds>` so the
//! freshness verdict uses the same instant as the Python check.
//! Output is one JSON line; the signature and secret are never printed.
//! Exit 0 = verified and fresh, 2 = rejected, 3 = config/input error.
//! A valid verdict attests a paper observation only; it never
//! authorizes live trading.

use std::io::Read;
use std::process::ExitCode;
use std::time::{SystemTime, UNIX_EPOCH};

use osiris_p2p_node::paper_signal::{PaperSignal, MIN_SECRET_CHARS};

const MAX_INPUT_BYTES: u64 = 64 * 1024;

fn emit(verified: bool, fresh: bool, reason: &str) {
    // Fixed-shape JSON; reason is an internal static string only.
    println!(
        "{{\"schema\":\"osiris.paper-signal-verify.v1\",\"verified\":{verified},\
         \"fresh\":{fresh},\"reason\":\"{reason}\",\
         \"live_trading_authorized\":false}}"
    );
}

fn parse_now(args: &[String]) -> Result<Option<u64>, ()> {
    match args {
        [] => Ok(None),
        [flag, value] if flag == "--now" => value.parse::<u64>().map(Some).map_err(|_| ()),
        _ => Err(()),
    }
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let now = match parse_now(&args) {
        Ok(Some(now)) => now,
        Ok(None) => match SystemTime::now().duration_since(UNIX_EPOCH) {
            Ok(elapsed) => elapsed.as_secs(),
            Err(_) => {
                emit(false, false, "clock_before_epoch");
                return ExitCode::from(3);
            }
        },
        Err(()) => {
            emit(false, false, "invalid_arguments");
            return ExitCode::from(3);
        }
    };
    let secret = std::env::var("OSIRIS_OBSERVATION_HMAC_KEY").unwrap_or_default();
    if secret.chars().count() < MIN_SECRET_CHARS {
        emit(false, false, "trust_not_configured");
        return ExitCode::from(3);
    }
    let mut input = String::new();
    let read = std::io::stdin()
        .take(MAX_INPUT_BYTES + 1)
        .read_to_string(&mut input);
    if read.is_err() || input.len() as u64 > MAX_INPUT_BYTES {
        emit(false, false, "invalid_input");
        return ExitCode::from(3);
    }
    let signal: PaperSignal = match serde_json::from_str(&input) {
        Ok(signal) => signal,
        Err(_) => {
            emit(false, false, "invalid_input");
            return ExitCode::from(3);
        }
    };
    let verified = signal.verify(&secret);
    let fresh = signal.is_fresh(now);
    if verified && fresh {
        emit(true, true, "ok");
        ExitCode::SUCCESS
    } else if !verified {
        emit(false, fresh, "invalid_observation_signature");
        ExitCode::from(2)
    } else {
        emit(true, false, "stale_or_future_observation");
        ExitCode::from(2)
    }
}
