//! Executable wiring for the three risk-kernel modules that were
//! library-only (compiled and unit-tested, but no running process
//! could reach them): `identity_session`, `network_recovery`, and
//! `platform`. Every other risk-kernel module already has a verifier
//! binary a Python bridge can digest-pin; these three did not.
//!
//! Protocol (deliberately minimal -- no JSON parsing of untrusted
//! input, mirroring `feed-admission-verify`): tab-separated lines on
//! stdin, one JSON verdict line on stdout. Exit 0 only when the
//! verdict is affirmative (shape valid / no outage / gate passes /
//! computation produced a usable value); exit 2 on rejection,
//! alarm, or malformed input, always with a verdict line.
//!
//! ```text
//! osiris.risk-primitives.v1 \t session-shape \t now_secs \t max_dur_secs \t
//!   session_id \t peer_id \t roles_csv \t required_roles_csv|- \t
//!   granted_at \t expires_at|- \t signature
//! osiris.risk-primitives.v1 \t network-outage \t now_secs \t outage_ms \t peer_id
//!   peer_id \t last_seen_secs \t latency_ms \t healthy|degraded|unreachable|quarantined
//!   ... (zero or more record lines; malformed records are dropped,
//!        never stored as evidence of health)
//! osiris.risk-primitives.v1 \t var-es \t confidence \t returns_csv
//! osiris.risk-primitives.v1 \t psi \t bins \t base_csv \t current_csv
//! osiris.risk-primitives.v1 \t tca \t qty \t adv \t sigma \t k
//! osiris.risk-primitives.v1 \t amihud \t returns_csv \t volumes_csv
//! osiris.risk-primitives.v1 \t signals \t direction:confidence_csv
//! osiris.risk-primitives.v1 \t transition \t state \t target \t backtest 0|1 \t risk 0|1
//! osiris.risk-primitives.v1 \t clock \t offset_ms \t max_ms
//! osiris.risk-primitives.v1 \t deploy \t current \t target \t pinned 0|1 \t rollback 0|1
//! osiris.risk-primitives.v1 \t compliance \t cancel_threshold \t burst_secs \t ts:type_csv
//! osiris.risk-primitives.v1 \t lineage \t name \t transform
//! ```
//!
//! Honest limits, carried in every verdict: `session-shape` checks
//! presence/shape/freshness only -- the signature is NOT verified
//! here (`signature_verified:false`, `authenticated:false`); callers
//! must verify it with the peer's key (e.g. via `key-custody`)
//! before trusting `peer_id`/`roles`. `lineage` is an FNV-1a
//! checksum, not tamper evidence. Paper-only:
//! `live_trading_authorized:false` in every verdict; nothing here
//! submits, routes, or authorizes an order. Stateful or
//! secret-bearing platform helpers (`ReplayGuard`, `secrets_audit`)
//! are deliberately not exposed over stdin.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::identity_session::{IdentitySession, IdentitySessionValidator};
use osiris_risk_kernel::network_recovery::{
    NetworkHealthRecord, NetworkRecoveryManager, PeerStatus,
};
use osiris_risk_kernel::platform;

/// Bounded stdin; anything larger is garbage, never buffered whole.
const MAX_STDIN_BYTES: u64 = 65_536;
/// Bounded list inputs (returns, records, events, ...).
const MAX_ITEMS: usize = 1_024;
const SCHEMA: &str = "osiris.risk-primitives.v1";

fn verdict(mode: &str, ok: bool, detail_json: &str) -> (String, bool) {
    (
        format!(
            "{{\"schema\":\"{SCHEMA}\",\"mode\":\"{mode}\",\"ok\":{ok},{detail_json},\
             \"paper_only\":true,\"live_trading_authorized\":false}}"
        ),
        ok,
    )
}

fn malformed(mode: &str) -> (String, bool) {
    verdict(mode, false, "\"reason\":\"risk_primitives_protocol_malformed\"")
}

/// JSON number or `null`: non-finite values must never reach a
/// caller's threshold comparison as a bare `NaN`/`inf` token.
fn num(value: f64) -> String {
    if value.is_finite() {
        format!("{value}")
    } else {
        "null".to_string()
    }
}

fn parse_flag(value: &str) -> Option<bool> {
    match value {
        "1" => Some(true),
        "0" => Some(false),
        _ => None,
    }
}

