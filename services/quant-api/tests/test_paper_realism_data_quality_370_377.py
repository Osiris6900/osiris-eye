"""#370/#377 remaining-gap regressions.

Paper realism: stale-book / zero-latency scenarios reject, and the keyless
paper pipeline defaults to the conservative fee/slippage floor instead of
zero. Data quality: non-positive prices, same-source duplicate
observations, sequence gaps/regressions and small-batch outliers fail
closed. Offline fixtures only; nothing here is venue calibration, a
licensed feed, or live-trading authorization.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from osiris_api import paper_execution as ledger
from osiris_api.paper_execution_realism import evaluate_scenario, scenario_order_terms
from osiris_api.paper_pipeline import PipelineRequest, run_paper_pipeline
from osiris_api.public_market_data import CoinbasePublicMarketDataAdapter
from osiris_api.research_lab import quality

AS_OF = "2026-12-19T00:00:10Z"
EVENT = "2026-12-19T00:00:05Z"


def rec(value=100.0, **kw):
    base = {"value": value, "event_time": EVENT,
            "source": "feed-a", "symbol": "AAA"}
    base.update(kw)
    return base


# --- #377 data quality -------------------------------------------------------

@pytest.mark.parametrize("value", [0, 0.0, -5, -0.01])
def test_non_positive_market_value_fails_closed(value):
    out = quality.score([rec(value, id=1)], AS_OF)
    assert not out["pass"] and out["invalid"] == 1
    assert out["rejections"] == [{"index": 0, "reasons": ["invalid_value"]}]
    assert out["live_trading_authorized"] is False


def test_same_source_duplicate_observation_under_new_id_rejected():
    out = quality.score([rec(id=1), rec(id=2)], AS_OF)
    assert not out["pass"] and out["duplicates"] == 1
    # Same value from a different source remains corroboration.
    ok = quality.score([rec(id=1), rec(id=2, source="feed-b")], AS_OF)
    assert ok["pass"]


def test_sequence_gap_is_missing_observation_and_fails():
    out = quality.score(
        [rec(seq=1), rec(seq=3, event_time="2026-12-19T00:00:06Z")], AS_OF)
    assert not out["pass"] and out["missing_sequences"] == 1
    assert {"index": 1, "reasons": ["sequence_gap"]} in out["rejections"]
    contiguous = quality.score(
        [rec(seq=1), rec(seq=2, event_time="2026-12-19T00:00:06Z")], AS_OF)
    assert contiguous["pass"] and contiguous["missing_sequences"] == 0


def test_huge_sequence_gap_counted_arithmetically():
    out = quality.score(
        [rec(seq=1), rec(seq=10**12, event_time="2026-12-19T00:00:06Z")],
        AS_OF)
    assert not out["pass"] and out["missing_sequences"] == 10**12 - 2


def test_sequence_time_regression_fails():
    out = quality.score(
        [rec(seq=1, event_time="2026-12-19T00:00:06Z"), rec(seq=2)], AS_OF)
    assert not out["pass"] and out["sequence_regressions"] == 1


def test_small_batch_outlier_cannot_hide_below_group_floor():
    recs = [rec(100.0, id=1),
            rec(100.0, id=2, event_time="2026-12-19T00:00:06Z"),
            rec(100000.0, id=3, event_time="2026-12-19T00:00:07Z")]
    out = quality.score(recs, AS_OF)
    assert not out["pass"] and out["outliers"] == 1
    calm = [rec(100.0, id=1),
            rec(101.0, id=2, event_time="2026-12-19T00:00:06Z"),
            rec(102.0, id=3, event_time="2026-12-19T00:00:07Z")]
    assert quality.score(calm, AS_OF)["pass"]


# --- #370 paper realism ------------------------------------------------------

def buy(**kw):
    base = {"asset_class": "crypto", "side": "BUY", "quantity": "1",
                "reference_price": "100", "displayed_depth_quantity": "100",
                "available_cash": "1000"}
    return evaluate_scenario(**{**base, **kw})


def test_stale_book_and_zero_latency_scenarios_reject():
    stale = buy(book_age_ms=5001, latency_ms=250)
    assert stale["outcome"] == "rejected"
    assert stale["reason"] == "book_stale_beyond_profile_max_age"
    instant = buy(book_age_ms=100, latency_ms=0)
    assert instant["outcome"] == "rejected"
    assert instant["reason"] == "latency_below_profile_minimum"
    fresh = buy(book_age_ms=5000, latency_ms=250)
    assert fresh["outcome"] == "filled"
    assert fresh["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        buy(book_age_ms=True)
    with pytest.raises(ValueError):
        buy(latency_ms=-1)


def test_scenario_terms_refuse_tampered_stale_book():
    scenario = buy(book_age_ms=100, latency_ms=250)
    assert scenario_order_terms(scenario)["live_trading_authorized"] is False
    scenario["book_age_ms"] = 999_999
    with pytest.raises(ValueError, match="stale"):
        scenario_order_terms(scenario)


NOW = datetime(2026, 11, 13, 12, 0, 10, tzinfo=UTC)


def _records():
    return [{"symbol": "BTC-USD",
                 "event_time": (NOW.replace(second=0)
                             - timedelta(minutes=4 - i)).isoformat(),
                 "available_at": NOW.isoformat(), "open": 100.0 + i,
                 "high": 100.0 + i, "low": 100.0 + i, "close": 100.0 + i,
                 "volume": 10.0} for i in range(4)]


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB",
                       str(tmp_path / "paper.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    ledger.initialize_paper_account("100000")


def test_pipeline_defaults_to_conservative_floor_not_zero(account):
    assert PipelineRequest().fee is None
    assert PipelineRequest().slippage_bps is None
    with patch.object(CoinbasePublicMarketDataAdapter, "fetch_bars",
                      return_value=_records()):
        result = run_paper_pipeline(quantity="1", now=NOW)
    market = result["market"]
    assert market["fee_source"] == "conservative_floor_default"
    assert market["slippage_source"] == "conservative_floor_default"
    assert Decimal(market["slippage_bps"]) == Decimal(15)
    assert Decimal(market["fee"]) > 0
    assert market["realism"]["assumptions_below_conservative_floor"] is False
    assert market["feed_provenance"]["licensed"] is False
    assert result["live_trading_authorized"] is False
    assert result["order"]["status"] == "filled"


def test_pipeline_explicit_zero_is_flagged_not_hidden(account):
    with patch.object(CoinbasePublicMarketDataAdapter, "fetch_bars",
                      return_value=_records()):
        result = run_paper_pipeline(quantity="1", fee="0",
                                    slippage_bps="0", now=NOW)
    market = result["market"]
    assert market["fee_source"] == "caller_explicit"
    assert market["realism"]["assumptions_below_conservative_floor"] is True
