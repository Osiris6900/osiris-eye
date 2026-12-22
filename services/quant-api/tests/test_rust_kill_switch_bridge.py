"""Rust kill-switch trust boundary: conformance + fail-closed bridge.

The shared vectors in tests/kill_switch_conformance.csv are asserted
here against the Python readings and in crates/risk-kernel against the
Rust mirror; a semantic change must update both together. Bridge tests
use fake evaluator binaries so the Python suite needs no cargo: the
real binary is exercised by the Rust integration test.
"""
import hashlib
import json
import stat
from pathlib import Path

import pytest

from osiris_api.paper_kill_switch import (
    effective_paper_kill_switch,
    paper_kill_switch_engaged,
    paper_kill_switch_explicitly_engaged,
)
from osiris_api.rust_kill_switch import rust_kill_switch_status

_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "s": " ", "\\": "\\"}


def _decode(field: str) -> str:
    out, index = [], 0
    while index < len(field):
        if field[index] == "\\":
            out.append(_ESCAPES[field[index + 1]])
            index += 2
        else:
            out.append(field[index])
            index += 1
    return "".join(out)


@pytest.fixture(autouse=True)
def _no_rust_binary(monkeypatch):
    for name in ("OSIRIS_RUST_KILL_SWITCH_BIN",
                 "OSIRIS_RUST_KILL_SWITCH_SHA256",
                 "OSIRIS_RUST_KILL_SWITCH_REQUIRED"):
        monkeypatch.delenv(name, raising=False)


def test_shared_python_rust_kill_switch_vectors(monkeypatch):
    fixture = (Path(__file__).resolve().parents[3]
               / "tests" / "kill_switch_conformance.csv")
    cases = 0
    for line in fixture.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        present, value, approval, execution = line.split("|")
        if present == "1":
            monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", _decode(value))
        else:
            monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
        assert paper_kill_switch_engaged() is (approval == "1"), line
        assert paper_kill_switch_explicitly_engaged() is (execution == "1"), line
        cases += 1
    assert cases >= 25


def test_unconfigured_status_is_honest_python_only():
    status = rust_kill_switch_status()
    assert status == {"configured": False, "required": False,
                      "mode": "python_only",
                      "live_trading_authorized": False}


def test_required_but_missing_binary_engages_both_readings(monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    monkeypatch.setenv("OSIRIS_RUST_KILL_SWITCH_REQUIRED", "1")
    assert paper_kill_switch_engaged() is True
    assert paper_kill_switch_explicitly_engaged() is True
    assert effective_paper_kill_switch(persisted=False) is True


def _install_fake_binary(monkeypatch, tmp_path, body: str) -> None:
    binary = tmp_path / "kill-switch-eval"
    binary.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("OSIRIS_RUST_KILL_SWITCH_BIN", str(binary))
    monkeypatch.setenv(
        "OSIRIS_RUST_KILL_SWITCH_SHA256",
        hashlib.sha256(binary.read_bytes()).hexdigest())


def _verdict_body(approval, execution, effective, **extra):
    verdict = {"schema": "osiris.kill-switch-eval.v1",
               "approval_engaged": approval,
               "execution_engaged": execution,
               "effective_execution_kill": effective,
               "live_trading_authorized": False, **extra}
    return f"import sys; sys.stdin.buffer.read(); print({json.dumps(verdict)!r})\n"


def test_agreeing_rust_verdict_preserves_readings(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    _install_fake_binary(monkeypatch, tmp_path,
                         _verdict_body(False, False, False))
    assert paper_kill_switch_engaged() is False
    assert paper_kill_switch_explicitly_engaged() is False
    assert effective_paper_kill_switch(persisted=False) is False
    assert rust_kill_switch_status()["mode"] == "rust_and_python"


def test_disagreeing_rust_verdict_engages(monkeypatch, tmp_path):
    # Python reads "engaged"; a verdict claiming disengaged is a
    # boundary failure, never a pass.
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "engaged")
    _install_fake_binary(monkeypatch, tmp_path,
                         _verdict_body(False, False, False))
    assert paper_kill_switch_engaged() is True
    assert paper_kill_switch_explicitly_engaged() is True
    assert effective_paper_kill_switch(persisted=False) is True


def test_inconsistent_verdict_is_tamper_and_engages(monkeypatch, tmp_path):
    # execution_engaged without approval_engaged contradicts the rules.
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    _install_fake_binary(monkeypatch, tmp_path,
                         _verdict_body(False, True, True))
    assert paper_kill_switch_engaged() is True
    assert effective_paper_kill_switch(persisted=False) is True


def test_live_authorizing_verdict_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    _install_fake_binary(
        monkeypatch, tmp_path,
        _verdict_body(False, False, False, live_trading_authorized=True))
    assert paper_kill_switch_engaged() is True


@pytest.mark.parametrize("body", [
    "print('not json')\n",
    "import sys; sys.exit(2)\n",
    "print('x' * 5000)\n",
])
def test_broken_binary_engages(monkeypatch, tmp_path, body):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    _install_fake_binary(monkeypatch, tmp_path, body)
    assert paper_kill_switch_engaged() is True
    assert paper_kill_switch_explicitly_engaged() is True


def test_digest_mismatch_engages(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    _install_fake_binary(monkeypatch, tmp_path,
                         _verdict_body(False, False, False))
    monkeypatch.setenv("OSIRIS_RUST_KILL_SWITCH_SHA256", "0" * 64)
    assert paper_kill_switch_engaged() is True


def test_effective_composition_caller_never_disengages(monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    assert effective_paper_kill_switch(persisted=True) is True
    assert effective_paper_kill_switch(
        persisted=False, caller_kill_claim=True) is True
    assert effective_paper_kill_switch(
        persisted=False, caller_kill_claim=None) is True
    assert effective_paper_kill_switch(
        persisted=False, caller_kill_claim="off") is True
    assert effective_paper_kill_switch(persisted=False) is False
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "engaged")
    assert effective_paper_kill_switch(
        persisted=False, caller_kill_claim=False) is True
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    assert effective_paper_kill_switch(persisted=False) is False
    assert effective_paper_kill_switch(persisted=True) is True