fn parse_csv_f64(value: &str) -> Option<Vec<f64>> {
    if value.is_empty() {
        return None;
    }
    let items: Vec<&str> = value.split(',').collect();
    if items.len() > MAX_ITEMS {
        return None;
    }
    items.iter().map(|item| item.parse::<f64>().ok()).collect()
}

fn session_shape(fields: &[&str]) -> (String, bool) {
    let mode = "session-shape";
    if fields.len() != 11 {
        return malformed(mode);
    }
    let (Ok(now), Ok(max_dur), Ok(granted_at)) = (
        fields[2].parse::<u64>(),
        fields[3].parse::<u64>(),
        fields[8].parse::<u64>(),
    ) else {
        return malformed(mode);
    };
    let expires_at = if fields[9] == "-" {
        None
    } else {
        match fields[9].parse::<u64>() {
            Ok(value) => Some(value),
            Err(_) => return malformed(mode),
        }
    };
    let roles: Vec<String> = fields[6].split(',').map(str::to_string).collect();
    if roles.len() > MAX_ITEMS {
        return malformed(mode);
    }
    let session = IdentitySession {
        session_id: fields[4].to_string(),
        peer_id: fields[5].to_string(),
        roles,
        granted_at,
        expires_at,
        signature: fields[10].to_string(),
    };
    let validator = IdentitySessionValidator::new(max_dur);
    let result = if fields[7] == "-" {
        validator.validate_at(&session, Some(now))
    } else {
        let required: Vec<String> = fields[7].split(',').map(str::to_string).collect();
        if required.len() > MAX_ITEMS {
            return malformed(mode);
        }
        validator.reject_ungranted_at(&session, &required, Some(now))
    };
    // Reason strings are fixed module constants (plus a role name the
    // caller itself supplied); never echo session/signature material.
    let reason = match &result.reason {
        Some(reason) if reason.chars().all(|c| c.is_ascii_alphanumeric() || " _-".contains(c)) => {
            format!("\"{reason}\"")
        }
        Some(_) => "\"session_shape_invalid\"".to_string(),
        None => "null".to_string(),
    };
    verdict(
        mode,
        result.valid,
        &format!(
            "\"valid_shape\":{},\"reason\":{reason},\"action\":\"{}\",\
             \"signature_verified\":false,\"authenticated\":false",
            result.valid, result.action
        ),
    )
}

fn network_outage(fields: &[&str], record_lines: &[&str]) -> (String, bool) {
    let mode = "network-outage";
    if fields.len() != 5 || record_lines.len() > MAX_ITEMS {
        return malformed(mode);
    }
    let (Ok(now), Ok(outage_ms)) = (fields[2].parse::<u64>(), fields[3].parse::<u64>()) else {
        return malformed(mode);
    };
    let peer = fields[4];
    if peer.is_empty() {
        return malformed(mode);
    }
    let mut manager = NetworkRecoveryManager::new(MAX_ITEMS, outage_ms);
    let mut stored = 0_usize;
    for line in record_lines {
        let parts: Vec<&str> = line.split('\t').collect();
        if parts.len() != 4 {
            return malformed(mode);
        }
        let (Ok(last_seen), Ok(latency_ms)) =
            (parts[1].parse::<u64>(), parts[2].parse::<f64>())
        else {
            return malformed(mode);
        };
        let status = match parts[3] {
            "healthy" => PeerStatus::Healthy,
            "degraded" => PeerStatus::Degraded,
            "unreachable" => PeerStatus::Unreachable,
            "quarantined" => PeerStatus::Quarantined,
            _ => return malformed(mode),
        };
        // Malformed/future-dated records are dropped by the manager,
        // never stored as evidence of health.
        if manager.record_at(
            NetworkHealthRecord {
                peer_id: parts[0].to_string(),
                last_seen,
                latency_ms,
                status,
            },
            Some(now),
        ) {
            stored += 1;
        }
    }
    let outage = manager.detect_outage_at(peer, Some(now));
    verdict(
        mode,
        !outage,
        &format!("\"outage\":{outage},\"records_stored\":{stored}"),
    )
}

