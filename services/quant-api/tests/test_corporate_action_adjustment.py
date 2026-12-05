"""Offline split-factor tests. No paper book is written and no vendor is called."""
from __future__ import annotations

import pytest

from osiris_api.corporate_action_adjustment import adjust_historical_print
from osiris_api.instrument_master import InstrumentMasterStore

INSTRUMENT = "equity:XNYS:AAPL"


def _store(tmp_path) -> InstrumentMasterStore:
    store = InstrumentMasterStore(str(tmp_path / "instruments.sqlite3"))
    store.put({
        "asset_class": "equity",
        "venue": "XNYS",
        "symbol": "AAPL",
        "quote_currency": "USD",
        "timezone": "America/New_York",
        "session_type": "exchange",
        "tick_size": "0.01",
        "lot_size": "1",
    }, effective_at="2020-01-01T00:00:00Z")
    return store


def test_pre_split_print_is_divided_and_the_book_is_untouched(tmp_path):
    store = _store(tmp_path)
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "split",
        "effective_at": "2024-06-01T00:00:00Z",
        "ratio": "2",
    })
    adjusted = adjust_historical_print(
        store,
        instrument_id=INSTRUMENT,
        price="100.05",
        event_time="2024-05-01T15:00:00Z",
        as_of="2024-06-02T15:00:00Z",
    )
    assert adjusted["raw_price"] == "100.05"
    assert adjusted["adjusted_price"] == "50.025"
    assert adjusted["split_factor"] == "2"
    assert adjusted["price_basis"] == "split_adjusted_after_print"
    assert adjusted["splits_applied"][0]["ratio"] == "2"
    assert adjusted["paper_position_adjusted"] is False
    assert adjusted["total_return_applied"] is False
    assert adjusted["vendor_rights_verified"] is False
    assert adjusted["live_orders_enabled"] is False


def test_print_on_or_after_the_split_keeps_the_exchange_price(tmp_path):
    store = _store(tmp_path)
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "split",
        "effective_at": "2024-06-01T00:00:00Z",
        "ratio": "2",
    })
    for event in ("2024-06-01T00:00:00Z", "2024-06-02T15:00:00Z"):
        adjusted = adjust_historical_print(
            store,
            instrument_id=INSTRUMENT,
            price="50.025",
            event_time=event,
            as_of="2024-06-03T15:00:00Z",
        )
        assert adjusted["adjusted_price"] == "50.025"
        assert adjusted["split_factor"] == "1"
        assert adjusted["splits_applied"] == []
        assert adjusted["price_basis"] == "as_printed"


def test_future_split_is_not_visible(tmp_path):
    store = _store(tmp_path)
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "split",
        "effective_at": "2024-06-01T00:00:00Z",
        "ratio": "2",
    })
    adjusted = adjust_historical_print(
        store,
        instrument_id=INSTRUMENT,
        price="100.05",
        event_time="2024-05-01T15:00:00Z",
        as_of="2024-05-15T15:00:00Z",
    )
    assert adjusted["adjusted_price"] == "100.05"
    assert adjusted["splits_applied"] == []


def test_dividend_and_symbol_change_do_not_change_the_price(tmp_path):
    store = _store(tmp_path)
    store.put({
        "asset_class": "equity",
        "venue": "XNYS",
        "symbol": "RIL",
        "quote_currency": "USD",
        "timezone": "America/New_York",
        "session_type": "exchange",
        "tick_size": "0.01",
        "lot_size": "1",
    }, effective_at="2020-01-01T00:00:00Z")
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "cash_dividend",
        "effective_at": "2024-08-15T00:00:00Z",
        "cash_per_share": "0.25",
    })
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "symbol_change",
        "effective_at": "2024-09-01T00:00:00Z",
        "new_symbol": "RIL",
    })
    adjusted = adjust_historical_print(
        store,
        instrument_id=INSTRUMENT,
        price="100.00",
        event_time="2024-08-01T15:00:00Z",
        as_of="2024-09-02T15:00:00Z",
    )
    assert adjusted["adjusted_price"] == "100"
    assert adjusted["split_factor"] == "1"
    reasons = {row["reason"] for row in adjusted["not_applied_to_price"]}
    assert reasons == {"cash_dividend_not_in_price", "symbol_change_not_a_price_adjustment"}
    assert adjusted["paper_position_adjusted"] is False


def test_two_splits_multiply_and_an_inexact_ratio_fails(tmp_path):
    store = _store(tmp_path)
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "split",
        "effective_at": "2024-06-01T00:00:00Z",
        "ratio": "2",
    })
    store.put_corporate_action({
        "instrument_id": INSTRUMENT,
        "action_type": "split",
        "effective_at": "2024-12-01T00:00:00Z",
        "ratio": "3",
    })
    adjusted = adjust_historical_print(
        store,
        instrument_id=INSTRUMENT,
        price="60",
        event_time="2024-05-01T15:00:00Z",
        as_of="2024-12-02T15:00:00Z",
    )
    assert adjusted["split_factor"] == "6"
    assert adjusted["adjusted_price"] == "10"
    with pytest.raises(ValueError, match="corporate_action_not_exact"):
        adjust_historical_print(
            store,
            instrument_id=INSTRUMENT,
            price="1",
            event_time="2024-05-01T15:00:00Z",
            as_of="2024-12-02T15:00:00Z",
        )


def test_refuses_lookahead_total_return_and_a_bad_price(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="as_of_before_event"):
        adjust_historical_print(
            store,
            instrument_id=INSTRUMENT,
            price="100",
            event_time="2024-06-02T15:00:00Z",
            as_of="2024-06-01T15:00:00Z",
        )
    with pytest.raises(ValueError, match="total_return_adjustment_not_applied"):
        adjust_historical_print(
            store,
            instrument_id=INSTRUMENT,
            price="100",
            event_time="2024-05-01T15:00:00Z",
            as_of="2024-06-02T15:00:00Z",
            total_return=True,
        )
    with pytest.raises(ValueError, match="invalid_price"):
        adjust_historical_print(
            store,
            instrument_id=INSTRUMENT,
            price="0",
            event_time="2024-05-01T15:00:00Z",
            as_of="2024-06-02T15:00:00Z",
        )
