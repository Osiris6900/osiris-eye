"""R5F: paper-signal kill switch + metadata-bound observation digest.

Paper-only, fail-closed: a valid HMAC is still rejected while the
server-side kill switch (shared with the integration gate) is engaged,
callers cannot disengage it, and the v3 observation/intent artifact
digests bind instrument/source/timestamps (pre-v3 unbound digests and
missing instrument are rejected, no legacy fallback).
"""
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api import integration_gate
from osiris_api.main import app as main_app
from osiris_api.paper_integration import (
    PaperSignalRequest, router as paper_router, sign_paper_signal)

SECRET = "test-secret-0123456789"
GATE_SECRET = "gate-secret-0123456789"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
VECTORS = json.loads(
    (Path(__file__).parents[3] / "tests" / "contracts"
     / "observation_artifact_v3.json").read_text(encoding="utf-8"))


def _signed_payload(**overrides):
    fields = {"peer_id": "peer-a", "instrument": "BTC-USD",
              "observed_at": int(time.time()), "price": 100.0,
              "signal": 0.8, "quantity": 1.0,
              "current_position_notional": 0.0, "daily_pnl": 0.0}
    fields.update(overrides)
    payload = {"schema": "osiris.paper-signal.v2", **fields}
    wire = PaperSignalRequest(**payload, signature="0" * 64)
    payload["signature"] = sign_paper_signal(SECRET, wire)
    return payload


def _paper_client(monkeypatch, kill=None):
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", SECRET)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    if kill is None:
        monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    else:
        monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", kill)
    app = FastAPI()
    app.include_router(paper_router)
    return TestClient(app)


@pytest.mark.parametrize("kill", [None, "engaged", "true", "1", "yes", ""])
def test_kill_switch_default_engaged_rejects_valid_hmac(monkeypatch, kill):
    client = _paper_client(monkeypatch, kill)
    response = client.post("/integration/paper-signal",
                           json=_signed_payload())
    body = response.json()
    assert response.status_code == 200
    assert body["approved"] is False
    assert body["reason"] == "kill_switch_active"
    assert body["live_trading_authorized"] is False


def test_caller_cannot_disengage_kill_switch(monkeypatch):
    client = _paper_client(monkeypatch)  # server switch engaged (unset)
    for extra in ({"kill_switch": False}, {"kill_switch_active": False},
                  {"paper_kill_switch": "disengaged"},
                  {"live_trading_authorized": True}):
        response = client.post(
            "/integration/paper-signal",
            json={**_signed_payload(), **extra})
        # Unknown caller fields are rejected outright, never honored.
        assert response.status_code == 422, extra


def test_kill_switch_rejection_does_not_burn_single_use(monkeypatch):
    payload = _signed_payload()
    engaged = _paper_client(monkeypatch)
    assert engaged.post("/integration/paper-signal",
                        json=payload).json()["reason"] == "kill_switch_active"
    disengaged = _paper_client(monkeypatch, "disengaged")
    ok = disengaged.post("/integration/paper-signal", json=payload)
    assert ok.json()["approved"] is True
    replay = disengaged.post("/integration/paper-signal", json=payload)
    assert replay.json()["reason"] == "observation_replayed"


def test_trust_unconfigured_still_fail_closed(monkeypatch):
    monkeypatch.delenv("OSIRIS_OBSERVATION_HMAC_KEY", raising=False)
    monkeypatch.delenv("OSIRIS_TRUSTED_PEERS", raising=False)
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    app = FastAPI()
    app.include_router(paper_router)
    body = TestClient(app).post(
        "/integration/paper-signal", json=_signed_payload()).json()
    assert body["approved"] is False
    assert body["reason"] == "trust_not_configured"


# --- metadata-bound observation / intent digests (v3) ---

def _dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_golden_vectors_match_canonical_and_digest():
    assert VECTORS["schema"] == "osiris.observation.v3"
    for vector in VECTORS["observation_vectors"]:
        f = vector["fields"]
        assert integration_gate.observation_artifact_message(
            f["source"], f["instrument"], _dt(f["event_time"]),
            _dt(f["available_at"]), f["price"]) == vector["canonical_message"]
        assert integration_gate.observation_artifact_hash(
            f["source"], f["instrument"], _dt(f["event_time"]),
            _dt(f["available_at"]), f["price"]) == vector["sha256"]
    for vector in VECTORS["intent_vectors"]:
        f = vector["fields"]
        assert integration_gate.intent_artifact_message(
            f["model_id"], f["instrument"], f["quantity"],
            f["max_notional"]) == vector["canonical_message"]
        assert integration_gate.intent_artifact_hash(
            f["model_id"], f["instrument"], f["quantity"],
            f["max_notional"]) == vector["sha256"]


def test_digest_changes_with_every_metadata_field():
    event, avail = NOW - timedelta(seconds=2), NOW - timedelta(seconds=1)
    base = integration_gate.observation_artifact_hash(
        "verified-peer", "BTC-USD", event, avail, 100.0)
    variants = [
        ("other-peer", "BTC-USD", event, avail, 100.0),          # source
        ("verified-peer", "ETH-USD", event, avail, 100.0),       # instrument
        ("verified-peer", "BTC-USD", event + timedelta(seconds=1),
         avail, 100.0),                                          # event_time
        ("verified-peer", "BTC-USD", event,
         avail + timedelta(seconds=1), 100.0),                   # available_at
        ("verified-peer", "BTC-USD", event, avail, 100.00000001),  # price
    ]
    for args in variants:
        assert integration_gate.observation_artifact_hash(*args) != base
    intent = integration_gate.intent_artifact_hash(
        "research-v1", "BTC-USD", 2.0, 300.0)
    assert integration_gate.intent_artifact_hash(
        "research-v1", "ETH-USD", 2.0, 300.0) != intent