fn platform_mode(mode: &str, fields: &[&str]) -> (String, bool) {
    match mode {
        "var-es" => {
            if fields.len() != 4 {
                return malformed(mode);
            }
            let (Ok(confidence), Some(returns)) =
                (fields[2].parse::<f64>(), parse_csv_f64(fields[3]))
            else {
                return malformed(mode);
            };
            match (
                platform::historical_var(&returns, confidence),
                platform::historical_es(&returns, confidence),
            ) {
                (Some(var), Some(es)) => verdict(
                    mode,
                    true,
                    &format!("\"var\":{},\"expected_shortfall\":{}", num(var), num(es)),
                ),
                _ => verdict(mode, false, "\"reason\":\"invalid_returns_or_confidence\""),
            }
        }
        "psi" => {
            if fields.len() != 5 {
                return malformed(mode);
            }
            let (Ok(bins), Some(base), Some(current)) = (
                fields[2].parse::<usize>(),
                parse_csv_f64(fields[3]),
                parse_csv_f64(fields[4]),
            ) else {
                return malformed(mode);
            };
            let psi = platform::psi(&base, &current, bins);
            let drift = platform::drift_verdict(psi);
            verdict(
                mode,
                drift == "stable",
                &format!("\"psi\":{},\"drift\":\"{drift}\"", num(psi)),
            )
        }
        "tca" => {
            if fields.len() != 6 {
                return malformed(mode);
            }
            let parsed: Option<Vec<f64>> =
                fields[2..].iter().map(|f| f.parse::<f64>().ok()).collect();
            let Some(v) = parsed else { return malformed(mode) };
            match platform::tca_impact(v[0], v[1], v[2], v[3]) {
                Some(impact) => verdict(mode, true, &format!("\"impact\":{}", num(impact))),
                None => verdict(mode, false, "\"reason\":\"invalid_tca_inputs\""),
            }
        }
        "amihud" => {
            if fields.len() != 4 {
                return malformed(mode);
            }
            let (Some(returns), Some(volumes)) =
                (parse_csv_f64(fields[2]), parse_csv_f64(fields[3]))
            else {
                return malformed(mode);
            };
            let illiquidity = platform::amihud(&returns, &volumes);
            verdict(
                mode,
                illiquidity.is_finite(),
                &format!("\"illiquidity\":{}", num(illiquidity)),
            )
        }
        "signals" => {
            if fields.len() != 3 || fields[2].is_empty() {
                return malformed(mode);
            }
            let items: Vec<&str> = fields[2].split(',').collect();
            if items.len() > MAX_ITEMS {
                return malformed(mode);
            }
            let mut signals: Vec<(i32, f64)> = Vec::new();
            for item in items {
                let Some((direction, confidence)) = item.split_once(':') else {
                    return malformed(mode);
                };
                let (Ok(direction), Ok(confidence)) =
                    (direction.parse::<i32>(), confidence.parse::<f64>())
                else {
                    return malformed(mode);
                };
                signals.push((direction, confidence));
            }
            let (net, decision) = platform::resolve_signals(&signals);
            verdict(
                mode,
                decision != "abstain",
                &format!("\"net\":{},\"decision\":\"{decision}\"", num(net)),
            )
        }
        "transition" => {
            if fields.len() != 6 {
                return malformed(mode);
            }
            let (Some(backtest), Some(risk)) = (parse_flag(fields[4]), parse_flag(fields[5]))
            else {
                return malformed(mode);
            };
            let (ok, reason) =
                platform::strategy_transition(fields[2], fields[3], backtest, risk);
            verdict(mode, ok, &format!("\"reason\":\"{reason}\""))
        }
        "clock" => {
            if fields.len() != 4 {
                return malformed(mode);
            }
            let (Ok(offset), Ok(max)) = (fields[2].parse::<f64>(), fields[3].parse::<f64>())
            else {
                return malformed(mode);
            };
            let (state, degraded) = platform::clock_evaluate(offset, max);
            verdict(
                mode,
                !degraded,
                &format!("\"state\":\"{state}\",\"degraded\":{degraded}"),
            )
        }
        "deploy" => {
            if fields.len() != 6 {
                return malformed(mode);
            }
            let (Some(pinned), Some(rollback)) = (parse_flag(fields[4]), parse_flag(fields[5]))
            else {
                return malformed(mode);
            };
            let (ok, reason) = platform::deploy_gate(fields[2], fields[3], pinned, rollback);
            verdict(mode, ok, &format!("\"reason\":\"{reason}\""))
        }
        "compliance" => {
            if fields.len() != 5 || fields[4].is_empty() {
                return malformed(mode);
            }
            let (Ok(threshold), Ok(burst)) =
                (fields[2].parse::<f64>(), fields[3].parse::<i64>())
            else {
                return malformed(mode);
            };
            let items: Vec<&str> = fields[4].split(',').collect();
            if items.len() > MAX_ITEMS {
                return malformed(mode);
            }
            let mut events: Vec<(i64, &str)> = Vec::new();
            for item in items {
                let Some((ts, kind)) = item.split_once(':') else {
                    return malformed(mode);
                };
                let Ok(ts) = ts.parse::<i64>() else {
                    return malformed(mode);
                };
                events.push((ts, kind));
            }
            let flags = platform::compliance_review(&events, threshold, burst);
            let flags_json = flags
                .iter()
                .map(|flag| format!("\"{flag}\""))
                .collect::<Vec<_>>()
                .join(",");
            verdict(mode, flags.is_empty(), &format!("\"flags\":[{flags_json}]"))
        }
        "lineage" => {
            if fields.len() != 4 || fields[2].is_empty() || fields[3].is_empty() {
                return malformed(mode);
            }
            let hash = platform::lineage_hash(fields[2], fields[3]);
            verdict(
                mode,
                true,
                &format!("\"checksum\":\"{hash}\",\"cryptographic\":false"),
            )
        }
        _ => malformed("unknown"),
    }
}

