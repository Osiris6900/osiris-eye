"""Systems 2/19/24/67 gated wiring + fail-closed overflow/validation.

The four primitives were library-only (no HTTP surface).  Routes sit
behind the canonical gated RBAC: viewer 403 before validation, anon
401, unconfigured 503, unknown fields 422.  Honest labels stay false:
nothing here validates an edge/alpha, proves predictive value, or
delivers an alert; paper-only, live_trading_authorized false.
"""
import json
import math

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab import (
    alert_policy,
    alt_data_evaluation,
    discovery_multiple_testing,
    liquidity_score,
    order_book_analytics,
    walk_forward,
)
from osiris_api.research_lab.router import router as research_router

TOKENS = {"viewer": "fixture-viewer-token",
          "analyst": "fixture-analyst-token"}
VIEWER = {"Authorization": f"Bearer {TOKENS['viewer']}"}
ANALYST = {"Authorization": f"Bearer {TOKENS['analyst']}"}
NOW = "2026-12-23T12:00:00+00:00"

CAL_BODY = {"probabilities": [0.0, 1.0] * 20,
            "outcomes": [0, 1] * 20, "bins": 10}
MT_BODY = {"candidates": [{"name": "a", "p_value": 0.01},
                          {"name": "b", "p_value": 0.04},
                          {"name": "c", "p_value": 0.5}],
           "alpha": 0.05}
ALT_BODY = {"records": [{
    "available_at": "2026-12-01T00:00:00+00:00",
    "decision_at": "2026-12-02T00:00:00+00:00",
    "value": float(i), "forward_return": float(i) / 100.0}
    for i in range(30)],
    "expected_observations": 60}
ALERT_BODY = {"events": [
    {"key": "feed-down", "severity": "critical",
     "raised_at": "2026-12-23T10:00:00+00:00",
     "acknowledged_at": None}],
    "now": NOW, "dedup_window_seconds": 900,
    "ack_timeout_seconds": 1800, "flap_threshold": 5,
    "flap_window_seconds": 3600}
ROUTES = [
    ("/research-lab/gated/signal-calibration", CAL_BODY),
    ("/research-lab/gated/multiple-testing", MT_BODY),
    ("/research-lab/gated/alt-data/evaluate", ALT_BODY),
    ("/research-lab/gated/alert-policy/decide", ALERT_BODY),
]


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    app = FastAPI()
    app.include_router(research_router)
    return TestClient(app, raise_server_exceptions=False)


def test_calibration_route_known_values(client):
    resp = client.post(ROUTES[0][0], json=CAL_BODY, headers=ANALYST)
    assert resp.status_code == 200
    body = resp.json()
    assert body["brier_score"] == 0.0
    assert body["brier_skill_score"] == 1.0
    assert body["thresholds_calibrated"] is False
    assert body["validated_edge"] is False
    assert body["live_trading_authorized"] is False


def test_multiple_testing_route_known_values(client):
    resp = client.post(ROUTES[1][0], json=MT_BODY, headers=ANALYST)
    assert resp.status_code == 200
    body = resp.json()
    rows = {r["name"]: r for r in body["candidates"]}
    assert rows["a"]["holm_adjusted"] == pytest.approx(0.03)
    assert rows["b"]["bh_adjusted"] == pytest.approx(0.06)
    assert body["survivors_holm"] == ["a"]
    assert body["validated_alpha"] is False
    assert body["live_trading_authorized"] is False


def test_alt_data_route_known_values(client):
    resp = client.post(ROUTES[2][0], json=ALT_BODY, headers=ANALYST)
    assert resp.status_code == 200
    body = resp.json()
    assert body["information_coefficient_spearman"] == pytest.approx(1.0)
    assert body["coverage"] == pytest.approx(0.5)
    assert body["predictive_value_proven"] is False
    assert body["live_trading_authorized"] is False


def test_alert_policy_route_escalates_unacked(client):
    resp = client.post(ROUTES[3][0], json=ALERT_BODY, headers=ANALYST)
    assert resp.status_code == 200
    body = resp.json()
    assert body["decisions"][0]["action"] == "escalate"
    assert body["delivery_authorized"] is False
    assert body["external_delivery"] is False
    assert body["live_trading_authorized"] is False


