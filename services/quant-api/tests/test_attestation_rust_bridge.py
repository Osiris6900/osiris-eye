"""Rust attestation-verifier runtime wiring: digest-pinned, fail closed.

The integration gate's four HMAC attestations were verified in Python
only; the Rust mirror was library-only. These tests pin the bridge
contract (unconfigured / required / disagreement / unavailable) and,
when the real ``attestation-verify`` binary is available via
``OSIRIS_TEST_ATTESTATION_BIN``, the golden + tamper behaviour of the
actual Rust verifier against Python-signed evidence.
"""
import hashlib
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from osiris_api import integration_gate
from osiris_api.attestation_rust_bridge import (
    rust_attestation_status,
    rust_verify_gate_attestations,
)
from osiris_api.main import app

client = TestClient(app)
SECRET = "integration-gate-test-secret-0123456789"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
ACTORS = ["licensor-1", "model-approver", "risk-approver"]


@pytest.fixture(autouse=True)
def gate_env(monkeypatch):
    monkeypatch.setenv("OSIRIS_INTEGRATION_GATE_SECRET", SECRET)
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_SOURCES", "verified-peer")
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_ACTORS", ",".join(ACTORS))
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    for name in ("OSIRIS_RUST_ATTESTATION_BIN",
                 "OSIRIS_RUST_ATTESTATION_SHA256",
                 "OSIRIS_RUST_ATTESTATION_REQUIRED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(integration_gate, "_server_now", lambda: NOW)
    integration_gate._seen_signatures.clear()


def _att(role, actor, subject, artifact):
    att = {"role": role, "actor": actor, "subject": subject,
           "artifact_sha256": artifact,
           "issued_at": (NOW - timedelta(seconds=10)).isoformat(),
           "expires_at": (NOW + timedelta(seconds=240)).isoformat()}
    att["signature"] = integration_gate.attestation_signature(SECRET, att)
    return att


def valid_request():
    event, avail = NOW - timedelta(seconds=2), NOW - timedelta(seconds=1)
    return {
        "observation": {
            "source": "verified-peer", "instrument": "BTC-USD",
            "event_time": event.isoformat(), "available_at": avail.isoformat(),
            "price": 100.0,
            "evidence": _att("observation", "verified-peer", "verified-peer",
                             integration_gate.observation_artifact_hash(
                                 "verified-peer", "BTC-USD", event, avail,
                                 100.0)),
            "license_evidence": _att("license", "licensor-1",
                                     "verified-peer", "a" * 64),
        },
        "intent": {
            "model_id": "research-v1", "instrument": "BTC-USD",
            "quantity": 2.0, "max_notional": 300.0,
            "model_evidence": _att("model_approval", "model-approver",
                                   "research-v1", "b" * 64),
        },
        "risk_evidence": _att("risk_approval", "risk-approver", "research-v1",
                              integration_gate.intent_artifact_hash(
                                  "research-v1", "BTC-USD", 2.0, 300.0)),
        "as_of": NOW.isoformat(), "max_age_seconds": 30,
        "kill_switch": False,
    }


def post(payload):
    response = client.post("/platform/integration/paper-gate", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _fake_verifier(tmp_path, verdict, code=0):
    script = tmp_path / "attestation-verify"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stdin.read()\n"
        f"print(json.dumps({verdict!r}))\n"
        f"sys.exit({code})\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _configure(monkeypatch, script, sha=None):
    monkeypatch.setenv("OSIRIS_RUST_ATTESTATION_BIN", str(script))
    monkeypatch.setenv(
        "OSIRIS_RUST_ATTESTATION_SHA256",
        sha or hashlib.sha256(script.read_bytes()).hexdigest())


_AGREE = {"schema": "osiris.attestation-verify.v1", "verified": True,
          "reasons": [], "live_trading_authorized": False}
_DISAGREE = {"schema": "osiris.attestation-verify.v1", "verified": False,
             "reasons": ["observation_artifact_hash_mismatch"],
             "live_trading_authorized": False}


def test_unconfigured_is_python_only_and_reported_honestly():
    result = post(valid_request())
    assert result["paper_intent_allowed"] is True
    assert result["rust_attestation_verifier"] == {
        "configured": False, "required": False, "mode": "python_only",
        "live_trading_authorized": False}
    assert result["live_trading_authorized"] is False


def test_required_but_unconfigured_fails_closed(monkeypatch):
    monkeypatch.setenv("OSIRIS_RUST_ATTESTATION_REQUIRED", "1")
    result = post(valid_request())
    assert result["paper_intent_allowed"] is False
    assert result["reasons"] == ["rust_attestation_verifier_unavailable"]
    # The blocked attempt must not burn the single-use evidence: once
    # the requirement is lifted the same payload still passes.
    monkeypatch.delenv("OSIRIS_RUST_ATTESTATION_REQUIRED")
    assert post(valid_request())["paper_intent_allowed"] is True


def test_agreeing_rust_verdict_allows(monkeypatch, tmp_path):
    _configure(monkeypatch, _fake_verifier(tmp_path, _AGREE))
    result = post(valid_request())
    assert result["paper_intent_allowed"] is True
    assert result["rust_attestation_verifier"]["mode"] == "rust_and_python"


def test_rust_disagreement_blocks_and_preserves_evidence(monkeypatch,
                                                           tmp_path):
    _configure(monkeypatch, _fake_verifier(tmp_path, _DISAGREE, code=2))
    result = post(valid_request())
    assert result["paper_intent_allowed"] is False
    assert result["reasons"] == ["rust_attestation_disagreement",
                                 "observation_artifact_hash_mismatch"]
    # Disagreement happens before the single-use claim.
    _configure(monkeypatch, _fake_verifier(tmp_path, _AGREE))
    assert post(valid_request())["paper_intent_allowed"] is True


def test_digest_mismatch_and_malformed_verdict_fail_closed(monkeypatch,
                                                            tmp_path):
    script = _fake_verifier(tmp_path, _AGREE)
    _configure(monkeypatch, script, sha="0" * 64)
    result = post(valid_request())
    assert result["paper_intent_allowed"] is False
    assert result["reasons"] == ["rust_attestation_verifier_unavailable"]

    integration_gate._seen_signatures.clear()
    _configure(monkeypatch, _fake_verifier(
        tmp_path, {"schema": "wrong", "verified": True, "reasons": [],
                   "live_trading_authorized": False}))
    result = post(valid_request())
    assert result["paper_intent_allowed"] is False
    assert result["reasons"] == ["rust_attestation_verifier_unavailable"]


def test_bridge_rejects_separator_bearing_fields(monkeypatch, tmp_path):
    _configure(monkeypatch, _fake_verifier(tmp_path, _AGREE))
    payload = {"now_us": 0, "observation_artifact": {
        "source": "a\tb", "instrument": "BTC-USD", "event_us": 0,
        "available_us": 0, "price": 100.0},
        "intent_artifact": {"model_id": "m", "instrument": "BTC-USD",
                            "quantity": 1.0, "max_notional": 2.0},
        "attestations": []}
    ok, reason, _ = rust_verify_gate_attestations(payload)
    assert (ok, reason) == (False, "rust_attestation_verifier_unavailable")
    assert rust_attestation_status()["configured"] is True


@pytest.mark.skipif(
    not os.getenv("OSIRIS_TEST_ATTESTATION_BIN"),
    reason="real attestation-verify binary not provided")
def test_real_rust_binary_golden_and_tamper(monkeypatch):
    binary = Path(os.environ["OSIRIS_TEST_ATTESTATION_BIN"])
    _configure(monkeypatch, binary)
    # Golden: Python-signed evidence verifies in Rust.
    assert post(valid_request())["paper_intent_allowed"] is True

    # Tamper at the bridge: price/quantity doctored after signing.
    # Rust recomputes both artifact hashes itself, so it disagrees
    # even though the presented attestations are untouched.
    request = valid_request()
    obs, intent = request["observation"], request["intent"]

    def bridge_payload(price, quantity):
        def entry(role, subject, kind, att, trusted):
            return {"expected_role": role, "expected_subject": subject,
                    "artifact_kind": kind, "trusted": trusted,
                    "attestation": {
                        "role": att["role"], "actor": att["actor"],
                        "subject": att["subject"],
                        "artifact_sha256": att["artifact_sha256"],
                        "issued_us": integration_gate._epoch_us(
                            datetime.fromisoformat(att["issued_at"])),
                        "expires_us": integration_gate._epoch_us(
                            datetime.fromisoformat(att["expires_at"])),
                        "signature": att["signature"]}}
        return {
            "now_us": integration_gate._epoch_us(NOW),
            "observation_artifact": {
                "source": obs["source"], "instrument": obs["instrument"],
                "event_us": integration_gate._epoch_us(
                    datetime.fromisoformat(obs["event_time"])),
                "available_us": integration_gate._epoch_us(
                    datetime.fromisoformat(obs["available_at"])),
                "price": price},
            "intent_artifact": {
                "model_id": intent["model_id"],
                "instrument": intent["instrument"], "quantity": quantity,
                "max_notional": intent["max_notional"]},
            "attestations": [
                entry("observation", obs["source"], "observation",
                      obs["evidence"], [obs["source"]]),
                entry("license", obs["source"], "none",
                      obs["license_evidence"], ACTORS),
                entry("model_approval", intent["model_id"], "none",
                      intent["model_evidence"], ACTORS),
                entry("risk_approval", intent["model_id"], "intent",
                      request["risk_evidence"], ACTORS),
            ]}

    ok, reason, reasons = rust_verify_gate_attestations(
        bridge_payload(100.0, 2.0))
    assert (ok, reason, reasons) == (True, "rust_attestation_verified", [])
    ok, reason, reasons = rust_verify_gate_attestations(
        bridge_payload(101.0, 2.0))
    assert not ok and reason == "rust_attestation_disagreement"
    assert reasons == ["observation_artifact_hash_mismatch"]
    ok, reason, reasons = rust_verify_gate_attestations(
        bridge_payload(100.0, 3.0))
    assert not ok and reasons == ["risk_approval_artifact_hash_mismatch"]