fn run(raw: &[u8]) -> (String, bool) {
    let Ok(text) = std::str::from_utf8(raw) else {
        return malformed("unknown");
    };
    let text = text.strip_suffix('\n').unwrap_or(text);
    if text.is_empty() || text.contains('\r') || text.bytes().any(|b| b < 0x20 && b != b'\t' && b != b'\n') {
        return malformed("unknown");
    }
    let mut lines = text.split('\n');
    let Some(header) = lines.next() else {
        return malformed("unknown");
    };
    let fields: Vec<&str> = header.split('\t').collect();
    if fields.len() < 2 || fields[0] != SCHEMA {
        return malformed("unknown");
    }
    let rest: Vec<&str> = lines.collect();
    match fields[1] {
        "network-outage" => network_outage(&fields, &rest),
        mode @ ("session-shape" | "var-es" | "psi" | "tca" | "amihud" | "signals"
        | "transition" | "clock" | "deploy" | "compliance" | "lineage") => {
            if !rest.is_empty() {
                return malformed(mode);
            }
            if mode == "session-shape" {
                session_shape(&fields)
            } else {
                platform_mode(mode, &fields)
            }
        }
        _ => malformed("unknown"),
    }
}

fn main() -> ExitCode {
    let mut raw = Vec::new();
    if std::io::stdin()
        .take(MAX_STDIN_BYTES + 1)
        .read_to_end(&mut raw)
        .is_err()
        || raw.len() as u64 > MAX_STDIN_BYTES
    {
        println!("{}", malformed("unknown").0);
        return ExitCode::from(2);
    }
    let (json, ok) = run(&raw);
    println!("{json}");
    if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ok(input: &str) -> String {
        let (json, ok) = run(input.as_bytes());
        assert!(ok, "{json}");
        assert!(json.contains("\"live_trading_authorized\":false"), "{json}");
        json
    }

    fn rejected(input: &str) -> String {
        let (json, ok) = run(input.as_bytes());
        assert!(!ok, "{json}");
        json
    }

    #[test]
    fn session_shape_is_never_authentication() {
        let json = ok(
            "osiris.risk-primitives.v1\tsession-shape\t2000\t3600\ts1\tpeer-a\treader\treader\t1000\t4600\tsig\n",
        );
        assert!(json.contains("\"valid_shape\":true"), "{json}");
        assert!(json.contains("\"authenticated\":false"), "{json}");
        assert!(json.contains("\"signature_verified\":false"), "{json}");
        // Expired, ungranted role, and missing signature all fail closed.
        rejected("osiris.risk-primitives.v1\tsession-shape\t9999\t3600\ts1\tpeer-a\treader\t-\t1000\t4600\tsig");
        rejected("osiris.risk-primitives.v1\tsession-shape\t2000\t3600\ts1\tpeer-a\treader\tadmin\t1000\t4600\tsig");
        rejected("osiris.risk-primitives.v1\tsession-shape\t2000\t3600\ts1\tpeer-a\treader\t-\t1000\t-\t");
    }

    #[test]
    fn network_outage_needs_fresh_healthy_evidence() {
        let json = ok(
            "osiris.risk-primitives.v1\tnetwork-outage\t1059\t60000\tpeer-a\npeer-a\t1000\t5\thealthy\n",
        );
        assert!(json.contains("\"outage\":false"), "{json}");
        // No evidence, stale evidence, quarantine: outage (fail-closed).
        rejected("osiris.risk-primitives.v1\tnetwork-outage\t1059\t60000\tpeer-a");
        rejected(
            "osiris.risk-primitives.v1\tnetwork-outage\t1061\t60000\tpeer-a\npeer-a\t1000\t5\thealthy",
        );
        rejected(
            "osiris.risk-primitives.v1\tnetwork-outage\t1001\t60000\tpeer-a\npeer-a\t1000\t5\tquarantined",
        );
        // Future-dated record is dropped, not stored as health.
        let json = rejected(
            "osiris.risk-primitives.v1\tnetwork-outage\t1000\t60000\tpeer-a\npeer-a\t999999999\t5\thealthy",
        );
        assert!(json.contains("\"records_stored\":0"), "{json}");
    }

    #[test]
    fn platform_modes_compute_and_fail_closed() {
        assert!(ok("osiris.risk-primitives.v1\tvar-es\t0.95\t-0.05,-0.02,0.01,0.03")
            .contains("\"expected_shortfall\""));
        rejected("osiris.risk-primitives.v1\tvar-es\t0.95\tNaN,0.01");
        assert!(ok("osiris.risk-primitives.v1\tpsi\t10\t1,2,3,4,5\t1,2,3,4,5")
            .contains("\"drift\":\"stable\""));
        rejected("osiris.risk-primitives.v1\tpsi\t10\t1,NaN\t1,2");
        assert!(ok("osiris.risk-primitives.v1\ttca\t1000\t100000\t0.02\t0.5").contains("impact"));
        rejected("osiris.risk-primitives.v1\ttca\t-1\t100000\t0.02\t0.5");
        assert!(ok("osiris.risk-primitives.v1\tamihud\t0.01,0.02\t100,200").contains("illiquidity"));
        rejected("osiris.risk-primitives.v1\tamihud\t0.01\t0");
        assert!(ok("osiris.risk-primitives.v1\tsignals\t1:0.8,-1:0.2").contains("\"decision\":\"buy\""));
        rejected("osiris.risk-primitives.v1\tsignals\t100:0.8");
        assert!(ok("osiris.risk-primitives.v1\ttransition\tshadow\tpaper\t1\t1").contains("\"ok\":true"));
        // Live is always disabled; skipping shadow is illegal.
        assert!(rejected("osiris.risk-primitives.v1\ttransition\tpaper\tlive\t1\t1")
            .contains("live_execution_disabled"));
        rejected("osiris.risk-primitives.v1\ttransition\tbacktest\tpaper\t1\t1");
        assert!(ok("osiris.risk-primitives.v1\tclock\t10\t250").contains("\"state\":\"healthy\""));
        rejected("osiris.risk-primitives.v1\tclock\t500\t250");
        assert!(ok("osiris.risk-primitives.v1\tdeploy\t1.0\t1.1\t1\t1").contains("\"ok\":true"));
        rejected("osiris.risk-primitives.v1\tdeploy\t1.0\t1.1\t0\t1");
        assert!(ok("osiris.risk-primitives.v1\tcompliance\t0.8\t1\t0:submit,10:submit")
            .contains("\"flags\":[]"));
        rejected("osiris.risk-primitives.v1\tcompliance\t0.8\t1\t0:bogus");
        let json = ok("osiris.risk-primitives.v1\tlineage\tfeature\tlog");
        assert!(json.contains("\"cryptographic\":false"), "{json}");
    }

    #[test]
    fn malformed_protocol_is_rejected_with_verdict() {
        for bad in [
            "",
            "garbage",
            "osiris.risk-primitives.v1\tnope\t1",
            "osiris.risk-primitives.v1\tclock\t10",
            "osiris.risk-primitives.v1\tclock\t10\t250\textra\nsecond-line",
            "osiris.risk-primitives.v1\tclock\t10\t250\r",
        ] {
            let json = rejected(bad);
            assert!(json.contains("risk_primitives_protocol_malformed"), "{bad}: {json}");
        }
        assert!(!run(&[0xff, 0xfe]).1);
    }
}
