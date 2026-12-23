//! Runtime Rust key-custody process (paper-only).
//!
//! Python invokes this binary digest-pinned (see
//! `osiris_api.key_custody_rust_bridge`) and passes only a *path* to a
//! `0600` secret file via environment; secret bytes never travel in
//! argv, stdin, stdout, or the Python process on wired paths. This
//! process is the only reader of TOTP seeds / Ed25519 private keys.
//!
//! Contract (stdin, UTF-8, max 64 KiB, tab-separated; tab/newline can
//! never appear inside a field because both sides reject
//! separator/control characters):
//!
//! ```text
//! osiris.key-custody.v1\ttotp-verify\t<now_secs>\t<last_counter>\t<code>
//!     env OSIRIS_TOTP_SECRET_FILE=<0600 base32 seed file>
//! osiris.key-custody.v1\ted25519-sign\t<role>\t<actor>\t<subject>\t<artifact_sha256>\t<issued_us>\t<expires_us>\t<nonce>
//!     env OSIRIS_ACTOR_KEY_FILE=<0600 32-byte seed or 64-hex file>
//! osiris.key-custody.v1\taudit-checkpoint-sign\t<signer_id>\t<anchor_id>\t<sequence>\t<event_count>\t<head_hash>\t<prev_checkpoint_hash>\t<anchored_us>
//!     env OSIRIS_AUDIT_CHECKPOINT_KEY_FILE=<0600 32-byte seed or 64-hex file>
//!     (Ed25519 audit checkpoint v2; emits public key, signature and
//!     checkpoint hash only — Python never holds the private seed)
//! osiris.key-custody.v1\ted25519-verify\t<now_us>\t<verifier_actor>\t<expected_role>\t<expected_subject>
//! actor\t<actor>\t<public_key_hex>\t<revoked 0|1>\t<role,role,...>
//! attestation\t<role>\t<actor>\t<subject>\t<artifact_sha256>\t<issued_us>\t<expires_us>\t<nonce>\t<signature_hex>
//! ```
//!
//! Output is one JSON line; secrets are never printed (signing emits
//! only the public key and signature). Exit 0 = verified/signed,
//! 2 = rejected evidence, 3 = config/input error. The verify path is
//! stateless across processes: the caller must claim the signature
//! in its durable single-use registry (the integration gate already
//! does this for HMAC evidence) so cross-process replay fails closed.
//! A valid verdict never authorizes live trading.

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::attestation::{Role, SingleUseRegistry};
use osiris_risk_kernel::audit_checkpoint::{
    checkpoint_hash_ed25519, sign_checkpoint_ed25519, Ed25519AuditCheckpoint,
};
use osiris_risk_kernel::key_custody::{
    parse_seed, read_secret_file, sign_ed25519_attestation, verify_ed25519_attestation,
    verify_totp, ActorRegistry, Ed25519Attestation,
};

const MAX_INPUT_BYTES: u64 = 64 * 1024;

fn emit(verified: bool, reasons: &[String], extra: &str) {
    // Reason codes and `extra` values come only from static strings /
    // hex / integers produced here, so no JSON escaping is needed.
    let joined = reasons
        .iter()
        .map(|r| format!("\"{r}\""))
        .collect::<Vec<_>>()
        .join(",");
    println!(
        "{{\"schema\":\"osiris.key-custody.v1\",\"verified\":{verified},\
         \"reasons\":[{joined}]{extra},\"live_trading_authorized\":false}}"
    );
}

fn parse_i64(value: &str) -> Result<i64, ()> {
    value.parse::<i64>().map_err(|_| ())
}

