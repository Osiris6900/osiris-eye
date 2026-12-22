//! Runtime Rust verifier for receipt -> paper-order claims (paper-only).
//!
//! quant-api invokes this binary (digest-pinned, see
//! `osiris_api.receipt_claim_rust`) before `claim_receipt_paper_order`
//! takes the atomic SQLite claim, and requires a verified verdict or the
//! claim is refused fail-closed. Contract: one JSON claim-material object
//! (`osiris.receipt-claim.v1`, max 64 KiB) on stdin; one JSON verdict
//! line on stdout; exit 0 = verified (new or identical replay),
//! 2 = rejected, 3 = input error. No secret is involved and none is
//! printed. A verified verdict attests claim eligibility only; the
//! SQLite claim remains the atomic replay arbiter, and nothing here
//! approves an order or authorizes live trading.

use std::io::Read;
use std::process::ExitCode;

use osiris_p2p_node::receipt_claim::{validate_claim, ReceiptClaim};

const MAX_INPUT_BYTES: u64 = 64 * 1024;

fn emit(verified: bool, decision: &str, reason: &str) {
    // Fixed-shape JSON; decision/reason are internal static strings only.
    println!(
        "{{\"schema\":\"osiris.receipt-claim-verify.v1\",\"verified\":{verified},\
         \"decision\":\"{decision}\",\"reason\":\"{reason}\",\
         \"live_trading_authorized\":false}}"
    );
}

fn main() -> ExitCode {
    if std::env::args().len() != 1 {
        emit(false, "rejected", "invalid_arguments");
        return ExitCode::from(3);
    }
    let mut input = String::new();
    let read = std::io::stdin()
        .take(MAX_INPUT_BYTES + 1)
        .read_to_string(&mut input);
    if read.is_err() || input.len() as u64 > MAX_INPUT_BYTES {
        emit(false, "rejected", "invalid_input");
        return ExitCode::from(3);
    }
    let claim: ReceiptClaim = match serde_json::from_str(&input) {
        Ok(claim) => claim,
        Err(_) => {
            emit(false, "rejected", "invalid_input");
            return ExitCode::from(3);
        }
    };
    match validate_claim(&claim) {
        Ok(decision) => {
            emit(true, decision.as_str(), "ok");
            ExitCode::SUCCESS
        }
        Err(reason) => {
            emit(false, "rejected", reason);
            ExitCode::from(2)
        }
    }
}
