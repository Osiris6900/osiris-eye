"""Dashboard reads existing projections without bypassing identity or account integrity."""
import base64
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api import admin_centre, keyless_pipeline, market_routes, paper_pipeline_status
from osiris_api.admin_routes import router as admin_router
from osiris_api.control_plane.api import router
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import totp
from osiris_api.market_gateway import MarketDataGateway
from osiris_api.paper_execution import initialize_paper_account, mark_to_market, submit_paper_order


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    Database(str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "analyst": "fixture-analyst-token", "viewer": "fixture-viewer-token",
    }))
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "legacy.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_P2P_LOCAL_HEALTH_PORT", raising=False)
    # Hermetic dashboard inputs: never read a developer's real keyless
    # archive / P2P registry / outbox from the repo data directory.
    monkeypatch.setenv("OSIRIS_KEYLESS_ARCHIVE_PATH", str(tmp_path / "keyless-archive.jsonl"))
    monkeypatch.setenv("OSIRIS_P2P_DB_PATH", str(tmp_path / "p2p.sqlite3"))
    monkeypatch.delenv("OSIRIS_OBSERVATION_OUTBOX", raising=False)
    monkeypatch.setattr(paper_pipeline_status, "_latest", None)
    app = FastAPI()
    app.include_router(router)
    app.include_router(admin_router)
    return TestClient(app)


ANALYST = {"Authorization": "Bearer fixture-analyst-token"}
VIEWER = {"Authorization": "Bearer fixture-viewer-token"}