fn run(input: &str) -> (bool, Vec<String>, String, u8) {
    let lines: Vec<&str> = input.trim_end_matches('\n').split('\n').collect();
    if lines.is_empty() || lines.iter().any(|l| l.contains('\r') || l.is_empty()) {
        return (false, vec!["custody_input_malformed".into()], String::new(), 3);
    }
    let head: Vec<&str> = lines[0].split('\t').collect();
    if head.len() < 2 || head[0] != "osiris.key-custody.v1" {
        return (false, vec!["custody_input_malformed".into()], String::new(), 3);
    }
    match head[1] {
        "totp-verify" => {
            if lines.len() != 1 || head.len() != 5 {
                return (false, vec!["custody_input_malformed".into()], String::new(), 3);
            }
            let (now_secs, last_counter) = match (parse_i64(head[2]), parse_i64(head[3])) {
                (Ok(a), Ok(b)) => (a, b),
                _ => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let path = match std::env::var("OSIRIS_TOTP_SECRET_FILE") {
                Ok(p) if !p.is_empty() => p,
                _ => return (false, vec!["custody_not_configured".into()], String::new(), 3),
            };
            let secret = match read_secret_file(std::path::Path::new(&path)) {
                Ok(secret) => secret,
                Err(e) => return (false, vec![e.code().into()], String::new(), 3),
            };
            let seed = match secret.as_trimmed_str() {
                Some(seed) => seed.to_string(),
                None => return (false, vec!["custody_malformed".into()], String::new(), 3),
            };
            match verify_totp(&seed, head[4], now_secs, last_counter) {
                Some(counter) => (
                    true,
                    Vec::new(),
                    format!(",\"matched_counter\":{counter}"),
                    0,
                ),
                None => (
                    false,
                    vec!["invalid_or_replayed_totp".into()],
                    ",\"matched_counter\":null".into(),
                    2,
                ),
            }
        }
        "ed25519-sign" => {
            if lines.len() != 1 || head.len() != 9 {
                return (false, vec!["custody_input_malformed".into()], String::new(), 3);
            }
            let role = match Role::from_str(head[2]) {
                Some(role) => role,
                None => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let (issued_us, expires_us) = match (parse_i64(head[6]), parse_i64(head[7])) {
                (Ok(a), Ok(b)) => (a, b),
                _ => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let path = match std::env::var("OSIRIS_ACTOR_KEY_FILE") {
                Ok(p) if !p.is_empty() => p,
                _ => return (false, vec!["custody_not_configured".into()], String::new(), 3),
            };
            let secret = match read_secret_file(std::path::Path::new(&path)) {
                Ok(secret) => secret,
                Err(e) => return (false, vec![e.code().into()], String::new(), 3),
            };
            let seed = match parse_seed(&secret) {
                Some(seed) => seed,
                None => return (false, vec!["custody_malformed".into()], String::new(), 3),
            };
            let att = Ed25519Attestation {
                role,
                actor: head[3],
                subject: head[4],
                artifact_sha256: head[5],
                issued_us,
                expires_us,
                nonce: head[8],
                signature_hex: "",
            };
            match sign_ed25519_attestation(&seed, &att) {
                Some((public_key, signature)) => (
                    true,
                    Vec::new(),
                    format!(
                        ",\"public_key_hex\":\"{public_key}\",\"signature_hex\":\"{signature}\""
                    ),
                    0,
                ),
                None => (false, vec!["custody_malformed".into()], String::new(), 3),
            }
        }
        "audit-checkpoint-sign" => {
            if lines.len() != 1 || head.len() != 9 {
                return (false, vec!["custody_input_malformed".into()], String::new(), 3);
            }
            let (sequence, event_count, anchored_us) = match (
                parse_i64(head[4]),
                parse_i64(head[5]),
                parse_i64(head[8]),
            ) {
                (Ok(a), Ok(b), Ok(c)) => (a, b, c),
                _ => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let path = match std::env::var("OSIRIS_AUDIT_CHECKPOINT_KEY_FILE") {
                Ok(p) if !p.is_empty() => p,
                _ => return (false, vec!["custody_not_configured".into()], String::new(), 3),
            };
            let secret = match read_secret_file(std::path::Path::new(&path)) {
                Ok(secret) => secret,
                Err(e) => return (false, vec![e.code().into()], String::new(), 3),
            };
            let seed = match parse_seed(&secret) {
                Some(seed) => seed,
                None => return (false, vec!["custody_malformed".into()], String::new(), 3),
            };
            let cp = Ed25519AuditCheckpoint {
                anchor_id: head[3],
                signer_id: head[2],
                sequence,
                event_count,
                head_hash: head[6],
                prev_checkpoint_hash: head[7],
                anchored_us,
                signature_hex: "",
            };
            match sign_checkpoint_ed25519(&seed, &cp) {
                Ok((public_key, signature)) => (
                    true,
                    Vec::new(),
                    format!(
                        ",\"public_key_hex\":\"{public_key}\",\"signature_hex\":\"{signature}\",\"checkpoint_hash\":\"{}\"",
                        checkpoint_hash_ed25519(&cp)
                    ),
                    0,
                ),
                Err(f) => (false, vec![f.code().into()], String::new(), 3),
            }
        }
        "ed25519-verify" => {
            if head.len() != 6 || lines.len() < 3 {
                return (false, vec!["custody_input_malformed".into()], String::new(), 3);
            }
            let now_us = match parse_i64(head[2]) {
                Ok(v) => v,
                Err(()) => {
                    return (false, vec!["custody_input_malformed".into()], String::new(), 3)
                }
            };
            let expected_role = match Role::from_str(head[4]) {
                Some(role) => role,
                None => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let mut registry = ActorRegistry::new();
            let mut attestation_line: Option<Vec<&str>> = None;
            for line in &lines[1..] {
                let fields: Vec<&str> = line.split('\t').collect();
                match fields.first().copied() {
                    Some("actor") if fields.len() == 5 && attestation_line.is_none() => {
                        let roles: Option<Vec<Role>> =
                            fields[4].split(',').map(Role::from_str).collect();
                        let roles = match roles {
                            Some(roles) if !roles.is_empty() => roles,
                            _ => {
                                return (
                                    false,
                                    vec!["custody_input_malformed".into()],
                                    String::new(),
                                    3,
                                )
                            }
                        };
                        if registry.register(fields[1], fields[2], &roles).is_err() {
                            return (
                                false,
                                vec!["custody_registry_malformed".into()],
                                String::new(),
                                3,
                            );
                        }
                        match fields[3] {
                            "0" => {}
                            "1" => {
                                registry.revoke(fields[1]);
                            }
                            _ => {
                                return (
                                    false,
                                    vec!["custody_input_malformed".into()],
                                    String::new(),
                                    3,
                                )
                            }
                        }
                    }
                    Some("attestation") if fields.len() == 9 && attestation_line.is_none() => {
                        attestation_line = Some(fields);
                    }
                    _ => {
                        return (false, vec!["custody_input_malformed".into()], String::new(), 3)
                    }
                }
            }
            let fields = match attestation_line {
                Some(fields) => fields,
                None => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let role = match Role::from_str(fields[1]) {
                Some(role) => role,
                None => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let (issued_us, expires_us) = match (parse_i64(fields[5]), parse_i64(fields[6])) {
                (Ok(a), Ok(b)) => (a, b),
                _ => return (false, vec!["custody_input_malformed".into()], String::new(), 3),
            };
            let att = Ed25519Attestation {
                role,
                actor: fields[2],
                subject: fields[3],
                artifact_sha256: fields[4],
                issued_us,
                expires_us,
                nonce: fields[7],
                signature_hex: fields[8],
            };
            let reasons = verify_ed25519_attestation(
                &registry,
                &att,
                expected_role,
                head[5],
                head[3],
                now_us,
                &SingleUseRegistry::new(),
            );
            if reasons.is_empty() {
                (true, reasons, String::new(), 0)
            } else {
                (false, reasons, String::new(), 2)
            }
        }
        _ => (false, vec!["custody_input_malformed".into()], String::new(), 3),
    }
}

fn main() -> ExitCode {
    let mut input = String::new();
    let read = std::io::stdin()
        .take(MAX_INPUT_BYTES + 1)
        .read_to_string(&mut input);
    if read.is_err() || input.len() as u64 > MAX_INPUT_BYTES {
        emit(false, &["custody_input_malformed".to_string()], "");
        return ExitCode::from(3);
    }
    let (verified, reasons, extra, code) = run(&input);
    emit(verified, &reasons, &extra);
    ExitCode::from(code)
}
