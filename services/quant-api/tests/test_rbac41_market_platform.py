"""Backend role-RBAC for the 22 shared-token GET routes (slice A of 41).

These GETs previously relied only on the shared ``OSIRIS_API_TOKEN``
middleware, which has no notion of roles. They now enforce the
control-plane RBAC contract server-side, mirroring
``paper_pipeline_status``: ``research-read`` for every route except
``/platform/audit/durable-verify`` (``security`` scope, MFA session
required). Anonymous and shared-token callers get 401, a ``viewer``
role gets 403 (before query validation), unconfigured RBAC fails
closed with 503, and an authorized role reaches the handler.
``main.py`` exempts only these exact GET paths from the shared-token
middleware, so POST routes under the same prefixes keep the
shared-token contract untouched. Paper-only throughout:
``live_trading_authorized`` stays false and keyless feed labels
(``licensed=false``) are unchanged.
"""
import base64
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api import calendar_routes, market_routes
from osiris_api.control_plane.identity import totp
from osiris_api.exchange_calendar import ExchangeCalendarStore
from osiris_api.instrument_master import InstrumentMasterStore
from osiris_api.main import app

VIEWER = {"Authorization": "Bearer fixture-viewer-token-rbac41"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-rbac41"}
SECURITY_ADMIN = {"Authorization": "Bearer fixture-secadmin-token-rbac41"}
SHARED = {"Authorization": "Bearer fixture-shared-token-rbac41"}
BARS_PARAMS = {
    "symbol": "ABC",
    "start": "2026-11-02T09:00:00Z",
    "end": "2026-11-02T11:00:00Z",
}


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


@pytest.fixture
def rbac(tmp_path, monkeypatch):
    """RBAC configured (viewer/analyst/security_admin) with seeded reads."""
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-rbac41",
        "analyst": "fixture-analyst-token-rbac41",
        "security_admin": "fixture-secadmin-token-rbac41",
    }))
    # Deterministic authorized reads: fake bars provider (no network),
    # seeded instrument mapping, seeded calendar record.
    monkeypatch.setenv("OSIRIS_MARKET_PROVIDER_ORDER", "test-feed")
    monkeypatch.setattr(
        market_routes, "market_data_gateway",
        market_routes.MarketDataGateway(
            {"test-feed": FakeAdapter()}, {"test-feed": "test-entitlement"}))
    instrument_path = str(tmp_path / "instruments.sqlite3")
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", instrument_path)
    master = InstrumentMasterStore(instrument_path)
    master.ensure_seeded()
    master.put_mapping(
        provider="polygon", provider_symbol="AAPL",
        instrument_id="equity:XNYS:AAPL", source="operator",
        effective_at="2020-01-01T00:00:00Z")
    calendar_store = ExchangeCalendarStore(str(tmp_path / "calendar.sqlite3"))
    calendar_store.put(
        {"venue": "XNYS", "timezone": "America/New_York",
         "calendar_date": "2026-11-03",
         "sessions": [{"open": "09:30", "close": "16:00"}],
         "source": "test-fixture"},
        "2026-01-01T00:00:00Z")
    monkeypatch.setattr(calendar_routes, "calendar_store", calendar_store)
    return TestClient(app, raise_server_exceptions=False)


def _assert_research_read_rbac(client, monkeypatch, path, params=None,
                               analyst_status=200):
    """anon/shared 401, viewer 403, analyst reaches handler, else 503."""
    anonymous = client.get(path, params=params)
    assert anonymous.status_code == 401, path
    assert anonymous.headers["cache-control"] == "no-store"
    viewer = client.get(path, params=params, headers=VIEWER)
    assert viewer.status_code == 403, path
    assert viewer.headers["cache-control"] == "no-store"
    analyst = client.get(path, params=params, headers=ANALYST)
    assert analyst.status_code == analyst_status, (path, analyst.text)
    # The shared API token is not a role: even when configured and
    # presented correctly it must not unlock the route, and the role
    # credential keeps working beside it (exact-GET middleware exempt).
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-shared-token-rbac41")
    assert client.get(path, params=params, headers=SHARED).status_code == 401, path
    assert client.get(path, params=params).status_code == 401, path
    assert client.get(path, params=params,
                      headers=ANALYST).status_code == analyst_status, path
    # Unconfigured RBAC fails closed, even in development.
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    unconfigured = client.get(path, params=params, headers=ANALYST)
    assert unconfigured.status_code == 503, path
    assert unconfigured.headers["cache-control"] == "no-store"
    return analyst


@pytest.mark.parametrize("path,params", [
    ("/market-data/asset-classes", None),
    ("/market-data/global-coverage", None),
    ("/market-data/providers", None),
    ("/market-data/bars", {"provider": "test-feed", **BARS_PARAMS}),
    ("/market-data/aggregate/bars", {"providers": "test-feed", **BARS_PARAMS}),
    ("/market-data/routing/providers", None),
    ("/market-data/routing/bars", BARS_PARAMS),
    ("/market-data/provider-readiness", None),
    ("/market-data/instruments", None),
    ("/market-data/instruments/catalog", None),
    ("/market-data/instruments/provider-mappings/resolve",
     {"provider": "polygon", "provider_symbol": "AAPL"}),
    ("/market-data/calendars/sessions",
     {"venue": "XNYS", "calendar_date": "2026-11-03"}),
    ("/market-data/calendars/status",
     {"venue": "XNYS", "at": "2026-11-03T15:00:00Z"}),
])
def test_market_data_group_requires_research_read(rbac, monkeypatch, path, params):
    analyst = _assert_research_read_rbac(rbac, monkeypatch, path, params)
    body = analyst.json()
    assert body.get("live_trading_authorized", False) is False
    assert body.get("live_execution", False) is False
    assert body.get("licensed", False) is False