@pytest.mark.parametrize("url,body", ROUTES)
def test_viewer_403_before_validation_and_anon_401(client, url, body):
    # Malformed body: viewer still gets 403, never a validation leak.
    denied = client.post(url, json={"bogus": True}, headers=VIEWER)
    assert denied.status_code == 403
    assert client.post(url, json=body).status_code == 401
    unknown = client.post(url, json={**body, "surprise": 1},
                          headers=ANALYST)
    assert unknown.status_code == 422


def test_unconfigured_auth_503(monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS", raising=False)
    app = FastAPI()
    app.include_router(research_router)
    resp = TestClient(app, raise_server_exceptions=False).post(
        ROUTES[0][0], json=CAL_BODY, headers=ANALYST)
    assert resp.status_code == 503


# --- Primitive fail-closed regressions -----------------------------------

def test_alert_future_ack_padded_key_unknown_field_rejected():
    base = {"key": "k", "severity": "high",
            "raised_at": "2026-12-23T11:00:00+00:00"}
    with pytest.raises(ValueError):
        alert_policy.decide_alerts(
            [{**base, "acknowledged_at": "2026-12-23T13:00:00+00:00"}],
            now=NOW)
    with pytest.raises(ValueError):
        alert_policy.decide_alerts([{**base, "key": " k "}], now=NOW)
    with pytest.raises(ValueError):
        alert_policy.decide_alerts([{**base, "extra": 1}], now=NOW)
    with pytest.raises(ValueError):
        alert_policy.decide_alerts([], now=NOW,
                                   dedup_window_seconds=10 ** 12)


def test_multiple_testing_alpha_overflow_and_strict_candidates():
    with pytest.raises(ValueError):  # was OverflowError (500 at HTTP)
        discovery_multiple_testing.adjust_pvalues(
            [{"name": "a", "p_value": 0.1}], alpha=10 ** 400)
    with pytest.raises(ValueError):
        discovery_multiple_testing.adjust_pvalues(
            [{"name": " a ", "p_value": 0.1}])
    with pytest.raises(ValueError):
        discovery_multiple_testing.adjust_pvalues(
            [{"name": "a", "p_value": 0.1, "trials": 3}])


def test_alt_data_unknown_field_is_violation_not_silent():
    record = {"available_at": "2026-12-01T00:00:00+00:00",
              "decision_at": "2026-12-02T00:00:00+00:00",
              "value": 1.0, "forward_return": 0.1, "surprise": 2}
    out = alt_data_evaluation.evaluate_alt_series([record])
    assert out["verdict"] == "rejected_violations"
    assert out["clean_observations"] == 0
    with pytest.raises(ValueError):
        alt_data_evaluation.evaluate_alt_series(
            [{k: v for k, v in record.items() if k != "surprise"}],
            expected_observations=10 ** 12)


def test_walk_forward_overlap_coverage_and_verdict_honest():
    out = walk_forward.plan_walk_forward(
        100, train_size=50, test_size=20, step=5)
    assert out["leakage_free_geometry"] is False
    assert out["verdict"] == "invalid_geometry"
    assert out["test_coverage_fraction"] <= 1.0
    assert out["tested_observations"] == 50  # union of [50,100)
    with pytest.raises(ValueError):
        walk_forward.evaluate_score_decay([1e308, 1e308], [1.0, 1.0])


def test_liquidity_and_order_book_overflow_fail_closed():
    obs = [{"traded_value": 1e308, "absolute_return": 1.0,
            "spread_bps": 1.0, "displayed_depth_value": 1e308}] * 5
    with pytest.raises(ValueError):  # depth coverage was inf
        liquidity_score.evaluate_liquidity(obs, order_value=1e-308)
    with pytest.raises(ValueError):  # depth value / vwap were inf, mid NaN
        order_book_analytics.evaluate_order_book(
            [{"price": 1e308, "quantity": 1e308}],
            [{"price": 1.5e308, "quantity": 1e308}],
            trade_quantity=1e308)
    # Overflow-stable mid/microprice stay finite for a thin huge book.
    out = order_book_analytics.evaluate_order_book(
        [{"price": 1e308, "quantity": 1.0}],
        [{"price": 1.5e308, "quantity": 1.0}])
    assert math.isfinite(out["mid_price"])
    assert out["mid_price"] == pytest.approx(1.25e308)
    assert math.isfinite(out["microprice"])
