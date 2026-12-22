//! Runtime Rust verifier for the keyless hash-chained JSONL archive.
//!
//! quant-api (`osiris_api.keyless_archive_rust`) invokes this binary
//! digest-pinned, passes the provider allowlist as repeated
//! `--provider <name>` arguments and the raw archive bytes on stdin,
//! and requires the verdict to agree with its Python parse before any
//! record is trusted for freshness/signal decisions.
//!
//! Output is one JSON line; archive contents are never echoed.
//! Exit 0 = chain verified, 2 = rejected, 3 = config/input error.
//! A verified archive is still `licensed=false` research data; it
//! never authorizes live trading or peer relay.

use std::io::Read;
use std::process::ExitCode;

use osiris_p2p_node::keyless_archive::{verify_archive, GENESIS_HASH, MAX_ARCHIVE_BYTES};

fn emit(verified: bool, records: usize, head_hash: &str, reason: &str) {
    // Fixed-shape JSON; reason/head_hash are internal values only
    // (static reason codes and a hex digest), never archive content.
    println!(
        "{{\"schema\":\"osiris.keyless-archive-verify.v1\",\"verified\":{verified},\
         \"records\":{records},\"head_hash\":\"{head_hash}\",\"reason\":\"{reason}\",\
         \"licensed\":false,\"live_trading_authorized\":false}}"
    );
}

fn parse_providers(args: &[String]) -> Result<Vec<String>, ()> {
    let mut providers = Vec::new();
    let mut chunks = args.chunks_exact(2);
    for pair in &mut chunks {
        let name = &pair[1];
        if pair[0] != "--provider"
            || name.is_empty()
            || name.len() > 64
            || !name
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        {
            return Err(());
        }
        providers.push(name.clone());
    }
    if !chunks.remainder().is_empty() || providers.is_empty() {
        return Err(());
    }
    Ok(providers)
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let providers = match parse_providers(&args) {
        Ok(providers) => providers,
        Err(()) => {
            emit(false, 0, GENESIS_HASH, "invalid_arguments");
            return ExitCode::from(3);
        }
    };
    let mut raw = Vec::new();
    let read = std::io::stdin()
        .take(MAX_ARCHIVE_BYTES as u64 + 1)
        .read_to_end(&mut raw);
    if read.is_err() {
        emit(false, 0, GENESIS_HASH, "invalid_input");
        return ExitCode::from(3);
    }
    let allowlist: Vec<&str> = providers.iter().map(String::as_str).collect();
    match verify_archive(&raw, &allowlist) {
        Ok(verdict) => {
            emit(true, verdict.records, &verdict.head_hash, "ok");
            ExitCode::SUCCESS
        }
        Err(reason) => {
            emit(false, 0, GENESIS_HASH, reason);
            ExitCode::from(2)
        }
    }
}
