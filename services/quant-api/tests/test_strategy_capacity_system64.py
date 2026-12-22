"""System 64 Strategy Capacity Engine: math, decay, breaches, RBAC.

Paper/research estimate only: capacity_is_calibrated stays false and
live_trading_authorized stays false on every response.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.research_lab.router import router as research_router
from osiris_api.research_lab.strategy_capacity import strategy_capacity

TOKENS = {"viewer": "fixture-viewer-token",
          "analyst": "fixture-analyst-token"}
VIEWER = {"Authorization": f"Bearer {TOKENS['viewer']}"}
ANALYST = {"Authorization": f"Bearer {TOKENS['analyst']}"}

# A: capacity = 0.10 * 1_000_000 * 5 / 0.5 = 1_000_000 (binding)
# B: capacity = 0.20 * 4_000_000 * 5 / 0.5 = 8_000_000
_INSTRUMENTS = [
    {"instrument": "AAA", "weight": 0.5, "adv_notional": 1_000_000,
     "volatility_bps": 100, "spread_bps": 10,
     "participation_limit": 0.10, "horizon_days": 5},
    {"instrument": "BBB", "weight": 0.5, "adv_notional": 4_000_000,
     "volatility_bps": 50, "spread_bps": 4,
     "participation_limit": 0.20, "horizon_days": 5},
]
_KW = {"current_aum": 500_000, "gross_alpha_bps": 80,
       "impact_coefficient": 0.5, "min_net_alpha_bps": 10}


def test_capacity_math_and_binding_instrument():
    result = strategy_capacity(_INSTRUMENTS, **_KW)
    assert result["capacity_aum"] == 1_000_000
    assert result["binding_instrument"] == "AAA"
    assert result["capacity_utilization"] == 0.5
    assert result["participation_breaches"] == []
    assert result["verdict"] == "within_capacity"
    assert result["capacity_is_calibrated"] is False
    assert result["paper_only"] is True
    assert result["live_trading_authorized"] is False
    assert result["recommended_max_aum"] <= result["capacity_aum"]


def test_participation_breach_named_and_verdict_exceeds():
    result = strategy_capacity(_INSTRUMENTS,
                               **{**_KW, "current_aum": 2_000_000})
    assert result["participation_breaches"] == ["AAA"]
    assert result["verdict"] == "exceeds_capacity"
    row = result["per_instrument"][0]
    assert row["participation_at_current_aum"] == pytest.approx(0.20)
    assert row["participation_breached"] is True


def test_capacity_decay_curve_monotonic():
    result = strategy_capacity(_INSTRUMENTS, **_KW)
    nets = [p["estimated_net_alpha_bps"]
            for p in result["capacity_decay_curve"]]
    costs = [p["estimated_cost_bps"]
             for p in result["capacity_decay_curve"]]
    assert nets == sorted(nets, reverse=True)
    assert costs == sorted(costs)
    assert len(set(nets)) == len(nets)  # strictly decaying


def test_alpha_floor_caps_recommended_aum_below_participation_capacity():
    # Tiny gross alpha: impact erases it long before participation binds.
    result = strategy_capacity(
        _INSTRUMENTS, current_aum=0, gross_alpha_bps=12,
        impact_coefficient=1.0, min_net_alpha_bps=10)
    assert result["alpha_capacity_aum"] is not None
    assert result["recommended_max_aum"] == result["alpha_capacity_aum"]
    assert result["recommended_max_aum"] < result["capacity_aum"]


def test_no_headroom_fails_closed_to_zero_recommended():
    result = strategy_capacity(
        _INSTRUMENTS, current_aum=0, gross_alpha_bps=1,
        impact_coefficient=0.5, min_net_alpha_bps=10)
    assert result["alpha_capacity_aum"] == 0.0
    assert result["recommended_max_aum"] == 0.0
    assert result["verdict"] == "exceeds_capacity"


@pytest.mark.parametrize("mutate", [
    lambda rows, kw: rows.clear(),
    lambda rows, kw: rows[0].update(weight=True),
    lambda rows, kw: rows[0].update(adv_notional=float("nan")),
    lambda rows, kw: rows[0].update(adv_notional=float("inf")),
    lambda rows, kw: rows[0].update(adv_notional=-5),
    lambda rows, kw: rows[0].update(weight="0.5"),
    lambda rows, kw: rows[0].update(instrument=" AAA"),
    lambda rows, kw: rows[1].update(instrument="AAA"),
    lambda rows, kw: rows[0].update(weight=0.9),  # weights sum > 1
    lambda rows, kw: rows[0].update(participation_limit=0),
    lambda rows, kw: rows[0].update(extra_field=1),
    lambda rows, kw: rows[0].pop("spread_bps"),
    lambda kw_rows, kw: kw.update(current_aum=-1),
    lambda rows, kw: kw.update(impact_coefficient=float("nan")),
])
def test_invalid_inputs_fail_closed(mutate):
    import copy
    rows = copy.deepcopy(_INSTRUMENTS)
    kw = dict(_KW)
    mutate(rows, kw)
    with pytest.raises(ValueError):
        strategy_capacity(rows, **kw)


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    app = FastAPI()
    app.include_router(research_router)
    return TestClient(app, raise_server_exceptions=False)


_BODY = {"instruments": _INSTRUMENTS, **_KW}
_URL = "/research-lab/gated/strategy-capacity"


def test_endpoint_analyst_ok_viewer_403_before_validation(client):
    ok = client.post(_URL, json=_BODY, headers=ANALYST)
    assert ok.status_code == 200
    assert ok.json()["capacity_aum"] == 1_000_000
    assert ok.json()["live_trading_authorized"] is False
    # Viewer denied even with a malformed body (403 before validation).
    denied = client.post(_URL, json={"bogus": True}, headers=VIEWER)
    assert denied.status_code == 403


def test_endpoint_anon_401_and_unknown_field_422(client):
    assert client.post(_URL, json=_BODY).status_code == 401
    bad = client.post(_URL, json={**_BODY, "surprise": 1},
                      headers=ANALYST)
    assert bad.status_code == 422
    missing = client.post(_URL, json={"instruments": _INSTRUMENTS},
                          headers=ANALYST)
    assert missing.status_code == 422


def test_endpoint_unconfigured_auth_503(monkeypatch):
    monkeypatch.delenv("OSIRIS_ADMIN_TOKENS", raising=False)
    app = FastAPI()
    app.include_router(research_router)
    resp = TestClient(app, raise_server_exceptions=False).post(
        _URL, json=_BODY, headers=ANALYST)
    assert resp.status_code == 503
