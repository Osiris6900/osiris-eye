//! Paper-broker credential gateway binary (paper-only).
//!
//! Modes:
//! - `issue --credential-file F --order-fingerprint HEX
//!   --expires-at UNIX [--nonce HEX]`: operator-side; prints the
//!   single-use approval token JSON. Requires the credential file,
//!   so Python cannot mint approvals.
//! - `consume --credential-file F --state-dir D`: token fields as
//!   `key=value` lines on stdin; verifies + consumes exactly once.
//! - `submit --credential-file F --state-dir D [--curl-bin PATH]`:
//!   token fields, a `---` line, then the order JSON body on stdin.
//!   Consumes the token first (a failed send still burns it --
//!   reconcile, never retry blindly), then POSTs to the hardcoded
//!   Alpaca PAPER origin via curl, with the credential headers fed
//!   through curl's config stream on stdin so the raw credential
//!   never appears in argv or returns to Python.
//!
//! Verdict is one JSON line on stdout; `submit` appends the broker
//! response body after it. Malformed input exits 2 with no verdict.
//! `live_trading_authorized` is always false; there is no live
//! origin to configure.
#![cfg_attr(not(test), deny(clippy::unwrap_used, clippy::expect_used))]

use std::collections::HashMap;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};

use osiris_risk_kernel::broker_gateway::{
    consume_token, hex_encode, issue_token, load_credential, ApprovalToken,
    PAPER_BROKER_ORIGIN,
};

const MAX_STDIN_BYTES: u64 = 64 * 1024;
const MAX_RESPONSE_BYTES: usize = 256 * 1024;

fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

fn verdict(authorized: bool, reason: &str, fingerprint: &str) {
    println!(
        "{{\"schema\":\"osiris.paper-broker-gateway.v1\",\"authorized\":{},\
         \"reason\":\"{}\",\"credential_fingerprint\":\"{}\",\
         \"live_trading_authorized\":false}}",
        authorized, reason, fingerprint
    );
}

struct Args {
    mode: String,
    credential_file: Option<PathBuf>,
    state_dir: Option<PathBuf>,
    order_fingerprint: Option<String>,
    expires_at: Option<i64>,
    nonce: Option<String>,
    curl_bin: Option<PathBuf>,
    method: Option<String>,
    path: Option<String>,
}

fn parse_args() -> Option<Args> {
    let mut argv = std::env::args().skip(1);
    let mode = argv.next()?;
    if !matches!(mode.as_str(), "issue" | "consume" | "submit" | "request") {
        return None;
    }
    let mut args = Args {
        mode,
        credential_file: None,
        state_dir: None,
        order_fingerprint: None,
        expires_at: None,
        nonce: None,
        curl_bin: None,
        method: None,
        path: None,
    };
    while let Some(flag) = argv.next() {
        let value = argv.next()?;
        match flag.as_str() {
            "--credential-file" => args.credential_file = Some(PathBuf::from(value)),
            "--state-dir" => args.state_dir = Some(PathBuf::from(value)),
            "--order-fingerprint" => args.order_fingerprint = Some(value),
            "--expires-at" => args.expires_at = Some(value.parse().ok()?),
            "--nonce" => args.nonce = Some(value),
            "--method" => args.method = Some(value),
            "--path" => args.path = Some(value),
            "--curl-bin" => {
                let path = PathBuf::from(value);
                if !path.is_absolute() {
                    return None;
                }
                args.curl_bin = Some(path);
            }
            _ => return None,
        }
    }
    Some(args)
}

fn random_nonce() -> Option<String> {
    let mut bytes = [0u8; 16];
    std::fs::File::open("/dev/urandom")
        .ok()?
        .read_exact(&mut bytes)
        .ok()?;
    Some(hex_encode(&bytes))
}

fn read_stdin() -> Option<Vec<u8>> {
    let mut raw = Vec::new();
    std::io::stdin()
        .take(MAX_STDIN_BYTES + 1)
        .read_to_end(&mut raw)
        .ok()?;
    if raw.len() as u64 > MAX_STDIN_BYTES {
        return None;
    }
    Some(raw)
}

