"""Quant 2217 slice: freshness budgets and feed-gate coercion fail closed.

Paper-only. An unbounded stored freshness budget (e.g. ``1e1000`` seconds,
which ``float()`` turns into ``inf``) made every stale mark "fresh" on the
paper order path, while the observation bridge and execution gate already
cap age at one day and future skew at one hour. The canonical ledger must
enforce the same caps at initialization and when reading a stored policy.
"""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from osiris_api import paper_execution as ledger
from osiris_api.authorized_feeds import (
    FeedAdapterRejection,
    SyntheticAuthorizedAdapter,
    ingest_adapter_ticks,
)
from osiris_api.market_feed_gate import MarketObservation, validate_market_observation

NOW = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)
BASE = MarketObservation("BTCUSD", 100.0, 1000, 1100, True, True, "approved-vendor")


def _db(monkeypatch, tmp_path, name):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / name))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)


@pytest.mark.parametrize("age,skew", [
    ("86401", "60"), ("1e1000", "60"), ("300", "3601"), ("300", "1e1000"),
])
def test_initialize_rejects_unbounded_freshness_budget(monkeypatch, tmp_path, age, skew):
    _db(monkeypatch, tmp_path, "paper.sqlite3")
    with pytest.raises(ValueError, match="invalid_freshness_bounds"):
        ledger.initialize_paper_account("1000", None, age, skew)


def test_initialize_accepts_freshness_budget_at_caps(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path, "paper.sqlite3")
    result = ledger.initialize_paper_account("1000", None, "86400", "3600")
    assert result["mode"] == "paper_only"
    assert result["live_execution"] is False


@pytest.mark.parametrize("age,skew", [
    ("1e1000", "60"), ("86401", "60"), ("300", "1e1000"), ("300", "3601"),
    ("garbage", "60"), ("NaN", "60"), ("-5", "60"), ("300", "-5"),
    ("0", "60"), (None, "60"),
])
def test_stored_unbounded_policy_is_never_fresh(age, skew):
    account = {"max_market_age_seconds": age, "max_future_skew_seconds": skew}
    # Ancient observation and far-future observation both fail closed,
    # and a corrupt stored policy rejects instead of crashing.
    assert ledger._fresh(account, "2020-01-01T00:00:00+00:00",
                         "2026-11-08T12:00:00+00:00") is False
    assert ledger._fresh(account, "2030-01-01T00:00:00+00:00",
                         "2026-11-08T12:00:00+00:00") is False


def test_account_valuation_rejects_unbounded_policy():
    account = {"cash": "1000", "realized_pnl": "0", "unrealized_pnl": "0",
               "positions": [], "marks": []}
    with pytest.raises(ValueError, match="invalid_valuation_policy"):
        ledger.account_valuation(account, now=NOW, max_age_seconds=1e12)
    with pytest.raises(ValueError, match="invalid_valuation_policy"):
        ledger.account_valuation(account, now=NOW, max_future_skew_seconds=1e12)


@pytest.mark.parametrize("field,value", [
    ("authenticated", "false"), ("authenticated", 1),
    ("entitled", "true"), ("entitled", 1),
])
def test_market_observation_trust_flags_are_not_coerced(field, value):
    ok, _reason = validate_market_observation(
        replace(BASE, **{field: value}), decision_time_ms=1200)
    assert ok is False


@pytest.mark.parametrize("field,value", [("symbol", None), ("symbol", 123),
                                         ("source", None), ("source", 123)])
def test_market_observation_identity_types_reject_not_crash(field, value):
    ok, reason = validate_market_observation(
        replace(BASE, **{field: value}), decision_time_ms=1200)
    assert ok is False
    assert reason == "missing_instrument_or_source"


def test_market_observation_unbounded_budgets_cannot_disable_checks():
    # A huge age budget must not declare an ancient observation fresh.
    ok, _ = validate_market_observation(
        BASE, decision_time_ms=10**12, max_age_ms=10**15)
    assert ok is False
    # A huge skew budget must not admit a far-future receipt.
    ok, _ = validate_market_observation(
        replace(BASE, event_time_ms=10**12, received_time_ms=10**12),
        decision_time_ms=1200, max_future_skew_ms=10**15)
    assert ok is False
    assert validate_market_observation(
        BASE, decision_time_ms=1200, max_age_ms=86_400_001)[0] is False
    assert validate_market_observation(
        BASE, decision_time_ms=1200, max_future_skew_ms=3_600_001)[0] is False


def _adapter():
    return SyntheticAuthorizedAdapter(
        seed="quant-2217", symbols=["BTC-USD"],
        start=datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc),
        step_seconds=60, count=4,
    )


@pytest.mark.parametrize("instruments", [
    "BTC-USD", [123], [None], ["BTC-USD"] * 1001, [],
    (item for item in ["BTC-USD"]),
])
def test_ingest_instruments_must_be_bounded_string_list(instruments):
    with pytest.raises(FeedAdapterRejection, match="instruments_required_bounded"):
        ingest_adapter_ticks(_adapter(), instruments=instruments, now=NOW)