@pytest.mark.parametrize("path,params", [
    ("/platform/modules", None),
    ("/platform/command-center", None),
    ("/data/observations", {"dataset": "prices"}),
    ("/data/market/as-of",
     {"dataset": "prices", "as_of": "2026-11-02T10:00:00Z"}),
])
def test_platform_data_group_requires_research_read(rbac, monkeypatch, path, params):
    _assert_research_read_rbac(rbac, monkeypatch, path, params)


@pytest.mark.parametrize("path,params,analyst_status", [
    # Authorized still fails closed as unknown: no live registry backs
    # these GETs, so 503-unknown (not a fabricated healthy 200) is the
    # handler contract the RBAC gate must let an analyst reach.
    ("/research-lab/command/snapshot", None, 503),
    ("/prod-services/command/health", None, 503),
    ("/prod-services/calendar/next-open",
     {"exchange": "XNYS", "on": "2026-12-24"}, 200),
])
def test_research_prod_group_requires_research_read(
        rbac, monkeypatch, path, params, analyst_status):
    analyst = _assert_research_read_rbac(
        rbac, monkeypatch, path, params, analyst_status=analyst_status)
    if analyst_status == 503:
        assert analyst.json()["overall_status"] == "unknown"
        assert analyst.json()["live_trading_authorized"] is False


def test_feed_performance_requires_research_read(rbac, monkeypatch):
    analyst = _assert_research_read_rbac(
        rbac, monkeypatch, "/api/v1/market-data/performance")
    assert analyst.json()["status"] == "paper_only"
    assert analyst.json()["live_trading_authorized"] is False


def test_durable_verify_requires_security_scope_session(rbac, monkeypatch, tmp_path):
    path = "/platform/audit/durable-verify"
    assert rbac.get(path).status_code == 401
    assert rbac.get(path, headers=VIEWER).status_code == 403
    # research-read is not enough, and the security scope additionally
    # requires an MFA session: bare role tokens are denied.
    assert rbac.get(path, headers=ANALYST).status_code == 403
    denied = rbac.get(path, headers=SECURITY_ADMIN)
    assert denied.status_code == 403
    assert denied.json()["detail"] == "mfa_session_required"
    assert denied.headers["cache-control"] == "no-store"
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-shared-token-rbac41")
    assert rbac.get(path, headers=SHARED).status_code == 401
    # A security_admin MFA session is authorized.
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY",
                       base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    enrollment = rbac.post("/control-plane/auth/enroll", headers=SECURITY_ADMIN)
    assert enrollment.status_code == 200, enrollment.text
    logged = rbac.post(
        "/control-plane/auth/login", headers=SECURITY_ADMIN,
        json={"code": totp(enrollment.json()["secret"],
                           int(time.time() // 30))})
    assert logged.status_code == 200, logged.text
    session = {"Authorization": "Session " + logged.json()["session_token"]}
    allowed = rbac.get(path, headers=session)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["live_trading_authorized"] is False
    # Unconfigured RBAC fails closed for the security scope too.
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS")
    assert rbac.get(path, headers=session).status_code == 503


def test_viewer_denied_before_query_validation(rbac):
    # Required query params missing/invalid: auth must win over 422 so
    # the parameter contract is not leaked to unauthorized callers.
    for path in ("/market-data/bars", "/market-data/aggregate/bars",
                 "/market-data/routing/bars",
                 "/market-data/instruments/provider-mappings/resolve",
                 "/market-data/calendars/sessions",
                 "/market-data/calendars/status",
                 "/data/observations", "/data/market/as-of"):
        assert rbac.get(path, headers=VIEWER).status_code == 403, path
        assert rbac.get(path).status_code == 401, path


@pytest.mark.parametrize("path,payload", [
    ("/data/observations", {}),
    ("/market-data/instruments", {}),
    ("/market-data/instruments/provider-mappings", {}),
    ("/market-data/calendars/sessions", {}),
    ("/research-lab/command/snapshot", {"modules": {"api": "ok"}}),
    ("/prod-services/command/health", {"services": [{"name": "a",
                                                      "status": "ok"}]}),
])
def test_post_routes_keep_shared_token_contract(rbac, monkeypatch, path, payload):
    # Exact-GET exemption only: POSTs under the same prefixes stay on
    # the shared-token middleware, and a role token is not a substitute.
    monkeypatch.setenv("OSIRIS_API_TOKEN", "fixture-shared-token-rbac41")
    assert rbac.post(path, json=payload).status_code == 401, path
    assert rbac.post(path, json=payload, headers=ANALYST).status_code == 401, path
    assert rbac.post(path, json=payload, headers=VIEWER).status_code == 401, path
    # Correct shared token passes the middleware (handler may 422 on
    # the deliberately minimal payload, but never 401).
    assert rbac.post(path, json=payload,
                     headers=SHARED).status_code != 401, path
