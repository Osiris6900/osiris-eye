//! End-to-end protocol tests for the risk-veto-eval and
//! paper-broker-gateway binaries the Python bridges invoke.

use std::io::Write;
use std::process::{Command, Stdio};

fn run(bin: &str, args: &[&str], stdin: &[u8]) -> (i32, String) {
    let mut child = Command::new(bin)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn binary");
    // A binary that rejects malformed input may exit before reading
    // all of stdin; BrokenPipe on the write is that fail-closed path,
    // not a test failure (same flake as kill_switch_binary).
    match child.stdin.as_mut().expect("stdin").write_all(stdin) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::BrokenPipe => {}
        Err(error) => panic!("write stdin: {error}"),
    }
    drop(child.stdin.take());
    let output = child.wait_with_output().expect("wait");
    (
        output.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&output.stdout).into_owned(),
    )
}

const VETO_INPUT: &str = "side=BUY\nquantity=1\nprice=100\nfee=0\ncash=10000\n\
held_quantity=0\nposition_notional=0\ngross_exposure=0\nmax_order_notional=1000\n\
max_position_notional=5000\nmax_gross_exposure=10000\nmark_price=100\n\
mark_age_seconds=10\nmax_mark_age_seconds=300\nmax_future_skew_seconds=60\n\
max_deviation_bps=2000\n";

#[test]
fn risk_veto_eval_approves_and_vetoes() {
    let bin = env!("CARGO_BIN_EXE_risk-veto-eval");
    let (code, out) = run(bin, &[], VETO_INPUT.as_bytes());
    assert_eq!(code, 0);
    assert!(out.contains("\"approved\":true"), "{out}");
    assert!(out.contains("\"live_trading_authorized\":false"), "{out}");

    let stale = VETO_INPUT.replace("\nmark_age_seconds=10\n", "\nmark_age_seconds=301\n");
    let (code, out) = run(bin, &[], stale.as_bytes());
    assert_eq!(code, 0);
    assert!(out.contains("\"approved\":false"), "{out}");
    assert!(out.contains("stale_market_data"), "{out}");

    let deviant = VETO_INPUT.replace("\nprice=100\n", "\nprice=200\n");
    let (_, out) = run(bin, &[], deviant.as_bytes());
    assert!(out.contains("reference_price_deviation_exceeded"), "{out}");
}

#[test]
fn risk_veto_eval_malformed_input_exits_2() {
    let bin = env!("CARGO_BIN_EXE_risk-veto-eval");
    for bad in [
        "side=BUY\n",
        "side=BUY\nside=SELL\n",
        "unknown=1\n",
        "no-equals-line\n",
    ] {
        let (code, out) = run(bin, &[], bad.as_bytes());
        assert_eq!(code, 2, "{bad}");
        assert!(out.is_empty(), "{out}");
    }
}

fn json_field<'a>(text: &'a str, key: &str) -> &'a str {
    let needle = format!("\"{key}\":\"");
    let start = text.find(&needle).expect("field") + needle.len();
    let end = text[start..].find('"').expect("field end") + start;
    &text[start..end]
}

#[test]
fn paper_broker_gateway_issue_consume_replay() {
    let bin = env!("CARGO_BIN_EXE_paper-broker-gateway");
    let dir = std::env::temp_dir().join(format!(
        "osiris-gateway-bin-test-{}",
        std::process::id()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("dir");
    let credential = dir.join("credential.txt");
    std::fs::write(&credential, "key=PKTESTKEY123456\nsecret=test-secret-value-123456\n")
        .expect("credential");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&credential, std::fs::Permissions::from_mode(0o600))
            .expect("chmod");
    }
    let credential_arg = credential.to_string_lossy().into_owned();
    let state_arg = dir.to_string_lossy().into_owned();
    let fingerprint = "a".repeat(64);
    let expires = (std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock")
        .as_secs()
        + 3600)
        .to_string();

    let (code, issued) = run(
        bin,
        &[
            "issue", "--credential-file", &credential_arg,
            "--order-fingerprint", &fingerprint, "--expires-at", &expires,
        ],
        b"",
    );
    assert_eq!(code, 0);
    assert!(issued.contains("\"live_trading_authorized\":false"), "{issued}");
    // The raw credential never appears in any output.
    assert!(!issued.contains("PKTESTKEY"), "{issued}");
    assert!(!issued.contains("test-secret"), "{issued}");

    let token_stdin = format!(
        "token_id={}\norder_fingerprint={}\nexpires_at={}\nnonce={}\nmac={}\n",
        json_field(&issued, "token_id"),
        fingerprint,
        expires,
        json_field(&issued, "nonce"),
        json_field(&issued, "mac"),
    );
    let (code, out) = run(
        bin,
        &["consume", "--credential-file", &credential_arg, "--state-dir", &state_arg],
        token_stdin.as_bytes(),
    );
    assert_eq!(code, 0);
    assert!(out.contains("\"authorized\":true"), "{out}");
    assert!(!out.contains("test-secret"), "{out}");

    // Replay of the same token is refused.
    let (_, out) = run(
        bin,
        &["consume", "--credential-file", &credential_arg, "--state-dir", &state_arg],
        token_stdin.as_bytes(),
    );
    assert!(out.contains("\"authorized\":false"), "{out}");
    assert!(out.contains("approval_token_already_consumed"), "{out}");

    // Tampered MAC is refused.
    let tampered = token_stdin.replace(json_field(&issued, "mac"), &"0".repeat(64));
    let (_, out) = run(
        bin,
        &["consume", "--credential-file", &credential_arg, "--state-dir", &state_arg],
        tampered.as_bytes(),
    );
    assert!(out.contains("approval_token_tampered"), "{out}");

    let _ = std::fs::remove_dir_all(&dir);
}
