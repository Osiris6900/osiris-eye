//! Runtime Rust verifier for signed audit checkpoints and model
//! promotion/deployment approvals (paper-only, fail-closed).
//!
//! quant-api invokes this digest-pinned via `osiris_api.p1_rust_bridge`;
//! a checkpoint or promotion is trusted only when this verdict agrees.
//! The HMAC secret travels in `OSIRIS_P1_TRUST_SECRET` (never argv,
//! never echoed). Input is stdin, UTF-8, max 64 KiB, tab-separated:
//!
//! ```text
//! osiris.p1-trust-verify.v1\t<mode>\t<now_us>
//! ```
//!
//! mode `audit-checkpoint`, then one line:
//! `checkpoint\t<anchor_id>\t<sequence>\t<event_count>\t<head_hash>\t<prev_checkpoint_hash>\t<anchored_us>\t<signature>\t<expected_prev_hash>\t<prev_sequence>`
//!
//! mode `audit-checkpoint-ed25519`, then one line:
//! `checkpoint\t<anchor_id>\t<signer_id>\t<sequence>\t<event_count>\t<head_hash>\t<prev_checkpoint_hash>\t<anchored_us>\t<signature_hex>\t<expected_prev_hash>\t<prev_sequence>`
//! The pinned public key and expected signer come from the environment
//! (`OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX`,
//! `OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID`), never from the record, and no
//! HMAC secret is required: a v2 verifier holds no signing material.
//!
//! mode `promotion`, then one line:
//! `promotion\t<model_id>\t<artifact_sha256>\t<author>\t<reviewer>\t<stage>\t<issued_us>\t<expires_us>\t<signature>\t<expected_artifact_sha256>`
//!
//! Output is one JSON line; secret/signatures never printed. Exit 0 =
//! verified, 2 = rejected, 3 = config/input error. A valid verdict
//! attests paper evidence only: no live deployment, no live trading.

use std::io::Read;
use std::process::ExitCode;

use osiris_risk_kernel::audit_checkpoint::{
    verify_checkpoint, verify_checkpoint_ed25519, AuditCheckpoint, Ed25519AuditCheckpoint,
};
use osiris_risk_kernel::attestation::MIN_SECRET_LEN;
use osiris_risk_kernel::promotion::{verify_promotion, PromotionApproval, PromotionStage};

const MAX_INPUT_BYTES: u64 = 64 * 1024;

fn emit(verified: bool, reason: &str, stage: Option<&str>) {
    // Reason/stage come only from static code strings, no escaping needed.
    let stage_json = match stage {
        Some(s) => format!(",\"stage\":\"{s}\""),
        None => String::new(),
    };
    println!(
        "{{\"schema\":\"osiris.p1-trust-verify.v1\",\"verified\":{verified},\
         \"reason\":\"{reason}\"{stage_json},\"live_deployment_authorized\":false,\
         \"live_trading_authorized\":false}}"
    );
}

fn parse_i64(value: &str) -> Result<i64, ()> {
    value.parse::<i64>().map_err(|_| ())
}

/// Ok((verified, reason, stage)); Err(()) = malformed input/config.
fn verify_payload(
    input: &str,
    secret: &[u8],
) -> Result<(bool, &'static str, Option<&'static str>), ()> {
    let lines: Vec<&str> = input.trim_end_matches('\n').split('\n').collect();
    if lines.len() != 2 || lines.iter().any(|l| l.contains('\r')) {
        return Err(());
    }
    let header: Vec<&str> = lines[0].split('\t').collect();
    if header.len() != 3 || header[0] != "osiris.p1-trust-verify.v1" {
        return Err(());
    }
    let now_us = parse_i64(header[2])?;
    let fields: Vec<&str> = lines[1].split('\t').collect();
    match header[1] {
        "audit-checkpoint" => {
            if secret.len() < MIN_SECRET_LEN {
                return Err(());
            }
            if fields.len() != 10 || fields[0] != "checkpoint" {
                return Err(());
            }
            let cp = AuditCheckpoint {
                anchor_id: fields[1],
                sequence: parse_i64(fields[2])?,
                event_count: parse_i64(fields[3])?,
                head_hash: fields[4],
                prev_checkpoint_hash: fields[5],
                anchored_us: parse_i64(fields[6])?,
                signature: fields[7],
            };
            let prev_sequence = parse_i64(fields[9])?;
            match verify_checkpoint(secret, &cp, fields[8], prev_sequence, now_us) {
                Ok(_) => Ok((true, "verified", None)),
                Err(f) => Ok((false, f.code(), None)),
            }
        }
        "audit-checkpoint-ed25519" => {
            if fields.len() != 11 || fields[0] != "checkpoint" {
                return Err(());
            }
            // Pinned trust anchors come from operator configuration,
            // never from the record under verification.
            let verifying_key = std::env::var("OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX")
                .unwrap_or_default();
            let expected_signer =
                std::env::var("OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID").unwrap_or_default();
            let cp = Ed25519AuditCheckpoint {
                anchor_id: fields[1],
                signer_id: fields[2],
                sequence: parse_i64(fields[3])?,
                event_count: parse_i64(fields[4])?,
                head_hash: fields[5],
                prev_checkpoint_hash: fields[6],
                anchored_us: parse_i64(fields[7])?,
                signature_hex: fields[8],
            };
            let prev_sequence = parse_i64(fields[10])?;
            match verify_checkpoint_ed25519(
                &verifying_key,
                &expected_signer,
                &cp,
                fields[9],
                prev_sequence,
                now_us,
            ) {
                Ok(_) => Ok((true, "verified", None)),
                Err(f) => Ok((false, f.code(), None)),
            }
        }
        "promotion" => {
            if secret.len() < MIN_SECRET_LEN {
                return Err(());
            }
            if fields.len() != 10 || fields[0] != "promotion" {
                return Err(());
            }
            let stage = match PromotionStage::from_str(fields[5]) {
                Some(s) => s,
                // No live stage exists; unknown stage is a rejection,
                // not a parse error, so callers see the refusal reason.
                None => return Ok((false, "promotion_stage_not_allowed", None)),
            };
            let ap = PromotionApproval {
                model_id: fields[1],
                artifact_sha256: fields[2],
                author: fields[3],
                reviewer: fields[4],
                stage,
                issued_us: parse_i64(fields[6])?,
                expires_us: parse_i64(fields[7])?,
                signature: fields[8],
            };
            match verify_promotion(secret, &ap, fields[9], now_us) {
                Ok(s) => Ok((true, "verified", Some(s.as_str()))),
                Err(f) => Ok((false, f.code(), None)),
            }
        }
        _ => Err(()),
    }
}

fn main() -> ExitCode {
    let secret = std::env::var("OSIRIS_P1_TRUST_SECRET").unwrap_or_default();
    let mut input = String::new();
    let read = std::io::stdin()
        .take(MAX_INPUT_BYTES + 1)
        .read_to_string(&mut input);
    if read.is_err() || input.len() as u64 > MAX_INPUT_BYTES {
        emit(false, "verifier_input_error", None);
        return ExitCode::from(3);
    }
    match verify_payload(&input, secret.as_bytes()) {
        Ok((true, reason, stage)) => {
            emit(true, reason, stage);
            ExitCode::SUCCESS
        }
        Ok((false, reason, stage)) => {
            emit(false, reason, stage);
            ExitCode::from(2)
        }
        Err(()) => {
            emit(false, "verifier_input_error", None);
            ExitCode::from(3)
        }
    }
}
