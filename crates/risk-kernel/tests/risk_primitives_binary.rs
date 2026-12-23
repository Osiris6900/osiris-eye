//! End-to-end protocol test for the risk-primitives-verify binary:
//! the executable wiring for the previously library-only
//! identity_session / network_recovery / platform modules.

use std::io::Write;
use std::process::{Command, Stdio};

fn run(stdin: &[u8]) -> (i32, String) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_risk-primitives-verify"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn risk-primitives-verify");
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

#[test]
fn session_shape_verdict_never_claims_authentication() {
    let (code, out) = run(
        b"osiris.risk-primitives.v1\tsession-shape\t2000\t3600\ts1\tpeer-a\treader\treader\t1000\t4600\tsig\n",
    );
    assert_eq!(code, 0, "{out}");
    assert!(out.contains("\"valid_shape\":true"), "{out}");
    assert!(out.contains("\"authenticated\":false"), "{out}");
    assert!(out.contains("\"signature_verified\":false"), "{out}");
    assert!(out.contains("\"live_trading_authorized\":false"), "{out}");

    let (code, out) = run(
        b"osiris.risk-primitives.v1\tsession-shape\t9999\t3600\ts1\tpeer-a\treader\t-\t1000\t4600\tsig\n",
    );
    assert_eq!(code, 2, "{out}");
    assert!(out.contains("\"valid_shape\":false"), "{out}");
}

#[test]
fn network_outage_and_platform_modes() {
    let (code, out) = run(
        b"osiris.risk-primitives.v1\tnetwork-outage\t1059\t60000\tpeer-a\npeer-a\t1000\t5\thealthy\n",
    );
    assert_eq!(code, 0, "{out}");
    assert!(out.contains("\"outage\":false"), "{out}");

    // No evidence is an outage, never healthy.
    let (code, out) = run(b"osiris.risk-primitives.v1\tnetwork-outage\t1059\t60000\tpeer-a\n");
    assert_eq!(code, 2, "{out}");
    assert!(out.contains("\"outage\":true"), "{out}");

    let (code, out) = run(b"osiris.risk-primitives.v1\ttransition\tpaper\tlive\t1\t1\n");
    assert_eq!(code, 2, "{out}");
    assert!(out.contains("live_execution_disabled"), "{out}");

    let (code, out) = run(b"osiris.risk-primitives.v1\tclock\t10\t250\n");
    assert_eq!(code, 0, "{out}");
    assert!(out.contains("\"state\":\"healthy\""), "{out}");
}

#[test]
fn malformed_input_exits_2_with_verdict() {
    for bad in [&b""[..], b"garbage\n", b"osiris.risk-primitives.v1\tnope\n"] {
        let (code, out) = run(bad);
        assert_eq!(code, 2, "{out}");
        assert!(out.contains("risk_primitives_protocol_malformed"), "{out}");
        assert!(out.contains("\"live_trading_authorized\":false"), "{out}");
    }
}
