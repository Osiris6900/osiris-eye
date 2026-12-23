//! End-to-end protocol test for the kill-switch-eval binary the
//! Python bridge invokes: flags on argv, raw env bytes on stdin, one
//! JSON verdict on stdout, malformed argv exits 2 with no verdict.

use std::io::Write;
use std::process::{Command, Stdio};

fn run(args: &[&str], stdin: &[u8]) -> (i32, String) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_kill-switch-eval"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("spawn kill-switch-eval");
    // Malformed argv exits 2 before reading stdin, so the write can
    // race the child's exit and fail with BrokenPipe. That is the
    // expected fail-closed path, not a test failure; any other write
    // error still panics. (Reproduced flake on main: this test failed
    // with BrokenPipe, then passed unchanged on retry.)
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
fn unset_value_approval_engaged_execution_clear() {
    let (code, out) = run(
        &["--env-present", "0", "--persisted", "0", "--caller", "false"],
        b"",
    );
    assert_eq!(code, 0);
    assert!(out.contains("\"schema\":\"osiris.kill-switch-eval.v1\""), "{out}");
    assert!(out.contains("\"approval_engaged\":true"), "{out}");
    assert!(out.contains("\"execution_engaged\":false"), "{out}");
    assert!(out.contains("\"effective_execution_kill\":false"), "{out}");
    assert!(out.contains("\"live_trading_authorized\":false"), "{out}");
}

#[test]
fn explicit_engage_and_garbage_halt_execution() {
    for value in [&b"engaged"[..], b"garbage", b"\xff\xfe"] {
        let (code, out) = run(
            &["--env-present", "1", "--persisted", "0", "--caller", "false"],
            value,
        );
        assert_eq!(code, 0);
        assert!(out.contains("\"execution_engaged\":true"), "{out}");
        assert!(out.contains("\"effective_execution_kill\":true"), "{out}");
    }
}

#[test]
fn disengage_word_cannot_override_persisted_or_caller() {
    let (code, out) = run(
        &["--env-present", "1", "--persisted", "1", "--caller", "false"],
        b"off",
    );
    assert_eq!(code, 0);
    assert!(out.contains("\"approval_engaged\":false"), "{out}");
    assert!(out.contains("\"effective_execution_kill\":true"), "{out}");
    let (code, out) = run(
        &["--env-present", "1", "--persisted", "0", "--caller", "absent"],
        b"off",
    );
    assert_eq!(code, 0);
    assert!(out.contains("\"effective_execution_kill\":true"), "{out}");
}

#[test]
fn malformed_argv_exits_2_without_verdict() {
    for args in [
        &[][..],
        &["--env-present", "yes"][..],
        &["--bogus", "1"][..],
        &["--env-present"][..],
    ] {
        let (code, out) = run(args, b"off");
        assert_eq!(code, 2, "{args:?}");
        assert!(!out.contains("approval_engaged"), "{out}");
    }
}
