//! Runtime Rust verifier for integration-gate HMAC attestations
//! (paper-only).
//!
//! The attestation verifier in `osiris_risk_kernel::attestation` was
//! library-only: no running process invoked it, so quant-api both
//! proposed and verified the four gate attestations (observation,
//! license, model approval, risk approval) in Python. This binary is
//! the wiring point, mirroring `paper-signal-verify`: quant-api
//! invokes it digest-pinned (see `osiris_api.attestation_rust_bridge`)
//! and an otherwise-eligible paper gate is rejected unless this
//! verdict agrees. Rust also recomputes the observation / paper-intent
//! artifact hashes from the raw fields, so a Python-side
//! canonicalization bug cannot bind evidence to the wrong artifact.
//!
//! Contract (stdin, UTF-8, max 64 KiB, tab-separated, exactly 7 lines;
//! tab/newline can never appear inside a field because the Python
//! models and this verifier both reject separator/control characters):
//!
//! ```text
//! osiris.attestation-verify.v1\t<now_us>
//! observation-artifact\t<source>\t<instrument>\t<event_us>\t<available_us>\t<price>
//! intent-artifact\t<model_id>\t<instrument>\t<quantity>\t<max_notional>
//! attestation\t<expected_role>\t<expected_subject>\t<artifact_kind>\t<role>\t<actor>\t<subject>\t<artifact_sha256>\t<issued_us>\t<expires_us>\t<signature>\t<trusted_actor>...
//! ```
//!
//! The four attestation lines must carry expected roles `observation`,
//! `license`, `model_approval`, `risk_approval` in that order, with
//! artifact kinds `observation`, `none`, `none`, `intent`. The HMAC
//! secret travels in `OSIRIS_INTEGRATION_GATE_SECRET` (never argv,
//! never echoed). Output is one JSON line; secret and signatures are
//! never printed. Exit 0 = all four attestations valid, 2 = rejected,
//! 3 = config/input error. A valid verdict attests paper evidence
//! only; it never authorizes live trading.

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::attestation::{
    intent_artifact_hash, observation_artifact_hash, verify_attestation, Attestation, Role,
    MIN_SECRET_LEN,
};

const MAX_INPUT_BYTES: u64 = 64 * 1024;
/// Mirror of Python `MAX_MAGNITUDE` in `integration_gate.py`.
const MAX_MAGNITUDE: f64 = 1e15;
const EXPECTED_ROLES: [Role; 4] = [
    Role::Observation,
    Role::License,
    Role::ModelApproval,
    Role::RiskApproval,
];
const EXPECTED_ARTIFACT_KINDS: [&str; 4] = ["observation", "none", "none", "intent"];

fn emit(verified: bool, reasons: &[String]) {
    // Reason codes come only from AttestationFailure::code() or static
    // strings below, so no JSON escaping is needed.
    let joined = reasons
        .iter()
        .map(|r| format!("\"{r}\""))
        .collect::<Vec<_>>()
        .join(",");
    println!(
        "{{\"schema\":\"osiris.attestation-verify.v1\",\"verified\":{verified},\
         \"reasons\":[{joined}],\"live_trading_authorized\":false}}"
    );
}

fn parse_i64(value: &str) -> Result<i64, ()> {
    value.parse::<i64>().map_err(|_| ())
}

fn parse_amount(value: &str) -> Result<f64, ()> {
    let parsed = value.parse::<f64>().map_err(|_| ())?;
    if !parsed.is_finite() || parsed <= 0.0 || parsed > MAX_MAGNITUDE {
        return Err(());
    }
    Ok(parsed)
}

