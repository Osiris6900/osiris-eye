"""Keyless expansion B: Bitget/Crypto.com/Poloniex/BingX/Upbit, fail-closed.

Offline fixtures shaped like the live public responses probed 2026-12-23
(all five returned real 1m candles keyless; CoinEx/BitMart disconnected
and WhiteBIT 404'd, so they are not registered). Keyless is not
licensed: labels stay false, USDT/KRW are never conflated with USD, and
malformed or echo-mismatched upstream payloads fail closed.
"""
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from osiris_api.control_plane.connections import PROVIDERS
from osiris_api.keyless_connection import KEYLESS_PROVIDERS, provenance
from osiris_api.keyless_stream_validation import parse_keyless_symbol
from osiris_api.public_market_data import (
    BingxPublicMarketDataAdapter,
    BitgetPublicMarketDataAdapter,
    CryptoComPublicMarketDataAdapter,
    PoloniexPublicMarketDataAdapter,
    UpbitPublicMarketDataAdapter,
)

NEW = {"bitget-public", "cryptocom-public", "poloniex-public",
       "bingx-public", "upbit-public"}
START, END = "2026-11-13T11:56:00Z", "2026-11-13T12:00:00Z"
BASE = int(datetime(2026, 11, 13, 11, 56, tzinfo=UTC).timestamp())


def _rows(n=4):
    return [(BASE + 60 * i, 100 + i, 102 + i, 99 + i, 101 + i, 1.5)
            for i in range(n)]  # ts, open, high, low, close, volume


def _fetch(adapter, payload, symbol):
    with patch("osiris_api.public_market_data._get",
               return_value=json.dumps(payload).encode()) as get:
        bars = adapter.fetch_bars(symbol, START, END)
    return bars, get.call_args.args[0]


def _check(bars, symbol):
    assert len(bars) == 4
    assert [b["close"] for b in bars] == [101.0, 102.0, 103.0, 104.0]
    assert [b["open"] for b in bars] == [100.0, 101.0, 102.0, 103.0]
    assert all(b["symbol"] == symbol and b["volume"] == 1.5 for b in bars)