def test_dashboard_requires_identity_and_configuration(api, monkeypatch):
    assert api.get("/control-plane/dashboard").status_code == 401
    assert api.get("/control-plane/dashboard", headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.delenv("OSIRIS_CONTROL_DB")
    assert api.get("/control-plane/dashboard", headers=ANALYST).status_code == 503


def test_viewer_gets_health_but_never_reads_research_or_account(api, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("research projection accessed for viewer")
    monkeypatch.setattr(admin_centre, "paper_status", forbidden)
    monkeypatch.setattr(admin_centre, "risk_status", forbidden)
    monkeypatch.setattr(paper_pipeline_status, "get_paper_pipeline_status", forbidden)
    monkeypatch.setattr(keyless_pipeline, "archive_summary", forbidden)
    response = api.get("/control-plane/dashboard", headers=VIEWER)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["research_access"] == "denied"
    assert data["paper"] is data["pipeline"] is data["risk"] is data["portfolio"] is None
    assert data["keyless_archive"] is None
    assert data["network"]["schema"] == "osiris.admin_network_status.v1"
    assert data["network"]["live_trading_authorized"] is False
    assert data["live_trading_authorized"] is False
    assert response.headers["cache-control"] == "no-store"
    assert not admin_centre.scan_payload(data, ["fixture-viewer-token"])


def test_missing_account_is_not_created_or_replaced_with_demo_values(api, tmp_path):
    response = api.get("/control-plane/dashboard", headers=ANALYST)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["paper"]["source_ledger"] == "canonical_execution"
    assert data["paper"]["cash"] is None
    assert data["paper"]["initialized"] is False
    assert data["pipeline"]["proposal"] == "none"
    assert data["portfolio"]["state"] == "unavailable"
    assert data["portfolio"]["price_movement"] is None
    assert data["portfolio"]["symbols"] == []
    assert data["portfolio"]["live_execution"] is False
    assert not (tmp_path / "paper.sqlite3").exists()
    assert not (tmp_path / "legacy.sqlite3").exists()


def test_canonical_values_match_and_corrupt_refresh_withholds_finances(api, tmp_path):
    initialize_paper_account("1000")
    now = datetime.now(UTC).isoformat()
    submit_paper_order(client_order_id="dashboard-fill", symbol="BTC-USD", side="BUY",
                       quantity="2", price="100", fee="2", observed_at=now, now=now)
    mark_to_market({"BTC-USD": "110"}, observed_at=now, now=now)
    data = api.get("/control-plane/dashboard", headers=ANALYST).json()
    assert data["paper"]["cash"] == "798"
    assert data["paper"]["pnl"] == {"realized": "0", "unrealized": "18", "equity": "1018"}
    assert data["paper"]["reconciliation"]["passed"] is True
    assert data["portfolio"]["state"] == "ready"
    assert data["portfolio"]["reconciled_to_account"] is True
    assert data["portfolio"]["strategy_attributed"] is False
    assert data["portfolio"]["slippage_attributed"] is False
    assert data["portfolio"]["live_execution"] is False
    assert data["portfolio"]["source"] == "paper_book"
    assert data["portfolio"]["realized_pnl"] == data["paper"]["pnl"]["realized"]
    assert data["portfolio"]["unrealized_pnl"] == data["paper"]["pnl"]["unrealized"]
    assert data["portfolio"]["symbols"] == [{
        "symbol": "BTC-USD", "realized_pnl": "0", "fees": "2",
        "unrealized_pnl": "18", "price_movement": "20",
        "slippage": None, "fills": 1, "slippage_fill_count": 0,
    }]
    # Untagged fill: strategy row is explicit, slippage uncovered (#395).
    assert data["portfolio"]["strategies"] == [{
        "strategy_id": None, "realized_pnl": "0", "fees": "2",
        "realized_price_movement": "2", "slippage": None, "fills": 1,
        "slippage_fill_count": 0,
    }]
    assert data["portfolio"]["slippage"] is None
    assert data["portfolio"]["fill_count"] == 1
    assert data["portfolio"]["strategy_tagged_fill_count"] == 0
    assert data["portfolio"]["price_movement"] == "20"
    with sqlite3.connect(tmp_path / "paper.sqlite3") as db:
        db.execute("UPDATE paper_exec_meta SET cash='999999'")
    data = api.get("/control-plane/dashboard", headers=ANALYST).json()
    assert data["paper"]["cash"] is data["paper"]["pnl"] is data["paper"]["positions"] is None
    assert data["paper"]["reconciliation"]["passed"] is False
    assert data["portfolio"]["state"] == "unavailable"
    assert data["portfolio"]["price_movement"] is None
    assert data["portfolio"]["symbols"] == []
    assert any(flag["kind"] == "paper_reconciliation_failed" for flag in data["risk"]["flags"])


def test_mfa_session_reads_dashboard_and_logout_revokes_it(api):
    enrollment = api.post("/control-plane/auth/enroll", headers=ANALYST).json()
    code = totp(enrollment["secret"], int(time.time() // 30))
    session = api.post("/control-plane/auth/login", headers=ANALYST, json={"code": code}).json()
    header = {"Authorization": "Session " + session["session_token"]}
    response = api.get("/control-plane/dashboard", headers=header)
    assert response.status_code == 200, response.text
    assert header["Authorization"] not in response.text
    assert api.post("/control-plane/auth/logout", headers=header).status_code == 200
    assert api.get("/control-plane/dashboard", headers=header).status_code == 401


def test_secret_shaped_projection_is_never_returned(api, monkeypatch):
    monkeypatch.setattr(admin_centre, "feeds_status", lambda: {"secret": "fixture-sensitive-value"})
    response = api.get("/control-plane/dashboard", headers=VIEWER)
    assert response.status_code == 500
    assert "fixture-sensitive-value" not in response.text


def test_dashboard_reads_stored_peer_metrics_without_running_a_collection(api, tmp_path):
    report = {"captured_ms": 1, "report": {"schema": "osiris.peer-metrics.v1", "peers": []},
              "independent_host_provenance_verified": False}
    Database(str(tmp_path / "control.sqlite3")).put("peer-telemetry", "latest", report)
    response = api.get("/control-plane/dashboard", headers=VIEWER)
    assert response.status_code == 200, response.text
    assert response.json()["peer_metrics"] == report


class FixtureBars:
    name, mode = "fixture", "synthetic"

    def __init__(self):
        self.calls = 0

    def fetch_bars(self, symbol, start, end):
        self.calls += 1
        return [{"symbol": symbol, "event_time": start, "available_at": start,
                 "open": 100, "high": 102, "low": 99, "close": 101, "volume": 5}]


@pytest.fixture
def market(monkeypatch):
    adapter = FixtureBars()
    gateway = MarketDataGateway()
    gateway.register_adapter("fixture", adapter, supported_asset_classes=["crypto"],
                             entitlement_reference="offline-fixture-only")
    monkeypatch.setattr(market_routes, "market_data_gateway", gateway)
    end = datetime.now(UTC)
    params = {"provider": "fixture", "symbol": "BTC-USD", "asset_class": "crypto",
              "start": (end - timedelta(hours=1)).isoformat(), "end": end.isoformat()}
    return adapter, params


def test_market_read_reuses_gateway_preserves_synthetic_provenance_and_is_no_store(api, market):
    adapter, params = market
    response = api.get("/control-plane/market/bars", params=params, headers=ANALYST)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "synthetic"
    assert data["window_start"] == params["start"]
    assert data["bars"][0]["close"] == 101
    assert data["live_execution"] is False
    assert response.headers["cache-control"] == "no-store"
    assert adapter.calls == 1


def test_market_denies_viewer_before_upstream_and_validates_bounded_window(api, market):
    adapter, params = market
    assert api.get("/control-plane/market/bars", params=params, headers=VIEWER).status_code == 403
    for start in ["bad-time-" * 4, params["end"], "2020-01-01T00:00:00+00:00"]:
        response = api.get("/control-plane/market/bars", params={**params, "start": start}, headers=ANALYST)
        assert response.status_code == 422
    assert adapter.calls == 0


def test_unavailable_provider_never_falls_back_to_a_different_symbol_source(api, market):
    adapter, params = market
    response = api.get("/control-plane/market/bars", params={**params, "provider": "absent"}, headers=ANALYST)
    assert response.status_code == 503
    assert response.json() == {"detail": "market_data_unavailable"}
    assert adapter.calls == 0


class _FreshKeylessAdapter:
    mode = "public"

    def fetch_bars(self, symbol, start, end):
        now = datetime.now(UTC)
        return [{"symbol": symbol,
                 "event_time": (now - timedelta(minutes=minutes)).isoformat(),
                 "available_at": now.isoformat(),
                 "open": 100.0, "high": 101.0, "low": 99.0,
                 "close": 100.5, "volume": 1.0}
                for minutes in (2, 1)]


def _seed_fresh_keyless_archive(path):
    from osiris_api.keyless_connection import KEYLESS_PROVIDERS

    gateway = MarketDataGateway()
    for provider in ("coinbase-public", "kraken-public"):
        _, _, asset, reference = KEYLESS_PROVIDERS[provider]
        gateway.register_adapter(provider, _FreshKeylessAdapter(),
                                 supported_asset_classes=[asset],
                                 entitlement_reference=reference)
    result = keyless_pipeline.ingest_keyless(path=path, gateway=gateway)
    assert result["status"] == "ok" and result["bars_appended"] == 8
    return result


def test_dashboard_smoke_keyless_archive_paper_positions_and_network(api, tmp_path):
    """Use-ready smoke: one analyst session reads every dashboard slice.

    Keyless archive + freshness, canonical paper positions and the
    network-status projection must agree across the dashboard payload
    and their dedicated endpoints, with paper-only / unlicensed /
    no-peer-relay labels intact and viewer access denied to research.
    """
    _seed_fresh_keyless_archive(tmp_path / "keyless-archive.jsonl")
    initialize_paper_account("1000")
    now = datetime.now(UTC).isoformat()
    submit_paper_order(client_order_id="dashboard-smoke-fill", symbol="BTC-USD",
                       side="BUY", quantity="2", price="100", fee="2",
                       observed_at=now, now=now)
    mark_to_market({"BTC-USD": "110"}, observed_at=now, now=now)

    response = api.get("/control-plane/dashboard", headers=ANALYST)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["live_trading_authorized"] is False

    archive = data["keyless_archive"]
    assert archive["schema"] == "osiris.keyless-archive-summary.v1"
    assert archive["available"] is True and archive["chain_verified"] is True
    assert archive["records"] == 8
    assert archive["freshness_status"] == "fresh"
    assert archive["fresh"] is True and archive["signals_allowed"] is True
    assert archive["stale_series"] == []
    assert archive["licensed"] is False
    assert archive["redistribution_authorized"] is False
    assert archive["relay_to_peers_authorized"] is False
    assert archive["live_trading_authorized"] is False
    assert archive["live_execution"] is False
    assert {row["provider"] for row in archive["series"]} == {
        "coinbase-public", "kraken-public"}
    assert all(row["fresh"] and row["usable_close"] == 100.5
               for row in archive["series"])

    # Dedicated keyless endpoints agree with the dashboard projection.
    dedicated = api.get("/control-plane/connections/keyless-archive", headers=ANALYST)
    assert dedicated.status_code == 200, dedicated.text
    assert dedicated.json()["records"] == archive["records"]
    assert dedicated.json()["licensed"] is False
    freshness = api.get("/control-plane/connections/keyless-freshness", headers=ANALYST)
    assert freshness.status_code == 200, freshness.text
    assert freshness.json()["signals_allowed"] is True
    assert freshness.json()["licensed"] is False
    assert freshness.json()["relay_to_peers_authorized"] is False
    assert api.get("/control-plane/connections/keyless-archive",
                   headers=VIEWER).status_code == 403
    assert api.get("/control-plane/connections/keyless-freshness",
                   headers=VIEWER).status_code == 403
    assert api.get("/control-plane/connections/keyless-archive").status_code == 401

    # Paper positions: dashboard book and /admin/paper agree, paper-only.
    assert data["paper"]["positions"] == [
        {"symbol": "BTC-USD", "quantity": "2", "average_cost": "101"}]
    paper = api.get("/admin/paper", headers=ANALYST)
    assert paper.status_code == 200, paper.text
    assert paper.json()["positions"] == data["paper"]["positions"]
    assert paper.json()["position_count"] == 1
    assert paper.json()["live_trading_authorized"] is False
    assert paper.json()["live_execution"] is False
    assert api.get("/admin/paper", headers=VIEWER).status_code == 403

    # Network status: dashboard projection and /admin/network/status agree.
    network = api.get("/admin/network/status", headers=VIEWER)
    assert network.status_code == 200, network.text
    assert network.json()["schema"] == "osiris.admin_network_status.v1"
    assert network.json()["live_trading_authorized"] is False
    assert data["network"]["schema"] == network.json()["schema"]
    assert data["network"]["live_trading_authorized"] is False
    assert data["network"]["peer_health"]["status"] in {
        "unavailable", "enrolled_registry"}
    assert api.get("/admin/network/status").status_code == 401
    # Nothing in the smoke created a P2P registry as a GET side effect.
    assert not (tmp_path / "p2p.sqlite3").exists()


def test_dashboard_keyless_archive_empty_and_broken_stay_honest(api, tmp_path):
    # No ingest yet: named missing series, signals withheld, no invention.
    data = api.get("/control-plane/dashboard", headers=ANALYST).json()
    archive = data["keyless_archive"]
    assert archive["available"] is False and archive["records"] == 0
    assert archive["chain_verified"] is True
    assert archive["freshness_status"] == "unavailable"
    assert archive["signals_allowed"] is False and archive["licensed"] is False
    assert len(archive["series"]) == 4
    assert all(row["bars"] == 0 and row["usable_close"] is None
               for row in archive["series"])

    # Broken chain: dashboard still answers, fail-closed and unlicensed;
    # the dedicated archive endpoint refuses with 503 instead of faking.
    (tmp_path / "keyless-archive.jsonl").write_text('{"tampered": true}\n')
    response = api.get("/control-plane/dashboard", headers=ANALYST)
    assert response.status_code == 200, response.text
    archive = response.json()["keyless_archive"]
    assert archive["available"] is False and archive["chain_verified"] is False
    assert archive["records"] == 0 and archive["signals_allowed"] is False
    assert archive["fresh"] is False
    assert archive["licensed"] is False
    assert archive["relay_to_peers_authorized"] is False
    assert archive["live_trading_authorized"] is False
    dedicated = api.get("/control-plane/connections/keyless-archive", headers=ANALYST)
    assert dedicated.status_code == 503
    freshness = api.get("/control-plane/connections/keyless-freshness", headers=ANALYST)
    assert freshness.status_code == 200
    assert freshness.json()["signals_allowed"] is False
    assert freshness.json()["licensed"] is False
