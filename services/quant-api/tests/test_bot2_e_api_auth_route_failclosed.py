"""Slice E: API/auth/RBAC route-layer fail-closed regressions.

Paper-only throughout; nothing here authorizes live trading.

Gaps covered:
- Shared-token middleware rejections (401/429/503) short-circuited
  before the security-headers middleware (registration order), so the
  most sensitive responses carried no nosniff/frame/referrer/no-store
  headers at all.
- Route request models used pydantic lax coercion: ``true`` became
  quantity/volatility 1.0, ``"5"`` became 5.0, ``healthy: 1`` became
  true, unknown fields (including a spoofed
  ``live_trading_authorized``) were silently ignored, and
  Infinity/NaN reached downstream handlers instead of being refused
  at the route boundary.
- Several route string fields were unbounded, the ``peer_ivs`` query
  list was unbounded, and ``lead-lag`` body series/lag were unbounded.
- Admin role-token configuration with duplicate JSON keys silently
  resolved last-wins, so an ambiguous credential map configured RBAC
  instead of failing closed.
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api.admin_centre import AdminAuth
from osiris_api.main import _auth_throttle, app

client = TestClient(app, raise_server_exceptions=False)
TOKEN = "slice-e-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JSON = {**AUTH, "Content-Type": "application/json"}
PROBE = "/research/portfolio/weights"
BODY = {"volatilities": [0.1, 0.2]}


@pytest.fixture(autouse=True)
def _clean_throttle():
    _auth_throttle.reset()
    yield
    _auth_throttle.reset()


def _env(monkeypatch, **extra):
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN", TOKEN)
    for name in ("OSIRIS_API_TOKEN_PREVIOUS",
                 "OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT",
                 "OSIRIS_ADMIN_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in extra.items():
        monkeypatch.setenv(name, value)


def _assert_security_headers(response):
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


# --- middleware rejection headers -------------------------------------

def test_401_rejection_carries_security_headers(monkeypatch):
    _env(monkeypatch)
    response = client.post(PROBE, json=BODY)
    assert response.status_code == 401
    _assert_security_headers(response)
    response = client.post(
        PROBE, json=BODY,
        headers={"Authorization": "Bearer wrong-token-0123456789"})
    assert response.status_code == 401
    _assert_security_headers(response)


def test_503_rejections_carry_security_headers(monkeypatch):
    _env(monkeypatch)
    monkeypatch.delenv("OSIRIS_API_TOKEN")
    response = client.post(PROBE, json=BODY)
    assert response.status_code == 503
    _assert_security_headers(response)
    monkeypatch.setenv("OSIRIS_API_TOKEN", "weak")
    response = client.post(PROBE, json=BODY)
    assert response.status_code == 503
    _assert_security_headers(response)


def test_429_lockout_carries_security_headers(monkeypatch):
    _env(monkeypatch)
    for _ in range(20):
        client.post(PROBE, json=BODY,
                    headers={"Authorization": "Bearer wrong-token-0123456789"})
    response = client.post(PROBE, json=BODY, headers=AUTH)
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1
    _assert_security_headers(response)


# --- route model coercion ----------------------------------------------

@pytest.mark.parametrize("url,body", [
    # bool is not a quantity/volatility/period count
    ("/risk/check", '{"quantity": true, "price": 10}'),
    ("/risk/check", '{"quantity": 1, "price": false}'),
    (PROBE, '{"volatilities": [true, 0.2]}'),
    ("/research/strategy/summary",
     '{"returns": [0.01, 0.02], "periods_per_year": true}'),
    ("/platform/reliability/health",
     '[{"component": "api", "healthy": 1}]'),
    # numeric strings are not numbers at the route boundary
    ("/risk/check", '{"quantity": "5", "price": 10}'),
    (PROBE, '{"volatilities": ["0.1", 0.2]}'),
    # non-finite numbers refused at the boundary, not downstream
    ("/risk/check", '{"quantity": Infinity, "price": 10}'),
    ("/risk/check", '{"quantity": 1, "price": NaN}'),
    (PROBE, '{"volatilities": [Infinity, 0.2]}'),
    ("/research/backtest/simulate",
     '{"signals": [NaN, 1], "asset_returns": [0.1, 0.2]}'),
    ("/research/alternative-data/validate-event",
     '{"source": "wire", "event_time": "2026-01-01T00:00:00Z",'
     ' "published_at": "2026-01-01T00:00:00Z", "category": "macro",'
     ' "sentiment": Infinity}'),
    # unknown fields are refused, never silently ignored
    ("/risk/check",
     '{"quantity": 1, "price": 10, "live_trading_authorized": true}'),
    (PROBE, '{"volatilities": [0.1, 0.2], "bogus": 1}'),
])
def test_route_models_refuse_coercion(monkeypatch, url, body):
    _env(monkeypatch)
    response = client.post(url, content=body, headers=JSON)
    assert response.status_code == 422, (url, body, response.text)


def test_route_models_still_accept_plain_numbers(monkeypatch):
    _env(monkeypatch)
    # Ints remain valid floats; the strict boundary is about type
    # confusion (bool/str), not about rejecting JSON integers.
    response = client.post("/risk/check", json={"quantity": 1, "price": 10},
                           headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["execution"] == "disabled"
    response = client.post(PROBE, json=BODY, headers=AUTH)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("url,body", [
    ("/research/alternative-data/validate-event",
     {"source": "x" * 5000, "event_time": "2026-01-01T00:00:00Z",
      "published_at": "2026-01-01T00:00:00Z", "category": "macro",
      "sentiment": 0.1}),
    ("/platform/reliability/health",
     [{"component": "x" * 5000, "healthy": True}]),
    ("/platform/agents/validate-task",
     {"role": "analyst", "objective": "x" * 20000}),
    ("/data/observations",
     {"dataset": "d", "record_key": "k", "source": "s",
      "event_time": "x" * 5000,
      "available_at": "2026-01-01T00:00:00Z", "payload": {}}),
    ("/data/audit",
     {"records": [{}], "as_of": "x" * 5000}),
])
def test_route_string_fields_are_bounded(monkeypatch, url, body):
    _env(monkeypatch)
    response = client.post(url, json=body, headers=AUTH)
    assert response.status_code == 422, (url, response.text[:200])


def test_peer_ivs_query_list_is_bounded(monkeypatch):
    _env(monkeypatch)
    query = "&".join(["peer_ivs=0.2"] * 1001)
    response = client.post(
        f"/research/options-iv?target_iv=0.25&{query}", headers=AUTH)
    assert response.status_code == 422, response.text[:200]
    response = client.post(
        "/research/options-iv?target_iv=inf&peer_ivs=0.2&peer_ivs=0.3",
        headers=AUTH)
    assert response.status_code == 422, response.text[:200]


def test_lead_lag_series_and_lag_are_bounded(monkeypatch):
    _env(monkeypatch)
    big = [0.1] * 100001
    response = client.post("/research/lead-lag",
                           json={"x": big, "y": big, "lag": 0},
                           headers=AUTH)
    assert response.status_code == 422, response.text[:200]
    response = client.post(
        "/research/lead-lag",
        json={"x": [1.0, 2.0, 3.0], "y": [1.0, 2.0, 3.0],
              "lag": 10 ** 12},
        headers=AUTH)
    assert response.status_code == 422, response.text[:200]
    response = client.post(
        "/research/lead-lag",
        content='{"x": [1.0, 2.0, 3.0], "y": [1.0, 2.0, 3.0],'
                ' "lag": true}',
        headers=JSON)
    assert response.status_code == 422, response.text[:200]


# --- admin token configuration ambiguity --------------------------------

def test_admin_tokens_duplicate_keys_fail_closed():
    raw = ('{"viewer": "viewer-token-0123456789ab",'
           ' "viewer": "second-token-0123456789ab"}')
    auth = AdminAuth.from_environment({"OSIRIS_ADMIN_TOKENS": raw})
    assert not auth.configured
    assert auth.resolve("Bearer viewer-token-0123456789ab") is None
    assert auth.resolve("Bearer second-token-0123456789ab") is None


def test_admin_previous_tokens_duplicate_keys_ignored():
    current = {"viewer": "viewer-token-0123456789ab"}
    previous_raw = ('{"viewer": "previous-token-0123456789",'
                    ' "viewer": "second-previous-0123456789"}')
    env = {
        "OSIRIS_ADMIN_TOKENS": json.dumps(current),
        "OSIRIS_ADMIN_TOKENS_PREVIOUS": previous_raw,
        "OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT": str(time.time() + 3600),
    }
    auth = AdminAuth.from_environment(env)
    # Current credential still works; the ambiguous previous map is
    # ignored whole rather than resolved last-wins.
    assert auth.configured
    assert auth.resolve("Bearer viewer-token-0123456789ab") == "viewer"
    assert auth.resolve("Bearer previous-token-0123456789") is None
    assert auth.resolve("Bearer second-previous-0123456789") is None