def test_registered_everywhere_with_honest_labels():
    assert NEW <= set(KEYLESS_PROVIDERS)
    assert NEW <= {p["id"] for p in PROVIDERS}
    assert len(KEYLESS_PROVIDERS) == 19
    for provider in NEW:
        labels = provenance(provider)
        assert labels["licensed"] is False
        assert labels["vendor_rights_verified"] is False
        assert labels["redistribution_authorized"] is False
        assert labels["relay_to_peers_authorized"] is False
        assert labels["live_trading_authorized"] is False
    assert KEYLESS_PROVIDERS["bitget-public"][1] == "BTCUSDT"
    assert KEYLESS_PROVIDERS["cryptocom-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["poloniex-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["bingx-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["upbit-public"][1] == "BTC-KRW"
    # Stream-validation parsing keeps quotes distinct from USD.
    assert parse_keyless_symbol("bitget-public", "BTCUSDT").quote == "USDT"
    assert parse_keyless_symbol("cryptocom-public", "BTC-USDT").quote == "USDT"
    assert parse_keyless_symbol("upbit-public", "BTC-KRW").quote == "KRW"
    swapped = parse_keyless_symbol("upbit-public", "KRW-BTC")
    assert (swapped.base, swapped.quote) == ("KRW", "BTC")  # != BTC-KRW


def test_bitget_concat_symbol_and_code_echo():
    payload = {"code": "00000", "msg": "success", "data": [
        [str(ts * 1000), str(o), str(h), str(l), str(c), str(v),
         "150", "150"] for ts, o, h, l, c, v in _rows()]}
    bars, url = _fetch(BitgetPublicMarketDataAdapter(), payload, "BTCUSDT")
    _check(bars, "BTCUSDT")
    assert "api.bitget.com/api/v2/spot/market/candles" in url
    assert "symbol=BTCUSDT" in url and "granularity=1min" in url
    payload["code"] = "40034"
    with pytest.raises(ValueError, match="invalid_bitget_candles_response"):
        _fetch(BitgetPublicMarketDataAdapter(), payload, "BTCUSDT")
    payload["code"] = "00000"
    payload["data"][1] = payload["data"][0]  # duplicate candle
    with pytest.raises(ValueError, match="duplicate_bitget_candle"):
        _fetch(BitgetPublicMarketDataAdapter(), payload, "BTCUSDT")


def test_cryptocom_method_interval_echo_and_explicit_count():
    payload = {"id": -1, "method": "public/get-candlestick", "code": 0,
               "result": {"interval": "1m", "data": [
                   {"o": str(o), "h": str(h), "l": str(l), "c": str(c),
                    "v": str(v), "t": ts * 1000}
                   for ts, o, h, l, c, v in _rows()]}}
    bars, url = _fetch(CryptoComPublicMarketDataAdapter(), payload, "BTC-USDT")
    _check(bars, "BTC-USDT")
    assert "api.crypto.com/exchange/v1/public/get-candlestick" in url
    assert "instrument_name=BTC_USDT" in url and "count=6" in url
    payload["result"]["interval"] = "5m"
    with pytest.raises(ValueError,
                       match="invalid_cryptocom_candlestick_response"):
        _fetch(CryptoComPublicMarketDataAdapter(), payload, "BTC-USDT")
    payload["result"]["interval"] = "1m"
    payload["code"] = "0"  # string code is not the upstream contract
    with pytest.raises(ValueError,
                       match="invalid_cryptocom_candlestick_response"):
        _fetch(CryptoComPublicMarketDataAdapter(), payload, "BTC-USDT")


def test_poloniex_low_high_open_close_order():
    rows = [[str(l), str(h), str(o), str(c), "150", str(v), "75",
             "0.75", 3, ts * 1000, "100.5", "MINUTE_1", ts * 1000,
             ts * 1000 + 59999] for ts, o, h, l, c, v in _rows()]
    bars, url = _fetch(PoloniexPublicMarketDataAdapter(), rows, "BTC-USDT")
    _check(bars, "BTC-USDT")
    assert "api.poloniex.com/markets/BTC_USDT/candles" in url
    assert "interval=MINUTE_1" in url
    rows[0][11] = "MINUTE_5"
    with pytest.raises(ValueError, match="invalid_poloniex_candle"):
        _fetch(PoloniexPublicMarketDataAdapter(), rows, "BTC-USDT")
    rows[0][11] = "MINUTE_1"
    rows[0][13] += 1  # close bound must be start + 59999
    with pytest.raises(ValueError, match="invalid_poloniex_candle"):
        _fetch(PoloniexPublicMarketDataAdapter(), rows, "BTC-USDT")


def test_bingx_newest_first_and_close_bound():
    payload = {"code": 0, "data": [
        [ts * 1000, o, h, l, c, v, ts * 1000 + 59999, 150.0]
        for ts, o, h, l, c, v in reversed(_rows())]}
    bars, url = _fetch(BingxPublicMarketDataAdapter(), payload, "BTC-USDT")
    _check(bars, "BTC-USDT")
    assert "open-api.bingx.com/openApi/spot/v2/market/kline" in url
    assert "symbol=BTC-USDT" in url
    payload["data"][0][6] += 1
    with pytest.raises(ValueError, match="invalid_bingx_kline_timestamp"):
        _fetch(BingxPublicMarketDataAdapter(), payload, "BTC-USDT")
    payload["code"] = 100001
    with pytest.raises(ValueError, match="invalid_bingx_klines_response"):
        _fetch(BingxPublicMarketDataAdapter(), payload, "BTC-USDT")


def test_upbit_krw_quote_first_market_echo():
    rows = []
    for ts, o, h, l, c, v in reversed(_rows()):
        opened = datetime.fromtimestamp(ts, UTC)
        rows.append({
            "market": "KRW-BTC",
            "candle_date_time_utc": opened.strftime("%Y-%m-%dT%H:%M:%S"),
            "candle_date_time_kst": (opened + timedelta(hours=9)).strftime(
                "%Y-%m-%dT%H:%M:%S"),
            "opening_price": float(o), "high_price": float(h),
            "low_price": float(l), "trade_price": float(c),
            "timestamp": ts * 1000 + 123,
            "candle_acc_trade_price": 150.0,
            "candle_acc_trade_volume": v, "unit": 1,
        })
    bars, url = _fetch(UpbitPublicMarketDataAdapter(), rows, "BTC-KRW")
    _check(bars, "BTC-KRW")
    assert "api.upbit.com/v1/candles/minutes/1" in url
    assert "market=KRW-BTC" in url
    rows[0]["market"] = "USDT-BTC"  # echo must match requested quote
    with pytest.raises(ValueError, match="invalid_upbit_candle"):
        _fetch(UpbitPublicMarketDataAdapter(), rows, "BTC-KRW")
    rows[0]["market"] = "KRW-BTC"
    rows[0]["candle_date_time_kst"] = rows[0]["candle_date_time_utc"]
    with pytest.raises(ValueError, match="invalid_upbit_candle_timestamp"):
        _fetch(UpbitPublicMarketDataAdapter(), rows, "BTC-KRW")


def test_upbit_range_cap_and_symbol_strictness():
    with pytest.raises(ValueError, match="requested_range_exceeds_upbit_limit"):
        UpbitPublicMarketDataAdapter().fetch_bars(
            "BTC-KRW", START, "2026-11-13T16:00:00Z")
    with pytest.raises(ValueError, match="upbit_symbol_must_be_BASE-QUOTE"):
        UpbitPublicMarketDataAdapter().fetch_bars("KRW-BTC".lower(), START, END)
    with pytest.raises(ValueError, match="invalid_bitget_symbol"):
        BitgetPublicMarketDataAdapter().fetch_bars("BTC-USDT", START, END)