/// Parse token `key=value` lines; returns the token, the order
/// fingerprint it must match, and any bytes after a `---` line.
fn parse_token_stdin(raw: &[u8]) -> Option<(ApprovalToken, String, Vec<u8>)> {
    let split = raw
        .windows(5)
        .position(|w| w == b"\n---\n")
        .map(|i| (i + 1, i + 5));
    let (head, body) = match split {
        Some((head_end, body_start)) => (&raw[..head_end], raw[body_start..].to_vec()),
        None => (raw, Vec::new()),
    };
    let text = std::str::from_utf8(head).ok()?;
    let mut fields: HashMap<&str, &str> = HashMap::new();
    for line in text.lines() {
        if line.is_empty() {
            continue;
        }
        let (key, value) = line.split_once('=')?;
        if fields.insert(key, value).is_some() {
            return None;
        }
    }
    let token = ApprovalToken {
        token_id: fields.get("token_id")?.to_string(),
        order_fingerprint: fields.get("order_fingerprint")?.to_string(),
        expires_at: fields.get("expires_at")?.parse().ok()?,
        nonce: fields.get("nonce")?.to_string(),
        mac: fields.get("mac")?.to_string(),
    };
    if fields.len() != 5 {
        return None;
    }
    Some((token.clone(), token.order_fingerprint.clone(), body))
}

/// Only order lookup/cancel paths may be proxied without an approval
/// token; anything else (including any live-looking or traversal
/// path) is refused. Paper origin is hardcoded regardless.
fn request_path_ok(method: &str, path: &str) -> bool {
    let id_ok = |id: &str| {
        !id.is_empty()
            && id.len() <= 128
            && id.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
    };
    match method {
        "GET" => path
            .strip_prefix("/v2/orders:by_client_order_id?client_order_id=")
            .is_some_and(id_ok),
        "DELETE" => path.strip_prefix("/v2/orders/").is_some_and(id_ok),
        _ => false,
    }
}

