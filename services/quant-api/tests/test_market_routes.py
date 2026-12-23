import json

import pytest
from fastapi.testclient import TestClient

from osiris_api import market_routes
from osiris_api.main import app


class FakeAdapter:
    name = "test-feed"
    mode = "sandbox"

    def fetch_bars(self, symbol, start, end):
        return [{
            "symbol": symbol,
            "event_time": "2026-11-02T10:00:00Z",
            "available_at": "2026-11-02T10:00:01Z",
            "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100,
        }]


ANALYST = {"Authorization": "Bearer fixture-analyst-token-market"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    # Market-data GETs require the research-read role (RBAC), not the
    # shared API token; authenticate properly as an analyst.
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"analyst": "fixture-analyst-token-market"}))
    monkeypatch.delenv("OSIRIS_MARKET_PROVIDER_ORDER", raising=False)
    market_routes.market_data_gateway = market_routes.MarketDataGateway(
        {"test-feed": FakeAdapter()}, {"test-feed": "test-entitlement"}
    )
    return TestClient(app, headers=ANALYST)


def test_provider_status_endpoint(client):
    response = client.get("/market-data/providers")
    assert response.status_code == 200
    payload = response.json()
    assert payload["live_market_data_enabled"] is False
    assert payload["providers"][0]["provider"] == "test-feed"
    assert payload["providers"][0]["available"] is True


def test_historical_bars_endpoint(client):
    response = client.get("/market-data/bars", params={
        "provider": "test-feed", "symbol": "abc",
        "start": "2026-11-02T09:00:00Z", "end": "2026-11-02T11:00:00Z",
    })
    assert response.status_code == 200
    payload = response.json()
    assert payload["symbol"] == "ABC"
    assert payload["bars_returned"] == 1
    assert payload["live_execution"] is False


def test_historical_bars_fails_closed_for_unknown_provider(client):
    response = client.get("/market-data/bars", params={
        "provider": "missing", "symbol": "ABC",
        "start": "2026-11-02T09:00:00Z", "end": "2026-11-02T11:00:00Z",
    })
    assert response.status_code == 503
    assert response.json()["detail"] == "provider_adapter_not_configured"


def test_historical_bars_rejects_invalid_range(client):
    response = client.get("/market-data/bars", params={
        "provider": "test-feed", "symbol": "ABC",
        "start": "2026-11-02T11:00:00Z", "end": "2026-11-02T09:00:00Z",
    })
    assert response.status_code == 422
    assert response.json()["detail"] == "end_must_be_after_start"


def test_market_routes_require_role_rbac_not_shared_token(client, monkeypatch):
    # The shared API token is not a role: anonymous and shared-token
    # callers are 401 even when the token is configured correctly,
    # while the analyst role credential keeps working beside it.
    monkeypatch.setenv("OSIRIS_API_TOKEN", "secret-test-token")
    anonymous = TestClient(app)
    assert anonymous.get("/market-data/providers").status_code == 401
    assert anonymous.get(
        "/market-data/providers",
        headers={"Authorization": "Bearer secret-test-token"},
    ).status_code == 401
    assert client.get("/market-data/providers").status_code == 200


def test_global_coverage_endpoint_reports_real_connector_limits(client):
    response = client.get("/market-data/global-coverage")
    assert response.status_code == 200
    payload = response.json()
    assert payload["global_coverage_complete"] is False
    assert payload["real_time_all_markets_verified"] is False
    assert payload["live_execution"] is False
    assert {item["provider"] for item in payload["implemented_public_connectors"]} >= {
        "binance-public", "stooq-daily", "coinbase-public"
    }


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("BTC-USD", ["coinbase-public"]),
        ("ETHUSDT", ["binance-public"]),
        ("AAPL.US", ["stooq-daily"]),
        ("VOD.UK", ["stooq-daily"]),
    ],
)
def test_default_symbol_router_selects_native_symbol_convention(symbol, expected):
    assert market_routes._default_provider_order(symbol) == expected


def test_routing_status_reports_default_policy_when_no_operator_order(client):
    response = client.get("/market-data/routing/providers")
    assert response.status_code == 200
    payload = response.json()
    assert payload["routing_policy"] == "symbol_convention_default"
    assert payload["live_market_data_enabled"] is False
    assert payload["connectivity_verified"] is False


def test_operator_provider_order_overrides_symbol_default(monkeypatch):
    monkeypatch.setenv("OSIRIS_MARKET_PROVIDER_ORDER", "coinbase-public,binance-public")
    assert market_routes._configured_provider_order() == ["coinbase-public", "binance-public"]
