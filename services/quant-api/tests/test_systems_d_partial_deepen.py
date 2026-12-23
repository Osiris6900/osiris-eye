"""Slice-D partial deepening: systems 9 / 10 / 16 / 17 (paper-only).

Each engine is a pure research_lab primitive behind an RBAC-gated
route; none promotes its system in the 70-system registry and none
authorises live trading, a licensed feed, or broker realism.
"""
import json
import math

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.research_lab import (
    execution_schedule,
    liquidity_score,
    order_book_analytics,
    walk_forward,
)

# --- System 9: order book analytics ------------------------------------

BIDS = [{"price": 99.0, "quantity": 10.0},
        {"price": 98.0, "quantity": 20.0}]
ASKS = [{"price": 101.0, "quantity": 30.0},
        {"price": 102.0, "quantity": 10.0}]


def test_order_book_known_values():
    out = order_book_analytics.evaluate_order_book(
        BIDS, ASKS, trade_quantity=35.0)
    assert out["mid_price"] == 100.0
    assert out["spread_bps"] == pytest.approx(200.0)
    assert out["microprice"] == pytest.approx(99.5)
    assert out["top_of_book_imbalance"] == pytest.approx(-0.5)
    assert out["depth_imbalance"] == pytest.approx(-1 / 7)
    band100 = out["depth_bands"][-1]
    assert band100 == {"band_bps": 100.0, "bid_quantity": 10.0,
                       "ask_quantity": 30.0}
    buy = out["walk_the_book"]["buy"]
    assert buy["vwap"] == pytest.approx(3540.0 / 35.0)
    assert buy["fully_filled"] is True and buy["levels_used"] == 2
    assert buy["slippage_vs_mid_bps"] == pytest.approx(800.0 / 7.0)
    sell = out["walk_the_book"]["sell"]
    assert sell["filled_quantity"] == 30.0
    assert sell["unfilled_quantity"] == 5.0
    assert sell["fully_filled"] is False
    assert sell["vwap"] == pytest.approx(2950.0 / 30.0)
    assert out["licensed_l2_l3_book"] is False
    assert out["live_trading_authorized"] is False


@pytest.mark.parametrize("bids,asks,kw", [
    ([{"price": 101.0, "quantity": 1.0}], ASKS, {}),          # crossed
    ([{"price": 98.0, "quantity": 1.0},
      {"price": 99.0, "quantity": 1.0}], ASKS, {}),           # unsorted
    ([{"price": True, "quantity": 1.0}], ASKS, {}),           # bool
    ([{"price": "99", "quantity": 1.0}], ASKS, {}),           # string
    ([{"price": 99.0, "quantity": math.nan}], ASKS, {}),      # NaN
    ([{"price": 99.0, "quantity": math.inf}], ASKS, {}),      # inf
    ([{"price": 99.0}], ASKS, {}),                            # missing key
    ([], ASKS, {}),
    (BIDS, ASKS, {"trade_quantity": 0}),
    (BIDS, ASKS, {"trade_quantity": "35"}),
])
def test_order_book_rejects_malformed(bids, asks, kw):
    with pytest.raises(ValueError):
        order_book_analytics.evaluate_order_book(bids, asks, **kw)


# --- System 10: execution schedule -------------------------------------

def test_schedule_vwap_twap_known_values():
    vwap = execution_schedule.plan_execution_schedule(
        100, [100, 300, 600], strategy="vwap")
    assert [s["quantity"] for s in vwap["slices"]] == [10, 30, 60]
    assert vwap["completes"] is True
    assert vwap["slices"][-1]["cumulative_fraction"] == 1.0
    twap = execution_schedule.plan_execution_schedule(
        10, [5, 5, 5], strategy="twap")
    assert [s["quantity"] for s in twap["slices"]] == [4, 3, 3]
    assert sum(s["quantity"] for s in twap["slices"]) == 10