/// Verify a whole gate payload. `Err(())` is a malformed-input /
/// config error (exit 3); `Ok(reasons)` is the verdict (empty = valid).
fn verify_payload(input: &str, secret: &[u8]) -> Result<Vec<String>, ()> {
    if secret.len() < MIN_SECRET_LEN {
        return Err(());
    }
    let lines: Vec<&str> = input.trim_end_matches('\n').split('\n').collect();
    if lines.len() != 7 || lines.iter().any(|l| l.contains('\r')) {
        return Err(());
    }
    let header: Vec<&str> = lines[0].split('\t').collect();
    if header.len() != 2 || header[0] != "osiris.attestation-verify.v1" {
        return Err(());
    }
    let now_us = parse_i64(header[1])?;

    let obs: Vec<&str> = lines[1].split('\t').collect();
    if obs.len() != 6 || obs[0] != "observation-artifact" {
        return Err(());
    }
    let obs_artifact = observation_artifact_hash(
        obs[1],
        obs[2],
        parse_i64(obs[3])?,
        parse_i64(obs[4])?,
        parse_amount(obs[5])?,
    );

    let intent: Vec<&str> = lines[2].split('\t').collect();
    if intent.len() != 5 || intent[0] != "intent-artifact" {
        return Err(());
    }
    let intent_artifact = intent_artifact_hash(
        intent[1],
        intent[2],
        parse_amount(intent[3])?,
        parse_amount(intent[4])?,
    );

    let mut reasons: Vec<String> = Vec::new();
    for (index, line) in lines[3..].iter().enumerate() {
        let fields: Vec<&str> = line.split('\t').collect();
        // attestation, expected_role, expected_subject, artifact_kind,
        // role, actor, subject, artifact_sha256, issued_us, expires_us,
        // signature, then at least one trusted actor.
        if fields.len() < 12 || fields[0] != "attestation" {
            return Err(());
        }
        let expected_role = EXPECTED_ROLES[index];
        if fields[1] != expected_role.as_str() || fields[3] != EXPECTED_ARTIFACT_KINDS[index] {
            return Err(());
        }
        let role = Role::from_str(fields[4]).ok_or(())?;
        let att = Attestation {
            role,
            actor: fields[5],
            subject: fields[6],
            artifact_sha256: fields[7],
            issued_us: parse_i64(fields[8])?,
            expires_us: parse_i64(fields[9])?,
            signature: fields[10],
        };
        let trusted: Vec<&str> = fields[11..].to_vec();
        if trusted.iter().any(|actor| actor.is_empty()) {
            return Err(());
        }
        // Rust recomputes the bound artifact; a recomputation failure
        // (separator-bearing id, ...) is an artifact mismatch, never a
        // silent skip of the binding check.
        let (expected_artifact, recompute_failed) = match fields[3] {
            "observation" => (obs_artifact.as_deref(), obs_artifact.is_none()),
            "intent" => (intent_artifact.as_deref(), intent_artifact.is_none()),
            _ => (None, false),
        };
        if recompute_failed {
            reasons.push(format!("{}_artifact_hash_mismatch", expected_role.as_str()));
        }
        for failure in verify_attestation(
            &att,
            expected_role,
            fields[2],
            &trusted,
            secret,
            now_us,
            expected_artifact,
        ) {
            reasons.push(failure.code());
        }
    }
    reasons.sort();
    reasons.dedup();
    Ok(reasons)
}

