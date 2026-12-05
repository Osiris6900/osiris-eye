"""Offline tests for point-in-time vendor symbol admission.

No socket is opened. Prices in this file are fixtures. They are not vendor
captures and they are not T07/T08/T09 evidence.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from osiris_api.instrument_master import InstrumentMasterStore
from osiris_api.instrument_routes import resolve_mapping
from osiris_api.stream_symbol_normalizer import StreamSymbolNormalizer
from osiris_api.streaming_feed_gate import FeedRejected

NOW = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)  # Monday 10:00 America/New_York
AAPL = "equity:XNYS:AAPL"


def _equity(**overrides):
    record = {
        "asset_class": "equity",
        "venue": "XNYS",
        "symbol": "AAPL",
        "quote_currency": "USD",
        "timezone": "America/New_York",
        "session_type": "exchange",
        "tick_size": "0.01",
        "lot_size": "1",
        "status": "active",
        "trading_hours": {"open": "09:30", "close": "16:00", "timezone": "America/New_York"},
    }
    record.update(overrides)
    return record


def _policy(*instruments: str, **overrides) -> dict:
    policy = {
        "redistribution_rights": "permitted",
        "entitlement_reference": "operator-label-not-a-contract",
        "instruments": set(instruments),
    }
    policy.update(overrides)
    return policy


@pytest.fixture
def master(tmp_path, monkeypatch):
    path = tmp_path / "instruments.sqlite3"
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(path))
    store = InstrumentMasterStore(str(path))
    store.put(_equity(), effective_at="2020-01-01T00:00:00Z")
    store.put_mapping(
        provider="polygon",
        provider_symbol="AAPL",
        instrument_id=AAPL,
        source="operator",
        effective_at="2020-01-01T00:00:00Z",
    )
    return store


def _normalizer(store, policies=None, **kwargs):
    kwargs.setdefault("max_age", timedelta(seconds=30))
    return StreamSymbolNormalizer(
        store,
        {"polygon": _policy(AAPL)} if policies is None else policies,
        **kwargs,
    )


def _tick(store, **overrides):
    payload = dict(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=NOW - timedelta(seconds=1),
        available_at=NOW,
        sequence=1,
        now=NOW,
    )
    payload.update(overrides)
    return _normalizer(store).ingest(**payload)


def test_maps_vendor_symbol_and_keeps_rights_unverified(master):
    tick = _tick(master, raw_payload=b'{"p":"100.25"}')
    assert tick.instrument_id == AAPL
    assert tick.symbol == "AAPL"
    assert tick.provider_symbol == "AAPL"
    assert tick.price == "100.25"
    assert tick.price_adjustment == "raw_unadjusted"
    assert tick.corporate_actions_applied_to_price is False
    assert tick.paper_position_adjusted is False
    assert tick.vendor_rights_verified is False
    assert tick.t09_accepted is False
    assert tick.synthesized_by_normalizer is False
    assert tick.live_orders_enabled is False
    assert tick.raw_sha256 == hashlib.sha256(b'{"p":"100.25"}').hexdigest()
    assert tick.mapping_effective_at.startswith("2020-01-01")


def test_future_mapping_is_invisible(master):
    master.put(
        _equity(symbol="NEWT", venue="XNYS"),
        effective_at="2020-01-01T00:00:00Z",
    )
    master.put_mapping(
        provider="polygon",
        provider_symbol="NEWT",
        instrument_id="equity:XNYS:NEWT",
        effective_at="2026-06-01T00:00:00Z",
    )
    with pytest.raises(FeedRejected, match="unmapped_provider_symbol"):
        _tick(
            master,
            provider_symbol="NEWT",
            event_time=NOW - timedelta(seconds=1),
        )


def test_later_mapping_replaces_the_old_instrument(master):
    master.put(_equity(symbol="AAPL2"), effective_at="2020-01-01T00:00:00Z")
    master.put_mapping(
        provider="polygon",
        provider_symbol="AAPL",
        instrument_id="equity:XNYS:AAPL2",
        effective_at="2026-06-01T00:00:00Z",
    )
    early = _tick(master)
    assert early.instrument_id == AAPL
    later = datetime(2026, 6, 2, 15, 0, tzinfo=timezone.utc)  # Tuesday 11:00 EDT
    renamed = _normalizer(
        master,
        {"polygon": _policy(AAPL, "equity:XNYS:AAPL2")},
    ).ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=later - timedelta(seconds=1),
        available_at=later,
        sequence=1,
        now=later,
    )
    assert renamed.instrument_id == "equity:XNYS:AAPL2"
    assert renamed.mapping_effective_at.startswith("2026-06-01")


def test_tied_mapping_fails_closed(master):
    master.put(_equity(symbol="AAPL2"), effective_at="2020-01-01T00:00:00Z")
    master.put_mapping(
        provider="polygon",
        provider_symbol="AAPL",
        instrument_id="equity:XNYS:AAPL2",
        effective_at="2020-01-01T00:00:00Z",
    )
    with pytest.raises(ValueError, match="ambiguous_provider_symbol"):
        master.resolve_unique("polygon", "AAPL", as_of=NOW.isoformat())
    assert master.resolve("polygon", "AAPL", as_of=NOW.isoformat()) in {
        AAPL, "equity:XNYS:AAPL2",
    }
    with pytest.raises(FeedRejected, match="ambiguous_provider_symbol"):
        _tick(master)
    with pytest.raises(HTTPException) as caught:
        resolve_mapping("polygon", "AAPL", as_of=NOW.isoformat())
    assert caught.value.status_code == 409
    assert caught.value.detail == "ambiguous_provider_symbol"


def test_missing_entitlement_fails_closed(master):
    cases = [
        {},
        {"polygon": {}},
        {"polygon": _policy(AAPL, redistribution_rights="unknown")},
        {"polygon": _policy(AAPL, entitlement_reference="  ")},
        {"polygon": _policy("equity:XNYS:OTHER")},
    ]
    for policies in cases:
        with pytest.raises(FeedRejected):
            _normalizer(master, policies).ingest(
                provider="polygon",
                provider_symbol="AAPL",
                price="100.25",
                event_time=NOW - timedelta(seconds=1),
                available_at=NOW,
                sequence=1,
                now=NOW,
            )


def test_refuses_a_split_adjusted_claim(master):
    with pytest.raises(FeedRejected, match="price_adjustment_not_applied"):
        _tick(master, declared_adjustment="split_adjusted")


def test_rejects_halted_off_tick_and_closed_session(master):
    halted = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)
    master.put(_equity(status="halted"), effective_at="2026-01-06T00:00:00Z")
    with pytest.raises(FeedRejected, match="instrument_inactive"):
        _normalizer(master).ingest(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.25",
            event_time=halted - timedelta(seconds=1),
            available_at=halted,
            sequence=1,
            now=halted,
        )
    with pytest.raises(FeedRejected, match="invalid_tick_size"):
        _tick(master, price="100.251")
    closed = datetime(2026, 1, 5, 21, 0, tzinfo=timezone.utc)  # 16:00 ET, outside [09:30, 16:00)
    with pytest.raises(FeedRejected, match="outside_trading_hours"):
        _normalizer(master).ingest(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.25",
            event_time=closed,
            available_at=closed,
            sequence=1,
            now=closed,
        )
    weekend = datetime(2026, 1, 3, 15, 0, tzinfo=timezone.utc)
    assert weekend.weekday() >= 5
    with pytest.raises(FeedRejected, match="exchange_closed"):
        _normalizer(master).ingest(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.25",
            event_time=weekend - timedelta(seconds=1),
            available_at=weekend,
            sequence=1,
            now=weekend,
        )


def test_stale_read_withholds_the_price_and_a_gap_blocks_the_next_tick(master):
    normalizer = _normalizer(master, max_age=timedelta(seconds=5))
    normalizer.ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=NOW - timedelta(seconds=1),
        available_at=NOW,
        sequence=1,
        now=NOW,
    )
    fresh = normalizer.read(provider="polygon", provider_symbol="AAPL", now=NOW)
    assert fresh["usable"] is True
    assert fresh["price"] == "100.25"
    assert fresh["vendor_rights_verified"] is False
    aged = normalizer.read(
        provider="polygon",
        provider_symbol="AAPL",
        now=NOW + timedelta(seconds=6),
    )
    assert aged["usable"] is False
    assert aged["price"] is None
    with pytest.raises(FeedRejected, match="sequence gap"):
        normalizer.ingest(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.25",
            event_time=NOW + timedelta(seconds=1),
            available_at=NOW + timedelta(seconds=1),
            sequence=3,
            now=NOW + timedelta(seconds=1),
        )
    blocked = normalizer.read(
        provider="polygon", provider_symbol="AAPL", now=NOW + timedelta(seconds=1),
    )
    assert blocked["usable"] is False
    assert blocked["price"] is None


def test_unmapped_read_has_no_price(master):
    view = _normalizer(master).read(
        provider="polygon", provider_symbol="MISSING", now=NOW,
    )
    assert view["usable"] is False
    assert view["price"] is None
    assert view["reason"] == "unmapped_provider_symbol"
    assert view["live_orders_enabled"] is False


def test_failed_admission_does_not_move_the_cursor(master):
    normalizer = _normalizer(master)
    with pytest.raises(FeedRejected):
        normalizer.ingest(
            provider="polygon",
            provider_symbol="AAPL",
            price="nope",
            event_time=NOW - timedelta(seconds=1),
            available_at=NOW,
            sequence=1,
            now=NOW,
        )
    admitted = normalizer.ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=NOW - timedelta(seconds=1),
        available_at=NOW,
        sequence=1,
        now=NOW,
    )
    assert admitted.sequence == 1


def test_resolve_route_reports_the_mapping_without_a_licence(master):
    body = resolve_mapping("polygon", "AAPL", as_of=NOW.isoformat())
    assert body["instrument_id"] == AAPL
    assert body["vendor_rights_verified"] is False
    assert body["live_trading_authorized"] is False
    with pytest.raises(HTTPException) as caught:
        resolve_mapping("polygon", "NOPE", as_of=NOW.isoformat())
    assert caught.value.status_code == 404


PRINT = datetime(2024, 5, 1, 15, 0, tzinfo=timezone.utc)  # Wednesday 11:00 EDT
AFTER_SPLIT = datetime(2024, 6, 3, 15, 0, tzinfo=timezone.utc)


def _split(store, ratio="2", effective="2024-06-01T00:00:00Z"):
    store.put_corporate_action({
        "instrument_id": AAPL,
        "action_type": "split",
        "effective_at": effective,
        "ratio": ratio,
    })


def test_replay_uses_the_event_time_mapping_and_divides_a_pre_split_print(master):
    assert PRINT.weekday() < 5
    _split(master)
    normalizer = _normalizer(master)
    normalizer.ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=NOW - timedelta(seconds=1),
        available_at=NOW,
        sequence=1,
        now=NOW,
    )
    replayed = normalizer.replay(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.05",
        event_time=PRINT,
        available_at=PRINT,
        as_of=AFTER_SPLIT,
    )
    assert replayed["instrument_id"] == AAPL
    assert replayed["mapping_effective_at"].startswith("2020-01-01")
    assert replayed["raw_price"] == "100.05"
    assert replayed["adjusted_price"] == "50.025"
    assert replayed["split_factor"] == "2"
    assert replayed["price_basis"] == "split_adjusted_after_print"
    assert replayed["paper_position_adjusted"] is False
    assert replayed["total_return_applied"] is False
    assert replayed["vendor_rights_verified"] is False
    assert replayed["t09_accepted"] is False
    assert replayed["live_orders_enabled"] is False
    assert replayed["live_cursor_moved"] is False
    assert replayed["synthesized_by_normalizer"] is False
    fresh = normalizer.read(provider="polygon", provider_symbol="AAPL", now=NOW)
    assert fresh["price"] == "100.25"
    assert fresh["sequence"] == 1
    normalizer.ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.26",
        event_time=NOW,
        available_at=NOW,
        sequence=2,
        now=NOW,
    )


def test_replay_keeps_a_print_on_the_old_instrument_after_a_later_mapping(master):
    master.put(_equity(symbol="AAPL2"), effective_at="2020-01-01T00:00:00Z")
    master.put_mapping(
        provider="polygon",
        provider_symbol="AAPL",
        instrument_id="equity:XNYS:AAPL2",
        effective_at="2024-07-01T00:00:00Z",
    )
    _split(master)
    replayed = _normalizer(
        master, {"polygon": _policy(AAPL, "equity:XNYS:AAPL2")},
    ).replay(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.05",
        event_time=PRINT,
        available_at=PRINT,
        as_of=datetime(2024, 8, 1, 15, 0, tzinfo=timezone.utc),
    )
    assert replayed["instrument_id"] == AAPL
    assert replayed["adjusted_price"] == "50.025"


def test_replay_hides_a_future_split_and_does_not_subtract_a_dividend(master):
    _split(master)
    master.put_corporate_action({
        "instrument_id": AAPL,
        "action_type": "cash_dividend",
        "effective_at": "2024-05-15T00:00:00Z",
        "cash_per_share": "0.25",
    })
    early = _normalizer(master).replay(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.05",
        event_time=PRINT,
        available_at=PRINT,
        as_of=datetime(2024, 5, 20, 15, 0, tzinfo=timezone.utc),
    )
    assert early["adjusted_price"] == "100.05"
    assert early["split_factor"] == "1"
    assert early["splits_applied"] == []
    assert early["not_applied_to_price"][0]["reason"] == "cash_dividend_not_in_price"


def test_replay_fails_closed_and_leaves_the_cursor_alone(master):
    _split(master)
    _split(master, ratio="3", effective="2024-12-01T00:00:00Z")
    normalizer = _normalizer(master)
    normalizer.ingest(
        provider="polygon",
        provider_symbol="AAPL",
        price="100.25",
        event_time=NOW - timedelta(seconds=1),
        available_at=NOW,
        sequence=1,
        now=NOW,
    )
    with pytest.raises(FeedRejected, match="corporate_action_not_exact"):
        normalizer.replay(
            provider="polygon",
            provider_symbol="AAPL",
            price="1",
            event_time=PRINT,
            available_at=PRINT,
            as_of=datetime(2024, 12, 2, 15, 0, tzinfo=timezone.utc),
        )
    with pytest.raises(FeedRejected, match="replay_before_availability"):
        normalizer.replay(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.05",
            event_time=PRINT,
            available_at=AFTER_SPLIT,
            as_of=PRINT,
        )
    with pytest.raises(FeedRejected, match="total_return_adjustment_not_applied"):
        normalizer.replay(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.05",
            event_time=PRINT,
            available_at=PRINT,
            as_of=AFTER_SPLIT,
            total_return=True,
        )
    with pytest.raises(FeedRejected, match="unmapped_provider_symbol"):
        normalizer.replay(
            provider="polygon",
            provider_symbol="MISSING",
            price="100.05",
            event_time=PRINT,
            available_at=PRINT,
            as_of=AFTER_SPLIT,
        )
    with pytest.raises(FeedRejected, match="feed_entitlement_reference_missing"):
        _normalizer(master, {"polygon": _policy(AAPL, entitlement_reference=" ")}).replay(
            provider="polygon",
            provider_symbol="AAPL",
            price="100.05",
            event_time=PRINT,
            available_at=PRINT,
            as_of=AFTER_SPLIT,
        )
    assert normalizer.read(provider="polygon", provider_symbol="AAPL", now=NOW)["sequence"] == 1
