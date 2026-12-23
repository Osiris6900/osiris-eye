"""Rust risk-primitives bridge: digest-pin + REQUIRED fail-closed.

Fake verifier binaries exercise the Python bridge so the suite needs
no cargo; the real binary is covered by the Rust integration test
(crates/risk-kernel/tests/risk_primitives_binary.rs) and the registry
drift guard in test_deployment_rust_pinning.py. Paper-only:
live_trading_authorized is always False.
"""
import hashlib
import json
import stat

import pytest

from osiris_api.rust_risk_primitives import (
    MODES,
    rust_risk_primitives_status,
    rust_risk_primitives_verify,
)

_ENVS = ("OSIRIS_RUST_RISK_PRIMITIVES_BIN",
         "OSIRIS_RUST_RISK_PRIMITIVES_SHA256",
         "OSIRIS_RUST_RISK_PRIMITIVES_REQUIRED")


@pytest.fixture(autouse=True)
def _no_rust_binary(monkeypatch):
    for name in _ENVS:
        monkeypatch.delenv(name, raising=False)


def _install_fake_binary(monkeypatch, tmp_path, body: str) -> None:
    binary = tmp_path / "risk-primitives-verify"
    binary.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv(_ENVS[0], str(binary))
    monkeypatch.setenv(
        _ENVS[1], hashlib.sha256(binary.read_bytes()).hexdigest())


# Echoes the requested mode back in a well-formed verdict; ok only
# when the last field is "pass", mirroring exit 0/2 agreement.
_ECHO_BODY = """
import json, sys
line = sys.stdin.read().splitlines()[0]
parts = line.split("\\t")
ok = parts[-1] == "pass"
print(json.dumps({"schema": "osiris.risk-primitives.v1",
                  "mode": parts[1], "ok": ok, "paper_only": True,
                  "live_trading_authorized": False}))
sys.exit(0 if ok else 2)
"""


def test_unconfigured_status_is_honest_python_only():
    assert rust_risk_primitives_status() == {
        "configured": False, "required": False, "mode": "python_only",
        "live_trading_authorized": False}
    assert rust_risk_primitives_verify("clock", ["10", "250"]) == (
        "not_configured", None)


def test_required_but_missing_binary_fails_closed(monkeypatch):
    monkeypatch.setenv(_ENVS[2], "1")
    assert rust_risk_primitives_status()["required"] is True
    assert rust_risk_primitives_verify("clock", ["10", "250"]) == (
        "unavailable", None)


def test_partial_configuration_is_not_configured(monkeypatch, tmp_path):
    monkeypatch.setenv(_ENVS[0], str(tmp_path / "risk-primitives-verify"))
    monkeypatch.setenv(_ENVS[2], "1")
    assert rust_risk_primitives_verify("clock", ["10", "250"]) == (
        "unavailable", None)


def test_digest_pinned_verdict_pass_and_rejection(monkeypatch, tmp_path):
    _install_fake_binary(monkeypatch, tmp_path, _ECHO_BODY)
    assert rust_risk_primitives_status()["mode"] == "rust_and_python"
    status, verdict = rust_risk_primitives_verify("clock", ["10", "pass"])
    assert status == "ok" and verdict["ok"] is True
    assert verdict["live_trading_authorized"] is False
    # A rejection verdict is a successful bridge call; caller honours ok.
    status, verdict = rust_risk_primitives_verify("clock", ["500", "fail"])
    assert status == "ok" and verdict["ok"] is False


def test_digest_mismatch_fails_closed(monkeypatch, tmp_path):
    _install_fake_binary(monkeypatch, tmp_path, _ECHO_BODY)
    monkeypatch.setenv(_ENVS[1], "b" * 64)
    assert rust_risk_primitives_verify("clock", ["10", "pass"]) == (
        "unavailable", None)
    monkeypatch.setenv(_ENVS[1], "REPLACE_WITH_PINNED_SHA256")
    assert rust_risk_primitives_verify("clock", ["10", "pass"]) == (
        "unavailable", None)


def test_missing_binary_file_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv(_ENVS[0], str(tmp_path / "gone"))
    monkeypatch.setenv(_ENVS[1], "a" * 64)
    assert rust_risk_primitives_verify("clock", ["10", "250"]) == (
        "unavailable", None)


def _verdict_body(**overrides):
    verdict = {"schema": "osiris.risk-primitives.v1", "mode": "clock",
               "ok": True, "paper_only": True,
               "live_trading_authorized": False}
    verdict.update(overrides)
    return f"import json; print(json.dumps({verdict!r}))\n"


@pytest.mark.parametrize("body", [
    # Malformed JSON.
    "print('not json')\n",
    _verdict_body(schema="nope"),
    _verdict_body(mode="deploy"),
    _verdict_body(live_trading_authorized=True),
    _verdict_body(ok=1),
    _verdict_body(paper_only=False),
    # Exit code disagrees with an affirmative verdict.
    _verdict_body() + "import sys; sys.exit(2)\n",
    # Exit code disagrees with a rejection verdict.
    _verdict_body(ok=False),
    # Oversized output.
    "print('x' * 8192)\n",
    # Crash with no verdict.
    "import sys; sys.exit(1)\n",
])
def test_broken_or_tampered_verdict_fails_closed(monkeypatch, tmp_path, body):
    _install_fake_binary(monkeypatch, tmp_path, body)
    assert rust_risk_primitives_verify("clock", ["10", "250"]) == (
        "unavailable", None)


def test_framing_unsafe_input_never_reaches_binary(monkeypatch, tmp_path):
    _install_fake_binary(monkeypatch, tmp_path, _ECHO_BODY)
    for mode, fields in [
            ("nope", ["1"]), ("clock", ["10\t250"]), ("clock", ["10\nx"]),
            ("clock", [""]), ("clock", [10]), ("", ["10"])]:
        assert rust_risk_primitives_verify(mode, fields) == (
            "unavailable", None), (mode, fields)
    # extra_lines only for network-outage, newline-free.
    assert rust_risk_primitives_verify(
        "clock", ["10", "pass"], extra_lines=["peer-a\t1"]) == (
        "unavailable", None)
    assert rust_risk_primitives_verify(
        "network-outage", ["1059", "60000", "pass"],
        extra_lines=["peer-a\t1000\npeer-b"]) == ("unavailable", None)
    status, verdict = rust_risk_primitives_verify(
        "network-outage", ["1059", "60000", "pass"],
        extra_lines=["peer-a\t1000\t5\thealthy"])
    assert status == "ok" and verdict["ok"] is True


def test_modes_match_binary_protocol():
    assert MODES == {
        "session-shape", "network-outage", "var-es", "psi", "tca",
        "amihud", "signals", "transition", "clock", "deploy",
        "compliance", "lineage"}


def test_registry_pins_this_bridge():
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    registry = json.loads(
        (root / "config" / "rust_verifier_bridges.json").read_text(
            encoding="utf-8"))
    assert registry["live_trading_authorized"] is False
    bridge = next(b for b in registry["bridges"]
                  if b["name"] == "risk_primitives")
    assert bridge["binary"] == "risk-primitives-verify"
    assert bridge["bin_env"] == _ENVS[0]
    assert bridge["sha256_env"] == _ENVS[1]
    assert bridge["required_env"] == _ENVS[2]
    assert bridge["cargo_manifest"] == "crates/risk-kernel/Cargo.toml"
    assert bridge["python_module"].endswith("rust_risk_primitives.py")
