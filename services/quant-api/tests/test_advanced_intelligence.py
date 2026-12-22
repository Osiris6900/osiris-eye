"""Research intelligence must never imply measured trading opportunities."""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.neural_field import SentimentResearch
from osiris_api.satellite_arb import compare_routes


def test_route_simulation_is_explicit_and_deterministic():
    a = compare_routes(40.7128, -74.006, 51.5074, -0.1278)
    b = compare_routes(40.7128, -74.006, 51.5074, -0.1278)
    assert a["mode"] == "simulation_only"
    assert a["clock_skew_measured"] is False
    assert a["arbitrage_verified"] is False
    assert a["execution_enabled"] is False
    assert a["modeled_difference_us"] == b["modeled_difference_us"]


@pytest.mark.parametrize("args", [
    (91, 0, 0, 0), (0, 181, 0, 0),
    (True, 0, 0, 0), (0, float("nan"), 0, 0), (0, 0, 0, float("inf")),
])
def test_invalid_coordinates_fail_closed(args):
    with pytest.raises(ValueError):
        compare_routes(*args)


def test_boolean_path_factor_is_rejected():
    with pytest.raises(ValueError):
        compare_routes(0, 0, 1, 1, fiber_path_factor=True)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.1, 1.1, True, "0.2"])
def test_sentiment_invalid_score_rejected(value):
    engine = SentimentResearch()
    with pytest.raises(ValueError):
        engine.ingest("test", "BTC", value, 1, 1)


def test_sentiment_capacity_rejects_bool_and_zero():
    for capacity in (True, False, 0, 10001, 1.5):
        with pytest.raises(ValueError):
            SentimentResearch(capacity=capacity)


def test_sentiment_preserves_sign_and_bounds_history():
    engine = SentimentResearch(capacity=2)
    engine.ingest("test", "BTC", -1, 1, 1)
    engine.ingest("test", "BTC", -0.5, 1, 1)
    engine.ingest("test", "BTC", -0.5, 1, 1)
    result = engine.summary()
    assert result["buffered_signals"] == 2
    assert result["status"] == "submitted_only"
    assert result["weighted_sentiment"] == -0.5
    assert result["market_feed"] is False
    assert result["forecast_verified"] is False


def test_empty_or_zero_weight_sentiment_is_not_a_score():
    empty = SentimentResearch().summary()
    assert empty["status"] == "unavailable"
    assert empty["weighted_sentiment"] is None
    assert empty["buffered_signals"] == 0
    assert empty["market_feed"] is False
    engine = SentimentResearch()
    engine.ingest("desk", "BTC", 1, 0, 1)
    zero_weight = engine.summary()
    assert zero_weight["buffered_signals"] == 1
    assert zero_weight["status"] == "unavailable"
    assert zero_weight["weighted_sentiment"] is None


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    """Dashboard RBAC configuration: viewer is health-only, analyst reads research."""
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-363",
        "analyst": "fixture-analyst-token-363",
    }))
    return TestClient(app)


VIEWER = {"Authorization": "Bearer fixture-viewer-token-363"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-363"}
OVERVIEW = "/api/v1/intelligence/dashboard/intelligence-overview"
INGEST = "/api/v1/intelligence/sentiment/ingest"
SIGNAL = {"source": "desk", "asset": "BTC", "sentiment": 0.5,
          "intensity": 1, "confidence": 1}


def test_dashboard_endpoint_disables_execution(rbac):
    result = rbac.get(OVERVIEW, headers=ANALYST)
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["execution_enabled"] is False
    assert payload["live_trading_authorized"] is False
    assert payload["role"] == "analyst"
    assert payload["satellite"]["arbitrage_verified"] is False
    assert payload["sentiment"]["status"] == "unavailable"
    assert payload["sentiment"]["weighted_sentiment"] is None
    assert payload["sentiment"]["market_feed"] is False
    assert result.headers["cache-control"] == "no-store"


def test_sentiment_overview_and_ingest_deny_viewer_and_anonymous(rbac):
    # #363: sentiment is research data.  A viewer (health-only) and an
    # unauthenticated caller must not read it or write into it, even in
    # development where the shared API token is unset.
    assert rbac.get(OVERVIEW).status_code == 401
    assert rbac.get(OVERVIEW, headers=VIEWER).status_code == 403
    assert rbac.post(INGEST, json=SIGNAL).status_code == 401
    assert rbac.post(INGEST, json=SIGNAL, headers=VIEWER).status_code == 403
    # The shared API token is not a role: it must not unlock sentiment.
    assert rbac.get(OVERVIEW, headers={
        "Authorization": "Bearer shared-api-token-363"}).status_code == 401


def test_sentiment_ingest_write_requires_mfa_session_not_bearer(rbac):
    # Ingest is a write: a research bearer token alone is not enough,
    # matching the control-plane contract for research writes.
    response = rbac.post(INGEST, json=SIGNAL, headers=ANALYST)
    assert response.status_code == 403
    assert response.json()["detail"] == "mfa_session_required"


def test_sentiment_fails_closed_when_rbac_not_configured(rbac, monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    assert rbac.get(OVERVIEW, headers=ANALYST).status_code == 503
    monkeypatch.delenv("OSIRIS_CONTROL_DB")
    assert rbac.get(OVERVIEW, headers=ANALYST).status_code == 503


def test_production_dashboard_requires_role_auth(rbac, monkeypatch):
    # Production no longer answers 503/200 based on the shared token:
    # the role gate decides in every environment.
    monkeypatch.setenv("OSIRIS_ENV", "production")
    assert rbac.get(OVERVIEW).status_code == 401
    assert rbac.get(OVERVIEW, headers=VIEWER).status_code == 403
    assert rbac.get(OVERVIEW, headers=ANALYST).status_code == 200


def test_invalid_route_request_rejected(monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    response = TestClient(app).post("/api/v1/intelligence/satellite/compare-routes",
        json={"lat_a": 91, "lon_a": 0, "lat_b": 0, "lon_b": 0})
    assert response.status_code == 422


def test_no_live_execution_route_exposed():
    paths = set(app.openapi()["paths"])
    assert "/api/v1/intelligence/execute-arb" not in paths
    assert "/api/v1/intelligence/satellite/active-windows" not in paths
