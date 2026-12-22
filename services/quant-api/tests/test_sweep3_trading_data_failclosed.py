"""TEAM 3 trading/data sweep regressions (#396 #395 #389 #388 #386 #377 #370).

Offline fixtures only. Paper-only: nothing here is licensed data, a
calibration, independent sign-off, or live-trading authorization.
"""
from datetime import date, timedelta

import pytest

from osiris_api.paper_execution_realism import (
    evaluate_scenario, scenario_order_terms)
from osiris_api.phase10_systems import (
    analyze_execution_quality, simulate_systemic_stress)
from osiris_api.research import estimated_one_way_cost
from osiris_api.research_lab import attribution, calendar, quality, risk, tca

HUGE = 10 ** 400


# #396 liquidity cost primitive: no bool laundering, no infinite cost.
def test_one_way_cost_strict_and_finite():
    assert estimated_one_way_cost(0.02, 0.01) == pytest.approx(0.03)
    for bad in [(True, 0.0), ("0.01", 0.0), (HUGE, 0.0), (1e308, 1e308)]:
        with pytest.raises(ValueError):
            estimated_one_way_cost(*bad)


# #389 research TCA: huge ints and overflow fail closed, never inf/crash.
def test_research_tca_overflow_fail_closed():
    with pytest.raises(ValueError):
        tca.square_root_impact(HUGE, 1, 0.1)
    with pytest.raises(ValueError):
        tca.square_root_impact(1e308, 1.0, 1e308)
    with pytest.raises(ValueError):
        tca.estimate(1e308, 1.0, 1e308, 1e308)
    out = tca.estimate(10, 1000, 0.02, 100)
    assert out["calibrated"] is False
    assert out["live_trading_authorized"] is False


# #389 fill TCA: overflow, duplicate spelling, instrument fragmentation.
def _trade(**kw):
    base = {"trade_id": "t1", "instrument": "AAPL", "filled_quantity": 10,
            "arrival_price": 100, "average_fill_price": 101, "side": "buy"}
    base.update(kw)
    return base


def test_fill_tca_overflow_and_identity_normalisation():
    with pytest.raises(ValueError):
        analyze_execution_quality([_trade(filled_quantity=HUGE)])
    with pytest.raises(ValueError):
        analyze_execution_quality([_trade(filled_quantity=1e308,
                                          arrival_price=1e308,
                                          average_fill_price=1e308)])
    with pytest.raises(ValueError):
        analyze_execution_quality([_trade(), _trade(trade_id=" t1 ")])
    out = analyze_execution_quality(
        [_trade(), _trade(trade_id="t2", instrument=" aapl ")])
    assert list(out["instruments"]) == ["AAPL"]
    assert out["instruments"]["AAPL"]["trade_count"] == 2
    assert out["live_trading_authorized"] is False


# #388 systemic stress: unshocked exposure is missing data, not 0%.
def test_systemic_stress_fail_closed():
    out = simulate_systemic_stress(
        [{"factor": "equity", "exposure": 100}], {"equity": -0.2}, 100)
    assert out["stressed_nav"] == pytest.approx(80)
    assert out["live_trading_authorized"] is False
    with pytest.raises(ValueError):  # credit exposure has no shock
        simulate_systemic_stress(
            [{"factor": "equity", "exposure": 100},
             {"factor": "credit", "exposure": 100}], {"equity": -0.2}, 100)
    with pytest.raises(ValueError):  # shock for unexposed factor
        simulate_systemic_stress(
            [{"factor": "equity", "exposure": 100}],
            {"equity": -0.2, "rates": -0.1}, 100)
    with pytest.raises(ValueError):  # empty is no-data, not zero loss
        simulate_systemic_stress([], {}, 100)
    with pytest.raises(ValueError):  # overflow
        simulate_systemic_stress(
            [{"factor": "equity", "exposure": 1e308}], {"equity": 1e308}, 1)
    with pytest.raises(ValueError):  # huge int, not a crash
        risk.stress({"A": HUGE}, {"A": -0.1})
    with pytest.raises(ValueError):
        risk.historical_var([HUGE], 0.95)


# #395 attribution: unknown/duplicate/non-string segments fail closed.
def test_brinson_segment_identity():
    out = attribution.brinson({"A": 1.0}, {"A": 1.0},
                              {"A": 0.1}, {"A": 0.05})
    assert out["total_active"] == pytest.approx(0.05)
    with pytest.raises(ValueError):  # return for unweighted segment
        attribution.brinson({"A": 1.0}, {"A": 1.0},
                            {"A": 0.1, "ZZZ": 9.0}, {"A": 0.05})
    with pytest.raises(ValueError):  # non-string segment key
        attribution.brinson({1: 1.0}, {1: 1.0}, {1: 0.1}, {1: 0.0})
    with pytest.raises(ValueError):  # duplicate after normalisation
        attribution.brinson({"A": 0.5, " A ": 0.5}, {"A": 1.0},
                            {"A": 0.1}, {"A": 0.0})


# #386 calendar: all-closed holiday set fails in bounded time.
def test_calendar_search_bounded():
    start = date(2026, 12, 18)
    holidays = {start + timedelta(days=i) for i in range(1, 4000)}
    with pytest.raises(ValueError):
        calendar.next_business_day(start, holidays)
    past = {start - timedelta(days=i) for i in range(1, 4000)}
    with pytest.raises(ValueError):
        calendar.previous_business_day(start, past)
    assert calendar.next_business_day(date(2026, 12, 18), set()) == \
        date(2026, 12, 21)


# #377 data quality: numeric id spellings are one identity.
def _rec(**kw):
    base = {"value": 100.0, "event_time": "2026-12-19T00:00:05Z",
            "source": "feed-a", "symbol": "AAA", "id": 1}
    base.update(kw)
    return base


def test_quality_numeric_id_duplicate_cannot_hide():
    as_of = "2026-12-19T00:00:10Z"
    for other_id in (1.0, "1", " 01 "):
        out = quality.score(
            [_rec(), _rec(id=other_id,
                          event_time="2026-12-19T00:00:06Z")], as_of)
        assert not out["pass"] and out["duplicates"] == 1, other_id
    # A container id cannot identify a record; identity falls back to the
    # observation key, so the same instant/value is still a duplicate.
    out = quality.score([_rec(id=[1]), _rec(id=[1])], as_of)
    assert not out["pass"] and out["duplicates"] == 1
    assert quality.score([_rec()], as_of, require_provenance=True)["pass"]


# #370 paper realism: cap participation cannot evade the impact charge.
def test_scenario_terms_reject_impact_evasion():
    scenario = evaluate_scenario(
        asset_class="equity", side="BUY", quantity="10",
        reference_price="100", displayed_depth_quantity="100",
        available_cash="100000")
    assert scenario["participation_bps"] == "1000"
    assert scenario_order_terms(scenario)["live_trading_authorized"] is False
    tampered = dict(scenario)
    # Barely above the 10bps half-spread floor, notional kept consistent:
    # previously accepted despite claiming cap-level participation.
    tampered.update(execution_price="100.105", adverse_bps="10.5",
                    notional="1001.05")
    with pytest.raises(ValueError, match="below_profile_impact"):
        scenario_order_terms(tampered)
