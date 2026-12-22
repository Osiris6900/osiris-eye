"""Rust trust-boundary runtime wiring: digest-pinned verifier, fail closed."""
import hashlib
import json
import os
import stat
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_integration import PaperSignalRequest, sign_paper_signal
from osiris_api.rust_trust_boundary import rust_verify_paper_signal, rust_verifier_status

SECRET = "hidden-b-rust-secret-0123456789"


def _fake_verifier(tmp_path, verdict, code=0):
    script = tmp_path / "paper-signal-verify"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stdin.read()\n"
        f"print(json.dumps({verdict!r}))\n"
        f"sys.exit({code})\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _configure(monkeypatch, script, sha=None):
    monkeypatch.setenv("OSIRIS_RUST_VERIFIER_BIN", str(script))
    monkeypatch.setenv(
        "OSIRIS_RUST_VERIFIER_SHA256",
        sha or hashlib.sha256(script.read_bytes()).hexdigest())
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", SECRET)


def test_unconfigured_is_python_only_unless_required(monkeypatch):
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_SHA256", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_REQUIRED", raising=False)
    assert rust_verifier_status()["mode"] == "python_only"
    assert rust_verify_paper_signal({}, now=0) == (
        True, "rust_verifier_not_configured")
    monkeypatch.setenv("OSIRIS_RUST_VERIFIER_REQUIRED", "1")
    assert rust_verify_paper_signal({}, now=0) == (
        False, "rust_verifier_unavailable")


def test_agreeing_verdict_passes_and_disagreement_fails(tmp_path, monkeypatch):
    ok = {"schema": "osiris.paper-signal-verify.v1", "verified": True,
          "fresh": True, "reason": "ok", "live_trading_authorized": False}
    _configure(monkeypatch, _fake_verifier(tmp_path, ok))
    assert rust_verify_paper_signal({"x": 1}, now=0) == (True, "rust_verified")

    bad = {**ok, "verified": False, "reason": "invalid_observation_signature"}
    _configure(monkeypatch, _fake_verifier(tmp_path, bad, code=2))
    assert rust_verify_paper_signal({"x": 1}, now=0) == (
        False, "rust_verifier_disagreement")


def test_digest_mismatch_and_malformed_verdict_fail_closed(tmp_path, monkeypatch):
    ok = {"schema": "osiris.paper-signal-verify.v1", "verified": True,
          "fresh": True, "reason": "ok", "live_trading_authorized": False}
    script = _fake_verifier(tmp_path, ok)
    _configure(monkeypatch, script, sha="0" * 64)
    assert rust_verify_paper_signal({}, now=0)[0] is False
    _configure(monkeypatch, _fake_verifier(tmp_path, {"verified": True}))
    assert rust_verify_paper_signal({}, now=0) == (
        False, "rust_verifier_unavailable")


def _signed_payload():
    request = PaperSignalRequest(
        schema="osiris.paper-signal.v2", peer_id="peer-1", instrument="BTC",
        observed_at=int(time.time()), price=100.0, signal=0.5, quantity=1.0,
        signature="0" * 64)
    payload = request.model_dump(by_alias=True)
    payload["signature"] = sign_paper_signal(SECRET, request)
    return payload


def test_endpoint_required_mode_rejects_without_rust(monkeypatch):
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", SECRET)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-1")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    monkeypatch.setenv("OSIRIS_RUST_VERIFIER_REQUIRED", "1")
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_VERIFIER_SHA256", raising=False)
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/integration/paper-signal", json=_signed_payload())
    assert response.status_code == 200
    body = response.json()
    assert body["approved"] is False
    assert body["reason"] == "rust_verifier_unavailable"
    assert body["live_trading_authorized"] is False