def test_schedule_pov_may_not_complete_and_cap_breaches_flagged():
    pov = execution_schedule.plan_execution_schedule(
        100, [100, 100], strategy="pov", max_participation_rate=0.10)
    assert [s["quantity"] for s in pov["slices"]] == [10, 10]
    assert pov["completes"] is False and pov["unfilled_quantity"] == 80
    capped = execution_schedule.plan_execution_schedule(
        100, [10, 990], strategy="vwap", max_participation_rate=0.05)
    assert capped["participation_cap_breaches"] == 2
    assert capped["broker_realism_validated"] is False
    assert capped["live_trading_authorized"] is False


@pytest.mark.parametrize("total,volumes,kw", [
    (True, [100], {}), ("100", [100], {}), (100.0, [100], {}),
    (100, [], {}), (100, [0, 0], {"strategy": "vwap"}),
    (100, [100], {"strategy": "iceberg"}),
    (100, [100], {"strategy": "pov"}),               # rate required
    (100, [100], {"max_participation_rate": 1.5}),
    (100, [True], {}), (0, [100], {}),
])
def test_schedule_rejects_malformed(total, volumes, kw):
    with pytest.raises(ValueError):
        execution_schedule.plan_execution_schedule(total, volumes, **kw)


# --- System 16: liquidity score ----------------------------------------

def _obs(n=5):
    return [{"traded_value": 1_000_000.0, "absolute_return": 0.01,
             "spread_bps": 10.0, "displayed_depth_value": 2_000_000.0}
            for _ in range(n)]


def test_liquidity_known_values():
    out = liquidity_score.evaluate_liquidity(
        _obs(), order_value=1_000_000.0, max_participation_rate=0.10)
    assert out["median_amihud_ratio"] == pytest.approx(1e-8)
    assert out["depth_coverage_ratio"] == pytest.approx(2.0)
    assert out["days_to_liquidate"] == pytest.approx(10.0)
    assert out["component_scores"]["spread"] == pytest.approx(0.9)
    assert out["component_scores"]["depth_coverage"] == pytest.approx(1.0)
    assert out["composite_score"] == pytest.approx(
        100.0 * (0.9 + 1.0 + (1.0 - 9.0 / 19.0)) / 3.0)
    assert out["verdict"] == "liquid_for_order_size"
    assert out["fill_guaranteed"] is False
    assert out["live_trading_authorized"] is False


def test_liquidity_insufficient_and_illiquid():
    assert liquidity_score.evaluate_liquidity(
        _obs(3), order_value=1.0)["verdict"] == "insufficient_data"
    thin = [{"traded_value": 1_000.0, "absolute_return": 0.05,
             "spread_bps": 200.0, "displayed_depth_value": 0.0}
            for _ in range(5)]
    out = liquidity_score.evaluate_liquidity(thin, order_value=1_000_000.0)
    assert out["verdict"] == "illiquid_for_order_size"
    assert out["composite_score"] == pytest.approx(0.0)


@pytest.mark.parametrize("obs,kw", [
    ([], {"order_value": 1.0}),
    (_obs(), {"order_value": 0}),
    (_obs(), {"order_value": "100"}),
    (_obs(), {"order_value": 1.0, "max_participation_rate": 2.0}),
    ([{**_obs(1)[0], "spread_bps": True}], {"order_value": 1.0}),
    ([{**_obs(1)[0], "spread_bps": math.nan}], {"order_value": 1.0}),
    ([{**_obs(1)[0], "extra": 1}], {"order_value": 1.0}),
    ([{"traded_value": 1.0}], {"order_value": 1.0}),
])
def test_liquidity_rejects_malformed(obs, kw):
    with pytest.raises(ValueError):
        liquidity_score.evaluate_liquidity(obs, **kw)


# --- System 17: walk-forward -------------------------------------------