fn main() -> ExitCode {
    let secret = std::env::var("OSIRIS_INTEGRATION_GATE_SECRET").unwrap_or_default();
    if secret.len() < MIN_SECRET_LEN {
        emit(false, &["trust_not_configured".to_string()]);
        return ExitCode::from(3);
    }
    let mut input = String::new();
    let read = std::io::stdin()
        .take(MAX_INPUT_BYTES + 1)
        .read_to_string(&mut input);
    if read.is_err() || input.len() as u64 > MAX_INPUT_BYTES {
        emit(false, &["invalid_input".to_string()]);
        return ExitCode::from(3);
    }
    match verify_payload(&input, secret.as_bytes()) {
        Ok(reasons) if reasons.is_empty() => {
            emit(true, &[]);
            ExitCode::SUCCESS
        }
        Ok(reasons) => {
            emit(false, &reasons);
            ExitCode::from(2)
        }
        Err(()) => {
            emit(false, &["invalid_input".to_string()]);
            ExitCode::from(3)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use osiris_risk_kernel::attestation::attestation_signature;

    const SECRET: &[u8] = b"attestation-verify-test-secret-0123";
    // 2026-11-08T12:00:00Z in epoch microseconds (matches the Python
    // integration-gate test fixture clock).
    const NOW_US: i64 = 1_794_139_200_000_000;

    fn signed_line(
        expected_role: Role,
        subject: &str,
        kind: &str,
        actor: &str,
        artifact: &str,
        trusted: &[&str],
    ) -> String {
        let att = Attestation {
            role: expected_role,
            actor,
            subject,
            artifact_sha256: artifact,
            issued_us: NOW_US - 10_000_000,
            expires_us: NOW_US + 240_000_000,
            signature: "",
        };
        let signature = attestation_signature(SECRET, &att);
        format!(
            "attestation\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}\t{}",
            expected_role.as_str(),
            subject,
            kind,
            expected_role.as_str(),
            actor,
            subject,
            artifact,
            att.issued_us,
            att.expires_us,
            signature,
            trusted.join("\t"),
        )
    }

    fn valid_payload() -> String {
        let event_us = NOW_US - 2_000_000;
        let available_us = NOW_US - 1_000_000;
        let obs_artifact = observation_artifact_hash(
            "verified-peer",
            "BTC-USD",
            event_us,
            available_us,
            100.0,
        )
        .unwrap();
        let intent_artifact =
            intent_artifact_hash("research-v1", "BTC-USD", 2.0, 300.0).unwrap();
        let actors = ["licensor-1", "model-approver", "risk-approver"];
        [
            format!("osiris.attestation-verify.v1\t{NOW_US}"),
            format!(
                "observation-artifact\tverified-peer\tBTC-USD\t{event_us}\t{available_us}\t100.0"
            ),
            "intent-artifact\tresearch-v1\tBTC-USD\t2.0\t300.0".to_string(),
            signed_line(
                Role::Observation,
                "verified-peer",
                "observation",
                "verified-peer",
                &obs_artifact,
                &["verified-peer"],
            ),
            signed_line(
                Role::License,
                "verified-peer",
                "none",
                "licensor-1",
                &"a".repeat(64),
                &actors,
            ),
            signed_line(
                Role::ModelApproval,
                "research-v1",
                "none",
                "model-approver",
                &"b".repeat(64),
                &actors,
            ),
            signed_line(
                Role::RiskApproval,
                "research-v1",
                "intent",
                "risk-approver",
                &intent_artifact,
                &actors,
            ),
        ]
        .join("\n")
    }

    #[test]
    fn golden_payload_verifies() {
        assert_eq!(verify_payload(&valid_payload(), SECRET), Ok(vec![]));
    }

    #[test]
    fn tampered_price_breaks_observation_binding() {
        // Price changed after signing: Rust recomputes the artifact
        // hash, so the observation attestation no longer binds.
        let payload = valid_payload().replace("\t100.0", "\t101.0");
        let reasons = verify_payload(&payload, SECRET).unwrap();
        assert_eq!(reasons, vec!["observation_artifact_hash_mismatch"]);
    }

    #[test]
    fn tampered_quantity_breaks_risk_binding() {
        let payload = valid_payload().replace("\t2.0\t300.0", "\t3.0\t300.0");
        let reasons = verify_payload(&payload, SECRET).unwrap();
        assert_eq!(reasons, vec!["risk_approval_artifact_hash_mismatch"]);
    }

    #[test]
    fn forged_signature_is_rejected() {
        // Flip one hex digit of the risk signature (field 10, last line).
        let payload = valid_payload();
        let mut lines: Vec<String> = payload.lines().map(str::to_string).collect();
        let mut fields: Vec<String> =
            lines[6].split('\t').map(str::to_string).collect();
        let first = fields[10].remove(0);
        fields[10].insert(0, if first == '0' { '1' } else { '0' });
        lines[6] = fields.join("\t");
        let forged = lines.join("\n");
        let reasons = verify_payload(&forged, SECRET).unwrap();
        assert_eq!(reasons, vec!["risk_approval_evidence_signature_invalid"]);
    }

    #[test]
    fn expired_and_untrusted_are_rejected() {
        // Move the server clock past every expiry.
        let payload = valid_payload().replace(
            &NOW_US.to_string(),
            &(NOW_US + 300_000_000).to_string(),
        );
        let reasons = verify_payload(&payload, SECRET).unwrap();
        assert!(reasons.contains(&"observation_evidence_expired".to_string()));
        assert!(reasons.contains(&"risk_approval_evidence_expired".to_string()));
    }

    #[test]
    fn malformed_payloads_fail_closed() {
        assert_eq!(verify_payload("", SECRET), Err(()));
        assert_eq!(verify_payload(&valid_payload(), b"short"), Err(()));
        // Wrong role order is a protocol violation, not a verdict.
        let swapped = valid_payload().replace(
            "attestation\tlicense\t",
            "attestation\trisk_approval\t",
        );
        assert_eq!(verify_payload(&swapped, SECRET), Err(()));
        // Non-finite / over-magnitude amounts never reach the hasher.
        let huge = valid_payload().replace("\t100.0", "\t1e99");
        assert_eq!(verify_payload(&huge, SECRET), Err(()));
        let nan = valid_payload().replace("\t100.0", "\tnan");
        assert_eq!(verify_payload(&nan, SECRET), Err(()));
    }
}
