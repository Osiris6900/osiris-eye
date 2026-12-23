"""Previously test-only pure gates wired under systems-a RBAC routes.

Also covers the production shared-token middleware exemption: with
``OSIRIS_API_TOKEN`` configured, an analyst role token must reach the
RBAC gate (200), a viewer must get 403 (not a masked shared-token
401), and the shared token alone must not satisfy RBAC.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.point_in_time_provenance import payload_sha256

BASE = "/api/v1/intelligence/systems-a"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-a"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-a"}
SHARED = {"Authorization": "Bearer shared-prod-token-0123456789abcdef"}
ENDPOINTS = ["/feed-quality/evaluate", "/model-release/evaluate",
             "/receipt-replay/evaluate", "/operator-health/evaluate",
             "/paper-convergence/evaluate",
             "/point-in-time-provenance/evaluate"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN",
                       "shared-prod-token-0123456789abcdef")
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-a",
        "analyst": "fixture-analyst-token-a"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_anonymous_and_shared_token_401_in_production(client, endpoint):
    garbage = {"unexpected": True}
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=SHARED).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_existing_systems_a_route_reachable_in_production(client):
    response = client.post(BASE + "/portfolio-optimization", headers=ANALYST,
                           json={"expected_returns": {"A": 0.1},
                                 "returns_history": {"A": [0.01, -0.02, 0.03]}})
    assert response.status_code == 200, response.text
    assert response.json()["live_trading_authorized"] is False


def _feed_payload(**overrides):
    now = datetime.now(timezone.utc)
    payload = {
        "source": "fixture", "instrument": "BTC-USD",
        "event_time": (now - timedelta(seconds=1)).isoformat(),
        "available_time": now.isoformat(), "price": 100.0,
        "entitled": True, "authenticated": True,
    }
    payload.update(overrides)
    return payload


def test_feed_quality_fresh_accepted_stale_and_unentitled_rejected(client):
    ok = client.post(BASE + "/feed-quality/evaluate", headers=ANALYST,
                     json=_feed_payload())
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["accepted"] is True and body["reason"] == "accepted"
    assert body["entitlement_verified"] is False
    assert body["caller_asserted_trust"] is True
    assert body["live_trading_authorized"] is False

    stale_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    stale = client.post(BASE + "/feed-quality/evaluate", headers=ANALYST,
                        json=_feed_payload(event_time=stale_at,
                                           available_time=stale_at))
    assert stale.json()["accepted"] is False
    assert stale.json()["reason"] == "stale"

    unentitled = client.post(BASE + "/feed-quality/evaluate", headers=ANALYST,
                             json=_feed_payload(entitled=False))
    assert unentitled.json()["reason"] == "not_entitled"
    # A caller may not widen the freshness window without bound.
    assert client.post(BASE + "/feed-quality/evaluate", headers=ANALYST,
                       json=_feed_payload(max_age_seconds=10**9)
                       ).status_code == 422


def test_model_release_and_receipt_replay(client):
    model = client.post(BASE + "/model-release/evaluate", headers=ANALYST, json={
        "train_end": 10, "test_start": 20, "observations": 200,
        "leakage_checks_passed": True, "estimated_cost_bps": 2.0,
        "gross_edge_bps": 5.0, "model_approved": True})
    assert model.status_code == 200, model.text
    assert model.json()["paper_research_eligible"] is True
    assert model.json()["approval_verified"] is False
    assert model.json()["live_trading_authorized"] is False
    # Huge JSON ints are invalid input, never a 500.
    assert client.post(BASE + "/model-release/evaluate", headers=ANALYST, json={
        "train_end": 10, "test_start": 20, "observations": 200,
        "leakage_checks_passed": True, "estimated_cost_bps": 10**400,
        "gross_edge_bps": 5.0, "model_approved": True}).status_code == 422

    receipt_id = "a" * 64
    receipt = client.post(BASE + "/receipt-replay/evaluate", headers=ANALYST, json={
        "receipt_id": receipt_id, "signature_verified": True,
        "revoked": False, "previously_accepted": [receipt_id]})
    assert receipt.json()["accepted"] is False
    assert receipt.json()["reason"] == "replayed_receipt"
    assert receipt.json()["persisted"] is False
    assert receipt.json()["cross_process_replay_boundary"] is False


def test_operator_health_derives_authorization_from_rbac(client):
    ok = client.post(BASE + "/operator-health/evaluate", headers=ANALYST, json={
        "feed_age_seconds": 1.0, "peer_count": 2, "kill_switch": False})
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "healthy" and ok.json()["alerts"] == []
    degraded = client.post(BASE + "/operator-health/evaluate", headers=ANALYST,
                           json={"feed_age_seconds": 999.0, "peer_count": 0,
                                 "kill_switch": True})
    assert degraded.json()["status"] == "degraded"
    assert set(degraded.json()["alerts"]) == {
        "no_healthy_peers", "feed_stale_or_invalid", "kill_switch_active"}
    # Authorization is not caller-assertable through the payload.
    assert client.post(BASE + "/operator-health/evaluate", headers=ANALYST, json={
        "feed_age_seconds": 1.0, "peer_count": 2, "kill_switch": False,
        "authenticated": False}).status_code == 422


def test_paper_convergence_and_provenance(client):
    converged = client.post(BASE + "/paper-convergence/evaluate",
                            headers=ANALYST, json={"local": [], "remote": []})
    assert converged.status_code == 200, converged.text
    assert converged.json()["status"] == "converged"
    assert converged.json()["applied"] is False
    assert converged.json()["live_trading_authorized"] is False
    assert client.post(BASE + "/paper-convergence/evaluate", headers=ANALYST,
                       json={"local": [{"seq": 1}], "remote": []}
                       ).status_code == 422

    payload = {"series_id": "CUUR0000SA0", "value": 321.5}
    now = datetime.now(timezone.utc)
    record = {
        "kind": "macro", "source": "operator-file",
        "subject": "MACRO:BLS:CUUR0000SA0",
        "event_time": (now - timedelta(days=2)).isoformat(),
        "available_at": (now - timedelta(days=1)).isoformat(),
        "entitlement_reference": "operator-label-not-a-contract",
        "redistribution_rights": "permitted", "payload": payload,
        "payload_sha256": payload_sha256(payload),
    }
    admitted = client.post(BASE + "/point-in-time-provenance/evaluate",
                           headers=ANALYST, json={"records": [record]})
    assert admitted.status_code == 200, admitted.text
    assert admitted.json()["count"] == 1
    assert admitted.json()["vendor_rights_verified"] is False
    assert admitted.json()["t09_accepted"] is False
    assert admitted.json()["live_trading_authorized"] is False
    record["payload_sha256"] = "0" * 64
    assert client.post(BASE + "/point-in-time-provenance/evaluate",
                       headers=ANALYST, json={"records": [record]}
                       ).status_code == 422