def _att(role, actor, subject, artifact):
    att = {"role": role, "actor": actor, "subject": subject,
           "artifact_sha256": artifact,
           "issued_at": (NOW - timedelta(seconds=10)).isoformat(),
           "expires_at": (NOW + timedelta(seconds=240)).isoformat()}
    att["signature"] = integration_gate.attestation_signature(GATE_SECRET, att)
    return att


def _gate_request(obs_artifact=None, intent_artifact=None,
                  obs_instrument="BTC-USD", intent_instrument="BTC-USD"):
    event, avail = NOW - timedelta(seconds=2), NOW - timedelta(seconds=1)
    if obs_artifact is None:
        obs_artifact = integration_gate.observation_artifact_hash(
            "verified-peer", obs_instrument, event, avail, 100.0)
    if intent_artifact is None:
        intent_artifact = integration_gate.intent_artifact_hash(
            "research-v1", intent_instrument, 2.0, 300.0)
    return {
        "observation": {
            "source": "verified-peer", "instrument": obs_instrument,
            "event_time": event.isoformat(),
            "available_at": avail.isoformat(), "price": 100.0,
            "evidence": _att("observation", "verified-peer",
                             "verified-peer", obs_artifact),
            "license_evidence": _att("license", "licensor-1",
                                     "verified-peer", "a" * 64)},
        "intent": {
            "model_id": "research-v1", "instrument": intent_instrument,
            "quantity": 2.0, "max_notional": 300.0,
            "model_evidence": _att("model_approval", "model-approver",
                                   "research-v1", "b" * 64)},
        "risk_evidence": _att("risk_approval", "risk-approver",
                              "research-v1", intent_artifact),
        "as_of": NOW.isoformat(), "max_age_seconds": 30,
        "kill_switch": False}


@pytest.fixture()
def gate_env(monkeypatch):
    monkeypatch.setenv("OSIRIS_INTEGRATION_GATE_SECRET", GATE_SECRET)
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_SOURCES", "verified-peer")
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_ACTORS",
                       "licensor-1,model-approver,risk-approver")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    monkeypatch.setattr(integration_gate, "_server_now", lambda: NOW)
    integration_gate._seen_signatures.clear()
    return TestClient(main_app)


def _post_gate(client, payload):
    response = client.post("/platform/integration/paper-gate", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_gate_allows_only_metadata_bound_evidence(gate_env):
    result = _post_gate(gate_env, _gate_request())
    assert result["paper_intent_allowed"] is True, result
    assert result["instrument"] == "BTC-USD"
    assert result["live_trading_authorized"] is False


def test_pre_v3_unbound_digest_rejected(gate_env):
    event, avail = NOW - timedelta(seconds=2), NOW - timedelta(seconds=1)
    # Pre-v3 canonical form: source/timestamps/price, no instrument.
    legacy_obs = hashlib.sha256(
        f"osiris.observation.v2|verified-peer|"
        f"{integration_gate._epoch_us(event)}|"
        f"{integration_gate._epoch_us(avail)}|100.00000000"
        .encode()).hexdigest()
    result = _post_gate(gate_env, _gate_request(obs_artifact=legacy_obs))
    assert result["paper_intent_allowed"] is False
    assert "observation_artifact_hash_mismatch" in result["reasons"]
    legacy_intent = hashlib.sha256(
        b"osiris.paper-intent.v2|research-v1|2.00000000|300.00000000"
    ).hexdigest()
    result = _post_gate(gate_env,
                        _gate_request(intent_artifact=legacy_intent))
    assert result["paper_intent_allowed"] is False
    assert "risk_approval_artifact_hash_mismatch" in result["reasons"]


def test_cross_instrument_replay_and_mismatch_rejected(gate_env):
    # Evidence bound to BTC-USD presented for an ETH-USD observation.
    btc = integration_gate.observation_artifact_hash(
        "verified-peer", "BTC-USD", NOW - timedelta(seconds=2),
        NOW - timedelta(seconds=1), 100.0)
    result = _post_gate(gate_env, _gate_request(
        obs_artifact=btc, obs_instrument="ETH-USD",
        intent_instrument="ETH-USD"))
    assert result["paper_intent_allowed"] is False
    assert "observation_artifact_hash_mismatch" in result["reasons"]
    # Observation/intent instrument mismatch blocks even with valid digests.
    result = _post_gate(gate_env, _gate_request(
        intent_instrument="ETH-USD"))
    assert result["paper_intent_allowed"] is False
    assert "instrument_mismatch" in result["reasons"]


def test_missing_or_separator_instrument_rejected(gate_env):
    payload = _gate_request()
    del payload["observation"]["instrument"]
    assert gate_env.post("/platform/integration/paper-gate",
                         json=payload).status_code == 422
    # Dummy artifacts: the hash helpers themselves now reject
    # separator instruments; parse must 422 before any artifact check.
    payload = _gate_request(obs_artifact="c" * 64,
                            intent_artifact="d" * 64,
                            obs_instrument="BTC|USD",
                            intent_instrument="BTC|USD")
    assert gate_env.post("/platform/integration/paper-gate",
                         json=payload).status_code == 422