fn broker_request(
    credential: &osiris_risk_kernel::broker_gateway::PaperCredential,
    state_dir: &Path,
    curl_bin: &Path,
    method: &str,
    path: &str,
    body: &[u8],
) -> Result<Vec<u8>, &'static str> {
    if method == "POST" && (body.is_empty() || body.len() > 16 * 1024) {
        return Err("paper_broker_body_invalid");
    }
    // Body is not secret; headers are. Body goes to a 0600 temp file
    // in the state dir, headers through curl's stdin config stream,
    // so neither argv nor Python ever carries the credential.
    let nonce = random_nonce().ok_or("paper_broker_gateway_unavailable")?;
    let body_path = state_dir.join(format!(".submit-body-{nonce}.json"));
    if method == "POST" {
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options
            .open(&body_path)
            .map_err(|_| "paper_broker_gateway_unavailable")?;
        file.write_all(body)
            .map_err(|_| "paper_broker_gateway_unavailable")?;
    }
    let (key_header, secret_header) = credential.header_lines();
    let data_line = if method == "POST" {
        format!("data-binary = \"@{}\"\n", body_path.display())
    } else {
        String::new()
    };
    let config = format!(
        "url = \"{PAPER_BROKER_ORIGIN}{path}\"\n\
         request = \"{method}\"\n\
         header = \"Content-Type: application/json\"\n\
         header = \"{key_header}\"\n\
         header = \"{secret_header}\"\n\
         {data_line}\
         max-time = 15\n\
         max-filesize = {MAX_RESPONSE_BYTES}\n\
         silent\nshow-error\n"
    );
    let result = (|| {
        let mut child = Command::new(curl_bin)
            .args(["-K", "-"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .env_clear()
            .spawn()
            .map_err(|_| "paper_broker_gateway_unavailable")?;
        child
            .stdin
            .as_mut()
            .ok_or("paper_broker_gateway_unavailable")?
            .write_all(config.as_bytes())
            .map_err(|_| "paper_broker_gateway_unavailable")?;
        let output = child
            .wait_with_output()
            .map_err(|_| "paper_broker_gateway_unavailable")?;
        if !output.status.success() || output.stdout.len() > MAX_RESPONSE_BYTES {
            return Err("paper_broker_send_failed");
        }
        Ok(output.stdout)
    })();
    let _ = std::fs::remove_file(&body_path);
    result
}

fn main() -> ExitCode {
    let Some(args) = parse_args() else {
        eprintln!("usage: paper-broker-gateway issue|consume|submit --credential-file F [--state-dir D]");
        return ExitCode::from(2);
    };
    let Some(credential_file) = &args.credential_file else {
        return ExitCode::from(2);
    };
    let credential = match load_credential(credential_file) {
        Ok(credential) => credential,
        Err(reason) => {
            verdict(false, reason, "");
            return ExitCode::SUCCESS;
        }
    };
    let fingerprint = credential.fingerprint();
    match args.mode.as_str() {
        "issue" => {
            let (Some(order_fingerprint), Some(expires_at)) =
                (&args.order_fingerprint, args.expires_at)
            else {
                return ExitCode::from(2);
            };
            let nonce = match &args.nonce {
                Some(nonce) => nonce.clone(),
                None => match random_nonce() {
                    Some(nonce) => nonce,
                    None => {
                        verdict(false, "paper_broker_gateway_unavailable", &fingerprint);
                        return ExitCode::SUCCESS;
                    }
                },
            };
            match issue_token(&credential, order_fingerprint, expires_at, &nonce, now_unix()) {
                Ok(token) => println!(
                    "{{\"schema\":\"osiris.paper-broker-approval.v1\",\
                     \"token_id\":\"{}\",\"order_fingerprint\":\"{}\",\
                     \"expires_at\":{},\"nonce\":\"{}\",\"mac\":\"{}\",\
                     \"live_trading_authorized\":false}}",
                    token.token_id, token.order_fingerprint, token.expires_at,
                    token.nonce, token.mac
                ),
                Err(reason) => verdict(false, reason, &fingerprint),
            }
            ExitCode::SUCCESS
        }
        "request" => {
            let (Some(state_dir), Some(method), Some(path)) =
                (&args.state_dir, &args.method, &args.path)
            else {
                return ExitCode::from(2);
            };
            if !request_path_ok(method, path) {
                verdict(false, "paper_broker_body_invalid", &fingerprint);
                return ExitCode::SUCCESS;
            }
            let curl_bin = args
                .curl_bin
                .clone()
                .unwrap_or_else(|| PathBuf::from("/usr/bin/curl"));
            match broker_request(&credential, state_dir, &curl_bin, method, path, &[]) {
                Ok(response) => {
                    verdict(true, "paper_broker_submitted", &fingerprint);
                    let _ = std::io::stdout().write_all(&response);
                }
                Err(reason) => verdict(true, reason, &fingerprint),
            }
            ExitCode::SUCCESS
        }
        "consume" | "submit" => {
            let Some(state_dir) = &args.state_dir else {
                return ExitCode::from(2);
            };
            let Some(raw) = read_stdin() else {
                return ExitCode::from(2);
            };
            let Some((token, order_fingerprint, body)) = parse_token_stdin(&raw) else {
                return ExitCode::from(2);
            };
            if args.mode == "submit" && body.is_empty() {
                return ExitCode::from(2);
            }
            if let Err(reason) =
                consume_token(&credential, state_dir, &token, &order_fingerprint, now_unix())
            {
                verdict(false, reason, &fingerprint);
                return ExitCode::SUCCESS;
            }
            if args.mode == "consume" {
                verdict(true, "approval_token_consumed", &fingerprint);
                return ExitCode::SUCCESS;
            }
            let curl_bin = args
                .curl_bin
                .clone()
                .unwrap_or_else(|| PathBuf::from("/usr/bin/curl"));
            match broker_request(&credential, state_dir, &curl_bin, "POST", "/v2/orders", &body) {
                Ok(response) => {
                    verdict(true, "paper_broker_submitted", &fingerprint);
                    let _ = std::io::stdout().write_all(&response);
                    ExitCode::SUCCESS
                }
                Err(reason) => {
                    // Token is already burned: report authorized-but-
                    // failed so Python reconciles instead of retrying.
                    verdict(true, reason, &fingerprint);
                    ExitCode::SUCCESS
                }
            }
        }
        _ => ExitCode::from(2),
    }
}
