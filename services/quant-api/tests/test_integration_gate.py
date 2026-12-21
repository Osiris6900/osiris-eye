"""API contract tests: signed evidence -> PIT research -> risk -> paper gate.

R3: approvals are HMAC attestations from trusted actors, not self-asserted
booleans (see docs/INTEGRATION_GATE_EVIDENCE.md). These tests sign with a
test-only secret configured via env; freshness is anchored to a patched
server clock.
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from osiris_api import integration_gate
from osiris_api.main import app

client = TestClient(app)
SECRET = "test-gate-secret-at-least-16"
NOW = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def gate_env(monkeypatch):
    monkeypatch.setenv("OSIRIS_INTEGRATION_GATE_SECRET", SECRET)
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_SOURCES", "verified-peer")
    monkeypatch.setenv("OSIRIS_INTEGRATION_TRUSTED_ACTORS",
                       "licensor-1,model-approver,risk-approver")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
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
            "event_time": event.isoformat(),
            "available_at": avail.isoformat(),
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
        "as_of": NOW.isoformat(), "max_age_seconds": 30, "kill_switch": False,
    }


def post(payload):
    response = client.post("/platform/integration/paper-gate", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def test_verified_research_risk_pipeline_is_paper_only():
    result = post(valid_request())
    assert result["paper_intent_allowed"] is True
    assert result["live_execution_enabled"] is False
    assert result["live_trading_authorized"] is False
    assert result["order_submitted"] is False


@pytest.mark.parametrize("path,reason", [
    (("observation", "evidence"), "untrusted_observation"),
    (("observation", "license_evidence"), "data_not_licensed"),
    (("intent", "model_evidence"), "model_not_approved"),
    (("risk_evidence",), "risk_not_approved"),
])
def test_missing_evidence_fails_closed(path, reason):
    payload = valid_request()
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = None
    result = post(payload)
    assert reason in result["reasons"]
    assert result["paper_intent_allowed"] is False


def test_self_asserted_booleans_no_longer_grant():
    payload = valid_request()
    payload["observation"]["signature_verified"] = True
    payload["observation"]["authorized_source"] = True
    payload["observation"]["license_authorized"] = True
    payload["observation"]["evidence"] = None
    payload["observation"]["license_evidence"] = None
    payload["intent"]["approved_for_paper"] = True
    payload["intent"]["model_evidence"] = None
    payload["risk_approved"] = True
    payload["risk_evidence"] = None
    result = post(payload)
    assert result["paper_intent_allowed"] is False
    assert {"untrusted_observation", "data_not_licensed",
            "model_not_approved", "risk_not_approved"} <= set(result["reasons"])


def test_stale_data_and_future_data_fail_closed():
    payload = valid_request()
    payload["observation"]["available_at"] = "2026-11-08T11:00:00+00:00"
    assert "stale_observation" in post(payload)["reasons"]
    payload = valid_request()
    payload["observation"]["available_at"] = "2026-11-08T12:01:00+00:00"
    assert "point_in_time_violation" in post(payload)["reasons"]


def test_caller_kill_switch_engages():
    payload = valid_request()
    payload["kill_switch"] = True
    result = post(payload)
    assert "kill_switch_active" in result["reasons"]
    assert result["paper_intent_allowed"] is False


def test_server_kill_switch_default_engaged(monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH")
    result = post(valid_request())  # caller kill_switch=False cannot disengage
    assert "kill_switch_active" in result["reasons"]
    assert result["paper_intent_allowed"] is False


def test_notional_breach_blocks():
    payload = valid_request()
    payload["intent"]["max_notional"] = 10
    # Risk evidence no longer binds to the tampered intent either.
    result = post(payload)
    assert "notional_limit" in result["reasons"]
    assert result["paper_intent_allowed"] is False


def test_bad_quantity_rejected():
    payload = valid_request()
    payload["intent"]["quantity"] = -1
    assert client.post("/platform/integration/paper-gate",
                       json=payload).status_code == 422
