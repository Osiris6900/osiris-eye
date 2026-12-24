"""Team D PAPER/DATA sweep regressions (#370 #377 #386 #389 #395 #396).

Offline/paper-only: no broker fills, no calibration claim, calendar is not
licensed-labelled. live_trading_authorized stays False everywhere.
"""
from datetime import date, datetime, timedelta, timezone

import pytest

from osiris_api.exchange_calendar import ExchangeCalendarStore, normalize_record
from osiris_api.feed_quality_gate import FeedObservation, validate_observation
from osiris_api.paper_execution_realism import evaluate_scenario
from osiris_api.prod_services import (
    attribution_service, calendar_service, liquidity_service, tca_service)

NOW = datetime(2026, 12, 24, tzinfo=timezone.utc)


def test_370_huge_notional_fee_exact_not_crash():
    out = evaluate_scenario(
        asset_class="crypto", side="BUY", quantity="1e15",
        reference_price="1e15", displayed_depth_quantity="1e15",
        available_cash="1e15", allow_partial=True)
    # Cash cannot cover it: rejected, never an InvalidOperation crash and
    # never a financed/negative balance.
    assert out["outcome"] == "rejected"
    assert out["live_trading_authorized"] is False
    sell = evaluate_scenario(
        asset_class="equity", side="SELL", quantity="1e15",
        reference_price="1e15", displayed_depth_quantity="1e15",
        held_quantity="1e15", allow_partial=True)
    assert sell["outcome"] in ("filled", "partially_filled")
    assert float(sell["fee"]) > 0


def test_377_padded_identity_and_unbounded_max_age_rejected():
    obs = FeedObservation(" feed-a", "BTC", NOW, NOW, 100.0, True, True)
    assert validate_observation(obs, now=NOW).reason == "invalid_identity"
    obs = FeedObservation("feed-a", "BTC", NOW, NOW, 100.0, True, True)
    assert validate_observation(obs, now=NOW).accepted
    stale = FeedObservation(
        "feed-a", "BTC", NOW - timedelta(days=365),
        NOW - timedelta(days=365), 100.0, True, True)
    decision = validate_observation(stale, now=NOW, max_age_seconds=1e18)
    assert not decision.accepted and decision.reason == "invalid_max_age"


def test_386_calendar_edges_fail_closed_not_crash():
    with pytest.raises(ValueError):
        normalize_record({
            "venue": "XNYS", "timezone": "America/New_York",
            "calendar_date": "9999-12-31",
            "sessions": [{"open": "20:00", "close": "02:00"}]})
    with pytest.raises(ValueError):
        normalize_record({
            "venue": "XNYS", "timezone": "UTC",
            "calendar_date": "2026-12-24", "source": "a\nb", "sessions": []})
    store = ExchangeCalendarStore(":memory:")
    for at in ("9999-12-31T00:00:00Z", "0001-01-01T00:00:00Z"):
        out = store.status("XNYS", at)
        assert out["is_open"] is False
        assert out["schedule_verified"] is False
        assert out["live_trading_authorized"] is False


def test_386_next_open_day_search_bounded():
    holidays = {date(2026, 1, 1) + timedelta(days=i) for i in range(4000)}
    with pytest.raises(ValueError):
        calendar_service.next_open_day(date(2026, 1, 1), holidays, "XNYS")
    out = calendar_service.next_open_day(date(2026, 12, 24), set(), " XNYS ")
    assert out["exchange"] == "XNYS" and out["live_trading_authorized"] is False


def test_389_tca_impact_bps_overflow_rejected():
    with pytest.raises(ValueError):
        tca_service.tca_estimate(1, 1, 1e308, k=1)
    out = tca_service.tca_estimate(10, 1000, 0.02)
    assert out["calibrated"] is False
    assert out["live_trading_authorized"] is False


def test_395_attribution_periods_bounded():
    period = {"wp": {"A": 1}, "wb": {"A": 1},
              "rp": {"A": 0.1}, "rb": {"A": 0.1}}
    with pytest.raises(ValueError):
        attribution_service.brinson_multi_period([period] * 1201)
    out = attribution_service.brinson_multi_period([period])
    assert out["live_trading_authorized"] is False


def test_396_amihud_zero_volume_exclusion_disclosed():
    out = liquidity_service.amihud_with_cache(
        [0.01] * 10, [0] * 9 + [100], ttl=0)
    assert out["observations"] == 10
    assert out["observations_used"] == 1
    assert out["zero_volume_excluded"] == 9
    assert out["coverage"] == pytest.approx(0.1)
    cached = liquidity_service.amihud_with_cache(
        [0.01] * 10, [0] * 9 + [100], ttl=60)
    assert cached["cached"] is True
    assert cached["zero_volume_excluded"] == 9
    assert cached["live_trading_authorized"] is False
