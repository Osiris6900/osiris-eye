//! Feed-admission verifier binary: the executable half of the Rust
//! trust boundary for untrusted market-feed / peer prints.
//!
//! Protocol (deliberately minimal -- no JSON parsing of untrusted
//! input): one tab-separated line on stdin, one JSON verdict line on
//! stdout, exit 0 when admitted and 2 when rejected/malformed.
//!
//! ```text
//! osiris.feed-admission.v1 \t now_us \t max_age_us \t provider \t
//!   instrument \t price \t size|- \t event_us \t available_us \t
//!   sequence \t keyless|licensed \t licensed_claim 0|1 \t
//!   redistribution_claim 0|1 \t entitlement_ref|-
//! {"schema":"osiris.feed-admission.v1","admitted":true,"reasons":[],
//!  "licensed":false,"license_verified":false,
//!  "redistribution_authorized":false,"relay_to_peers_authorized":false,
//!  "live_trading_authorized":false}
//! ```
//!
//! The Python bridge (`osiris_api.feed_admission_rust`) digest-pins
//! this binary and treats a timeout, malformed verdict, or any
//! disagreement with the Python reading as a rejection. Paper-only:
//! admission is for local paper/research use, never a live order.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::feed_admission::{admit_feed_print, FeedPrint, Provenance};

/// One protocol line is bounded; anything larger is garbage.
const MAX_STDIN_BYTES: u64 = 4096;

fn parse_flag(value: &str) -> Option<bool> {
    match value {
        "1" => Some(true),
        "0" => Some(false),
        _ => None,
    }
}

fn verdict_json(admitted: bool, reasons: &[&str], licensed: bool) -> String {
    let reasons = reasons
        .iter()
        .map(|reason| format!("\"{reason}\""))
        .collect::<Vec<_>>()
        .join(",");
    format!(
        "{{\"schema\":\"osiris.feed-admission.v1\",\"admitted\":{admitted},\
         \"reasons\":[{reasons}],\"licensed\":{licensed},\
         \"license_verified\":false,\"redistribution_authorized\":false,\
         \"relay_to_peers_authorized\":false,\"live_trading_authorized\":false}}"
    )
}

fn run(raw: &[u8]) -> (String, bool) {
    let malformed = || (verdict_json(false, &["feed_protocol_malformed"], false), false);
    let Ok(text) = std::str::from_utf8(raw) else {
        return malformed();
    };
    let line = text.strip_suffix('\n').unwrap_or(text);
    if line.contains(['\n', '\r']) || line.bytes().any(|b| b < 0x20 && b != b'\t') {
        return malformed();
    }
    let fields: Vec<&str> = line.split('\t').collect();
    if fields.len() != 14 || fields[0] != "osiris.feed-admission.v1" {
        return malformed();
    }
    let (Ok(now_us), Ok(max_age_us), Ok(price), Ok(event_us), Ok(available_us), Ok(sequence)) = (
        fields[1].parse::<u64>(),
        fields[2].parse::<u64>(),
        fields[5].parse::<f64>(),
        fields[7].parse::<u64>(),
        fields[8].parse::<u64>(),
        fields[9].parse::<u64>(),
    ) else {
        return malformed();
    };
    let size = if fields[6] == "-" {
        None
    } else {
        match fields[6].parse::<f64>() {
            Ok(size) => Some(size),
            Err(_) => return malformed(),
        }
    };
    let provenance = match fields[10] {
        "keyless" => Provenance::Keyless,
        "licensed" => Provenance::LicensedClaim,
        _ => return malformed(),
    };
    let (Some(licensed_claim), Some(redistribution_claim)) =
        (parse_flag(fields[11]), parse_flag(fields[12]))
    else {
        return malformed();
    };
    let entitlement_ref = if fields[13] == "-" {
        None
    } else {
        Some(fields[13])
    };
    let print = FeedPrint {
        provider: fields[3],
        instrument: fields[4],
        price,
        size,
        event_us,
        available_us,
        sequence,
        provenance,
        licensed_claim,
        redistribution_claim,
        entitlement_ref,
    };
    let verdict = admit_feed_print(&print, now_us, max_age_us);
    (
        verdict_json(verdict.admitted, &verdict.reasons, verdict.licensed),
        verdict.admitted,
    )
}

fn main() -> ExitCode {
    let mut raw = Vec::new();
    if std::io::stdin()
        .take(MAX_STDIN_BYTES + 1)
        .read_to_end(&mut raw)
        .is_err()
        || raw.len() as u64 > MAX_STDIN_BYTES
    {
        println!("{}", verdict_json(false, &["feed_protocol_malformed"], false));
        return ExitCode::from(2);
    }
    let (json, admitted) = run(&raw);
    println!("{json}");
    if admitted {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}
