//! Kill-switch evaluator binary: the executable half of the Rust
//! trust boundary for the operator paper kill switch.
//!
//! Protocol (deliberately minimal -- no JSON parsing of untrusted
//! input): flags on argv, the raw `OSIRIS_PAPER_KILL_SWITCH` value
//! bytes on stdin, one JSON verdict line on stdout.
//!
//! ```text
//! kill-switch-eval --env-present 0|1 --persisted 0|1 \
//!     --caller true|false|absent < raw-env-value-bytes
//! {"schema":"osiris.kill-switch-eval.v1","approval_engaged":true,
//!  "execution_engaged":false,"effective_execution_kill":false,
//!  "live_trading_authorized":false}
//! ```
//!
//! Malformed argv exits 2 with no verdict; the Python bridge
//! (`osiris_api.rust_kill_switch`) treats that, a digest mismatch, a
//! timeout, or any disagreement with the Python reading as engaged.
//! Paper-only: this binary can halt paper execution, never authorize
//! a live order.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::kill_switch::{
    effective_execution_kill_bytes, evaluate_env_bytes, MAX_ENV_VALUE_BYTES,
};

/// Read at most this many stdin bytes; anything beyond the module cap
/// is garbage that engages both readings, so there is no need to
/// buffer an unbounded value.
const MAX_STDIN_BYTES: u64 = (MAX_ENV_VALUE_BYTES + 1) as u64;

struct Args {
    env_present: bool,
    persisted: bool,
    caller: Option<bool>,
}

fn parse_flag(value: &str) -> Option<bool> {
    match value {
        "1" => Some(true),
        "0" => Some(false),
        _ => None,
    }
}

fn parse_args() -> Option<Args> {
    let mut env_present = None;
    let mut persisted = false;
    let mut caller = None;
    let mut argv = std::env::args().skip(1);
    while let Some(flag) = argv.next() {
        let value = argv.next()?;
        match flag.as_str() {
            "--env-present" => env_present = Some(parse_flag(&value)?),
            "--persisted" => persisted = parse_flag(&value)?,
            "--caller" => {
                caller = match value.as_str() {
                    "true" => Some(true),
                    "false" => Some(false),
                    "absent" => None,
                    _ => return None,
                }
            }
            _ => return None,
        }
    }
    Some(Args {
        env_present: env_present?,
        persisted,
        caller,
    })
}

fn main() -> ExitCode {
    let Some(args) = parse_args() else {
        eprintln!("usage: kill-switch-eval --env-present 0|1 [--persisted 0|1] [--caller true|false|absent]");
        return ExitCode::from(2);
    };
    let mut raw = Vec::new();
    if std::io::stdin()
        .take(MAX_STDIN_BYTES)
        .read_to_end(&mut raw)
        .is_err()
    {
        // An unreadable value is garbage: engaged, never disengaged.
        raw = vec![0xff];
    }
    let reading = evaluate_env_bytes(args.env_present, &raw);
    let effective =
        effective_execution_kill_bytes(args.persisted, args.env_present, &raw, args.caller);
    println!(
        "{{\"schema\":\"osiris.kill-switch-eval.v1\",\
         \"approval_engaged\":{},\"execution_engaged\":{},\
         \"effective_execution_kill\":{},\"live_trading_authorized\":false}}",
        reading.approval_engaged, reading.execution_engaged, effective
    );
    ExitCode::SUCCESS
}