def test_walk_forward_expanding_with_purge_known_folds():
    out = walk_forward.plan_walk_forward(
        100, train_size=40, test_size=10, purge=5)
    assert out["fold_count"] == 5
    assert [f["test_start"] for f in out["folds"]] == [45, 55, 65, 75, 85]
    assert out["folds"][0]["train_end"] == 40
    assert out["folds"][-1]["train_observations"] == 80
    assert out["test_coverage_fraction"] == pytest.approx(0.5)
    assert out["leakage_free_geometry"] is True
    assert out["live_trading_authorized"] is False


def test_walk_forward_rolling_embargo_and_insufficient_history():
    rolling = walk_forward.plan_walk_forward(
        100, train_size=40, test_size=10, mode="rolling")
    assert [f["train_start"] for f in rolling["folds"]] == \
        [0, 10, 20, 30, 40, 50]
    embargoed = walk_forward.plan_walk_forward(
        200, train_size=40, test_size=10, embargo=20, mode="rolling")
    assert embargoed["folds"][1]["train_start"] == 70
    assert embargoed["folds"][1]["test_start"] == 110
    short = walk_forward.plan_walk_forward(30, train_size=40, test_size=10)
    assert short["fold_count"] == 0
    assert short["verdict"] == "insufficient_history"


def test_score_decay_known_values():
    out = walk_forward.evaluate_score_decay([2.0, 2.0], [1.0, 0.5])
    assert out["mean_decay"] == pytest.approx(1.25)
    assert out["retention_ratio"] == pytest.approx(0.375)
    assert out["folds_test_below_train"] == 2
    assert out["strategy_validated"] is False
    zero = walk_forward.evaluate_score_decay([0.0], [1.0])
    assert zero["retention_ratio"] is None


@pytest.mark.parametrize("args,kw", [
    ((100,), {"train_size": True, "test_size": 10}),
    ((100,), {"train_size": 40, "test_size": 0}),
    ((100,), {"train_size": 40, "test_size": 10, "purge": -1}),
    ((100,), {"train_size": 40, "test_size": 10, "mode": "kfold"}),
    ((100,), {"train_size": 40, "test_size": 10, "step": 0}),
    (("100",), {"train_size": 40, "test_size": 10}),
])
def test_walk_forward_rejects_malformed(args, kw):
    with pytest.raises(ValueError):
        walk_forward.plan_walk_forward(*args, **kw)


@pytest.mark.parametrize("train,test", [
    ([1.0], [1.0, 2.0]), ([True], [1.0]), ([math.inf], [1.0]),
    (["1"], [1.0]), ([], []),
])
def test_score_decay_rejects_malformed(train, test):
    with pytest.raises(ValueError):
        walk_forward.evaluate_score_decay(train, test)


# --- RBAC routes --------------------------------------------------------

BASE = "/api/v1/intelligence/systems-d"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-d"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-d"}
ENDPOINTS = ["/order-book", "/execution-schedule", "/liquidity",
             "/walk-forward"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-d",
        "analyst": "fixture-analyst-token-d"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_before_validation_and_anonymous_401(client, endpoint):
    garbage = {"bids": True}  # would 422 for an analyst
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def test_analyst_evaluations_succeed_paper_only(client):
    cases = [
        ("/order-book", {"bids": BIDS, "asks": ASKS,
                         "trade_quantity": 35.0}, 9),
        ("/execution-schedule",
         {"total_quantity": 100, "interval_volumes": [100, 300, 600]}, 10),
        ("/liquidity", {"observations": _obs(),
                        "order_value": 1_000_000.0}, 16),
        ("/walk-forward",
         {"n_observations": 100, "train_size": 40, "test_size": 10,
          "purge": 5, "train_scores": [2.0], "test_scores": [1.0]}, 17),
    ]
    for endpoint, payload, system in cases:
        response = client.post(BASE + endpoint, json=payload,
                               headers=ANALYST)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["system"] == system
        assert body["live_trading_authorized"] is False
        assert body["paper_only"] is True
        assert body["role"] == "analyst"
    # Unknown fields are rejected, never silently ignored.
    response = client.post(BASE + "/order-book", headers=ANALYST, json={
        "bids": BIDS, "asks": ASKS, "live": True})
    assert response.status_code == 422
