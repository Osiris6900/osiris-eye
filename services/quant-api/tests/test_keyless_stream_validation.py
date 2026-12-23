"""Offline keyless mapping + streaming validation tests.

No socket is opened and no price here is a vendor capture. Keyless access
must never be reported as licensed, redistributable, or relayable to peers.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from osiris_api.instrument_master import InstrumentMasterStore
from osiris_api.keyless_stream_validation import (
    KeylessStreamValidator,
    audit_keyless_mappings,
    parse_keyless_symbol,
    seed_keyless_mappings,
)
from osiris_api.streaming_feed_gate import FeedRejected

NOW = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
SEED_AT = "2026-01-01T00:00:00Z"
BTC_USD = "crypto:PAPER:BTC-USD"


@pytest.fixture
def store(tmp_path):
    master = InstrumentMasterStore(str(tmp_path / "instruments.sqlite3"))
    master.ensure_seeded()
    return master


@pytest.fixture
def seeded(store):
    report = seed_keyless_mappings(store, effective_at=SEED_AT)
    assert len(report["seeded"]) == 4
    return store


def _ingest(validator, **overrides):
    payload = dict(
        provider="coinbase-public", provider_symbol="BTC-USD", price="100.25",
        event_time=NOW - timedelta(seconds=1), available_at=NOW,
        sequence=1, now=NOW,
    )
    payload.update(overrides)
    return validator.ingest(**payload)


def _crypto(symbol, quote, **overrides):
    record = {
        "asset_class": "crypto", "venue": "PAPER", "symbol": symbol,
        "quote_currency": quote, "currency": quote, "timezone": "UTC",
        "session_type": "continuous", "tick_size": "0.01", "lot_size": "0.001",
        "status": "active",
        "trading_hours": {"open": "00:00", "close": "23:59", "timezone": "UTC"},
    }
    record.update(overrides)
    return record


def test_parse_distinguishes_usdt_from_usd_and_daily_currency_unknown():
    assert parse_keyless_symbol("binance-public", "BTCUSDT").quote == "USDT"
    assert parse_keyless_symbol("coinbase-public", "BTC-USD").quote == "USD"
    stooq = parse_keyless_symbol("stooq-daily", "SPY.US")
    assert (stooq.base, stooq.quote, stooq.asset_class) == ("SPY", None, "equity")
    for provider, symbol in [
        ("coinbase-public", "btc-usd"), ("coinbase-public", " BTC-USD"),
        ("kraken-public", "BTC-USDT"), ("kraken-public", "SOL-USD"),
        ("binance-public", "BTC"), ("stooq-daily", "SPY"),
        ("not-a-provider", "BTC-USD"),
    ]:
        with pytest.raises(ValueError):
            parse_keyless_symbol(provider, symbol)


def test_seed_is_idempotent_and_never_seeds_usdt_or_stooq(store):
    first = seed_keyless_mappings(store, effective_at=SEED_AT)
    assert len(first["seeded"]) == 4 and first["skipped"] == []
    assert {row["provider"] for row in first["not_seeded"]} == {
        "binance-public", "stooq-daily", "bitstamp-public", "gemini-public",
        "bybit-public", "okx-public", "frankfurter-ecb", "kucoin-public",
        "gate-public", "htx-public", "bitfinex-public", "mexc-public",
        "bitget-public", "cryptocom-public", "poloniex-public",
        "bingx-public", "upbit-public",
    }
    assert first["licensed"] is False
    assert first["relay_to_peers_authorized"] is False
    second = seed_keyless_mappings(store, effective_at=SEED_AT)
    assert second["seeded"] == [] and len(second["already_present"]) == 4
    assert store.resolve("binance-public", "BTCUSDT", as_of=NOW.isoformat()) is None
    assert store.resolve("stooq-daily", "SPY.US", as_of=NOW.isoformat()) is None


def test_seed_does_not_overwrite_a_conflicting_mapping(store):
    store.put_mapping(
        provider="coinbase-public", provider_symbol="BTC-USD",
        instrument_id="crypto:PAPER:ETH-USD", source="operator",
        effective_at=SEED_AT,
    )
    report = seed_keyless_mappings(store, effective_at=SEED_AT)
    assert len(report["seeded"]) == 3
    assert report["skipped"][0]["reason"] == "conflicting_mapping_not_overwritten"
    assert store.resolve(
        "coinbase-public", "BTC-USD", as_of=NOW.isoformat(),
    ) == "crypto:PAPER:ETH-USD"


def test_audit_reports_unmapped_then_mapped_without_claiming_licence(store):
    before = audit_keyless_mappings(store, as_of=NOW)
    assert before["mapped_consistent"] == 0 and before["unmapped"] == 21
    seed_keyless_mappings(store, effective_at=SEED_AT)
    after = audit_keyless_mappings(store, as_of=NOW)
    assert after["mapped_consistent"] == 4 and after["unmapped"] == 17
    assert after["licensed"] is False
    assert after["redistribution_authorized"] is False
    assert after["relay_to_peers_authorized"] is False
    assert after["live_trading_authorized"] is False
    mapped = [r for r in after["mappings"] if r["status"] == "mapped_consistent"]
    assert all(len(r["mapping_sha256"]) == 64 for r in mapped)
    assert all(r["tradable_at_as_of"] for r in mapped)


def test_unmapped_keyless_tick_fails_closed_before_seed(store):
    with pytest.raises(FeedRejected, match="unmapped_provider_symbol"):
        _ingest(KeylessStreamValidator(store))


def test_seeded_coinbase_and_kraken_share_canonical_but_not_cursor(seeded):
    validator = KeylessStreamValidator(seeded)
    coinbase = _ingest(validator, raw_payload=b'{"price":"100.25"}')
    assert coinbase["instrument_id"] == BTC_USD
    assert coinbase["quote_currency"] == "USD"
    assert coinbase["use_scope"] == "local_paper_research_only"
    assert coinbase["licensed"] is False
    assert coinbase["vendor_rights_verified"] is False
    assert coinbase["redistribution_authorized"] is False
    assert coinbase["relay_to_peers_authorized"] is False
    assert coinbase["live_trading_authorized"] is False
    assert coinbase["live_orders_enabled"] is False
    assert coinbase["raw_sha256"] == hashlib.sha256(b'{"price":"100.25"}').hexdigest()
    assert len(coinbase["mapping_sha256"]) == 64
    # Same canonical pair, independent provider sequence cursor.
    kraken = _ingest(validator, provider="kraken-public", price="100.30")
    assert kraken["instrument_id"] == BTC_USD and kraken["sequence"] == 1
    # A Kraken gap latches only the Kraken stream.
    with pytest.raises(FeedRejected, match="sequence gap"):
        _ingest(
            validator, provider="kraken-public", sequence=3,
            event_time=NOW, available_at=NOW,
        )
    assert _ingest(
        validator, sequence=2, event_time=NOW, available_at=NOW,
    )["sequence"] == 2
    blocked = validator.read(
        provider="kraken-public", provider_symbol="BTC-USD", now=NOW,
    )
    assert blocked["usable"] is False and blocked["price"] is None
    assert blocked["state"] == "gapped"


def test_binance_usdt_never_conflated_with_usd_canonical(seeded):
    seeded.put_mapping(
        provider="binance-public", provider_symbol="BTCUSDT",
        instrument_id=BTC_USD, source="operator", effective_at=SEED_AT,
    )
    validator = KeylessStreamValidator(seeded)
    with pytest.raises(FeedRejected, match="quote_currency_mismatch"):
        _ingest(validator, provider="binance-public", provider_symbol="BTCUSDT")
    audit = audit_keyless_mappings(seeded, as_of=NOW)
    row = next(r for r in audit["mappings"] if r["provider"] == "binance-public")
    assert row["status"] == "inconsistent"
    assert row["reason"] == "quote_currency_mismatch"


def test_binance_usdt_admitted_only_on_truthful_usdt_canonical(store):
    store.put(_crypto("BTC-USDT", "USDT"), effective_at=SEED_AT)
    store.put_mapping(
        provider="binance-public", provider_symbol="BTCUSDT",
        instrument_id="crypto:PAPER:BTC-USDT", source="operator",
        effective_at=SEED_AT,
    )
    tick = _ingest(
        KeylessStreamValidator(store),
        provider="binance-public", provider_symbol="BTCUSDT",
    )
    assert tick["instrument_id"] == "crypto:PAPER:BTC-USDT"
    assert tick["quote_currency"] == "USDT"
    assert tick["licensed"] is False and tick["relay_to_peers_authorized"] is False


def test_asset_class_and_base_mismatch_fail_closed(store):
    store.put({
        "asset_class": "forex", "venue": "PAPER", "symbol": "BTC-USD",
        "quote_currency": "USD", "currency": "USD", "timezone": "UTC",
        "session_type": "continuous", "tick_size": "0.01", "lot_size": "1",
        "status": "active",
        "trading_hours": {"open": "00:00", "close": "23:59", "timezone": "UTC"},
    }, effective_at=SEED_AT)
    store.put_mapping(
        provider="coinbase-public", provider_symbol="BTC-USD",
        instrument_id="forex:PAPER:BTC-USD", source="operator",
        effective_at=SEED_AT,
    )
    with pytest.raises(FeedRejected, match="asset_class_mismatch"):
        _ingest(KeylessStreamValidator(store))
    store.put_mapping(
        provider="coinbase-public", provider_symbol="ETH-USD",
        instrument_id=BTC_USD, source="operator", effective_at=SEED_AT,
    )
    with pytest.raises(FeedRejected, match="base_currency_mismatch"):
        _ingest(KeylessStreamValidator(store), provider_symbol="ETH-USD")


def test_daily_stooq_is_not_a_stream_even_when_mapped(store):
    store.put({
        "asset_class": "equity", "venue": "ARCX", "symbol": "SPY",
        "quote_currency": "USD", "currency": "USD",
        "timezone": "America/New_York", "session_type": "exchange",
        "tick_size": "0.01", "lot_size": "1", "status": "active",
        "trading_hours": {"open": "09:30", "close": "16:00",
                          "timezone": "America/New_York"},
    }, effective_at=SEED_AT)
    store.put_mapping(
        provider="stooq-daily", provider_symbol="SPY.US",
        instrument_id="equity:ARCX:SPY", source="operator", effective_at=SEED_AT,
    )
    validator = KeylessStreamValidator(store)
    with pytest.raises(FeedRejected, match="daily_provider_not_streaming"):
        _ingest(validator, provider="stooq-daily", provider_symbol="SPY.US")
    view = validator.read(provider="stooq-daily", provider_symbol="SPY.US", now=NOW)
    assert view["usable"] is False and view["price"] is None
    assert view["reason"] == "daily_provider_not_streaming"


def test_streaming_validation_stale_future_duplicate_and_bad_price(seeded):
    validator = KeylessStreamValidator(seeded, max_age=timedelta(seconds=10))
    _ingest(validator)
    fresh = validator.read(
        provider="coinbase-public", provider_symbol="BTC-USD", now=NOW,
    )
    assert fresh["usable"] is True and fresh["price"] == "100.25"
    stale = validator.read(
        provider="coinbase-public", provider_symbol="BTC-USD",
        now=NOW + timedelta(seconds=11),
    )
    assert stale["usable"] is False and stale["price"] is None
    assert stale["state"] == "stale"
    with pytest.raises(FeedRejected, match="duplicate or out-of-order"):
        _ingest(validator)
    with pytest.raises(FeedRejected, match="future observation"):
        _ingest(
            validator, sequence=2, event_time=NOW + timedelta(seconds=30),
            available_at=NOW + timedelta(seconds=30),
        )
    with pytest.raises(FeedRejected, match="stale observation"):
        _ingest(
            validator, sequence=2, event_time=NOW - timedelta(seconds=30),
            available_at=NOW - timedelta(seconds=30),
        )
    for bad in ["0", "-1", "NaN", " 100.25", "", 100.25, True]:
        with pytest.raises(FeedRejected):
            _ingest(validator, sequence=2, price=bad,
                    event_time=NOW, available_at=NOW)
    with pytest.raises(FeedRejected, match="price_adjustment_not_applied"):
        _ingest(validator, sequence=2, event_time=NOW, available_at=NOW,
                declared_adjustment="split_adjusted")
    # None of the failures moved the cursor.
    assert _ingest(
        validator, sequence=2, event_time=NOW, available_at=NOW,
    )["sequence"] == 2


def test_halted_canonical_and_ambiguous_mapping_fail_closed(seeded):
    seeded.put(_crypto("BTC-USD", "USD", status="halted"),
               effective_at="2026-01-04T00:00:00Z")
    with pytest.raises(FeedRejected, match="instrument_inactive"):
        _ingest(KeylessStreamValidator(seeded))
    seeded.put_mapping(
        provider="coinbase-public", provider_symbol="BTC-USD",
        instrument_id="crypto:PAPER:ETH-USD", source="operator",
        effective_at=SEED_AT,
    )
    with pytest.raises(FeedRejected, match="ambiguous_provider_symbol"):
        _ingest(KeylessStreamValidator(seeded))
    view = KeylessStreamValidator(seeded).read(
        provider="coinbase-public", provider_symbol="BTC-USD", now=NOW,
    )
    assert view["usable"] is False and view["price"] is None
    assert view["reason"] == "ambiguous_provider_symbol"
    assert view["licensed"] is False


def test_future_mapping_invisible_and_unknown_provider_refused(store):
    store.put_mapping(
        provider="coinbase-public", provider_symbol="BTC-USD",
        instrument_id=BTC_USD, source="operator",
        effective_at="2026-06-01T00:00:00Z",
    )
    validator = KeylessStreamValidator(store)
    with pytest.raises(FeedRejected, match="unmapped_provider_symbol"):
        _ingest(validator)
    with pytest.raises(FeedRejected, match="unsupported_keyless_provider"):
        _ingest(validator, provider="polygon")
    with pytest.raises(FeedRejected, match="unsupported_keyless_provider"):
        validator.read(provider="polygon", provider_symbol="BTC-USD", now=NOW)
