//! Exact-decimal risk veto binary: the executable half of the Rust
//! risk authority for mark freshness, reference-price deviation and
//! fill-time cash/position sufficiency.
//!
//! Protocol (deliberately minimal -- no JSON parsing of untrusted
//! input): `key=value` decimal-string lines on stdin, one JSON
//! verdict line on stdout.
//!
//! ```text
//! side=BUY
//! quantity=1
//! ...
//! {"schema":"osiris.risk-veto-eval.v1","approved":true,
//!  "reason":"approved_for_simulation_only",
//!  "live_trading_authorized":false}
//! ```
//!
//! Unknown/duplicate/missing keys exit 2 with no verdict; the Python
//! bridge (`osiris_api.rust_exact_risk`) treats that, a digest
//! mismatch, a timeout, or any disagreement with the Python mirror
//! as a veto. Paper-only: this binary can refuse a paper order,
//! never authorize a live one.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

use std::collections::HashMap;
use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::exact_risk::{exact_risk_decision, ExactRiskInput, EXACT_APPROVED};

const MAX_STDIN_BYTES: u64 = 64 * 1024;
const KEYS: &[&str] = &[
    "side", "quantity", "price", "fee", "cash", "held_quantity",
    "position_notional", "gross_exposure", "max_order_notional",
    "max_position_notional", "max_gross_exposure", "mark_price",
    "mark_age_seconds", "max_mark_age_seconds",
    "max_future_skew_seconds", "max_deviation_bps",
];

fn main() -> ExitCode {
    let mut raw = Vec::new();
    if std::io::stdin().take(MAX_STDIN_BYTES + 1).read_to_end(&mut raw).is_err()
        || raw.len() as u64 > MAX_STDIN_BYTES
    {
        return ExitCode::from(2);
    }
    let Ok(text) = std::str::from_utf8(&raw) else {
        return ExitCode::from(2);
    };
    let mut fields: HashMap<&str, &str> = HashMap::new();
    for line in text.lines() {
        if line.is_empty() {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            return ExitCode::from(2);
        };
        if !KEYS.contains(&key) || fields.insert(key, value).is_some() {
            return ExitCode::from(2);
        }
    }
    let get = |key: &str| fields.get(key).copied();
    let (Some(side), Some(quantity), Some(price), Some(fee), Some(cash), Some(held),
         Some(position), Some(gross), Some(max_order), Some(max_position),
         Some(max_gross), Some(max_age), Some(max_skew), Some(bps_text)) = (
        get("side"), get("quantity"), get("price"), get("fee"), get("cash"),
        get("held_quantity"), get("position_notional"), get("gross_exposure"),
        get("max_order_notional"), get("max_position_notional"),
        get("max_gross_exposure"), get("max_mark_age_seconds"),
        get("max_future_skew_seconds"), get("max_deviation_bps"),
    ) else {
        return ExitCode::from(2);
    };
    let Ok(max_deviation_bps) = bps_text.parse::<i64>() else {
        return ExitCode::from(2);
    };
    let optional = |key: &str| match get(key) {
        None | Some("absent") => None,
        Some(value) => Some(value),
    };
    let reason = exact_risk_decision(&ExactRiskInput {
        side,
        quantity,
        price,
        fee,
        cash,
        held_quantity: held,
        position_notional: position,
        gross_exposure: gross,
        max_order_notional: max_order,
        max_position_notional: max_position,
        max_gross_exposure: max_gross,
        mark_price: optional("mark_price"),
        mark_age_seconds: optional("mark_age_seconds"),
        max_mark_age_seconds: max_age,
        max_future_skew_seconds: max_skew,
        max_deviation_bps,
    });
    println!(
        "{{\"schema\":\"osiris.risk-veto-eval.v1\",\"approved\":{},\
         \"reason\":\"{}\",\"live_trading_authorized\":false}}",
        reason == EXACT_APPROVED,
        reason
    );
    ExitCode::SUCCESS
}
