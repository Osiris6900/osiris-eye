"""New keyless ghost sources: offline fixtures, strict symbols, fail-closed.

Bitstamp/Gemini/Bybit/OKX crypto candles and Frankfurter/ECB daily FX
reference rates. Keyless is not licensed: provenance labels stay false,
USDT is never conflated with USD, and upstream failures (including
geo-blocks) fail closed instead of reporting a fake connection.
"""
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from osiris_api.control_plane.connections import PROVIDERS
from osiris_api.keyless_connection import KEYLESS_PROVIDERS, probe_keyless, provenance
from osiris_api.keyless_stream_validation import parse_keyless_symbol
from osiris_api.market_gateway import MarketDataGateway
from osiris_api.public_market_data import (
    BitstampPublicMarketDataAdapter,
    BybitPublicMarketDataAdapter,
    FrankfurterEcbDailyMarketDataAdapter,
    GeminiPublicMarketDataAdapter,
    OkxPublicMarketDataAdapter,
)

NEW_PROVIDERS = {
    "bitstamp-public", "gemini-public", "bybit-public", "okx-public",
    "frankfurter-ecb",
}
START = "2026-11-13T11:56:00Z"
END = "2026-11-13T12:00:00Z"
BASE_EPOCH = int(datetime(2026, 11, 13, 11, 56, tzinfo=UTC).timestamp())


def _rows(n=4):
    return [(BASE_EPOCH + 60 * i, 100 + i, 102 + i, 99 + i, 101 + i, 1.5)
            for i in range(n)]


def _fetch(adapter, payload, symbol, start=START, end=END):
    with patch("osiris_api.public_market_data._get",
               return_value=json.dumps(payload).encode()) as get:
        bars = adapter.fetch_bars(symbol, start, end)
    return bars, get.call_args.args[0]


def test_new_providers_registered_with_honest_labels_everywhere():
    assert NEW_PROVIDERS <= set(KEYLESS_PROVIDERS)
    assert NEW_PROVIDERS <= {p["id"] for p in PROVIDERS}
    for provider in NEW_PROVIDERS:
        labels = provenance(provider)
        assert labels["access"] == "keyless" and labels["mode"] == "public"
        assert labels["licensed"] is False
        assert labels["vendor_rights_verified"] is False
        assert labels["redistribution_authorized"] is False
        assert labels["relay_to_peers_authorized"] is False
        assert labels["live_trading_authorized"] is False
    # USDT probe symbols stay USDT; ECB probe is a daily FX reference.
    assert KEYLESS_PROVIDERS["bybit-public"][1] == "BTCUSDT"
    assert KEYLESS_PROVIDERS["okx-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["frankfurter-ecb"][1:] == (
        "EUR-USD", "fx", "public-data:frankfurter-ecb-daily")


def test_bitstamp_normalizes_and_echoes_pair():
    payload = {"data": {"pair": "BTC/USD", "ohlc": [
        {"timestamp": str(ts), "open": str(o), "high": str(h), "low": str(l),
         "close": str(c), "volume": str(v)} for ts, o, h, l, c, v in _rows()]}}
    bars, url = _fetch(BitstampPublicMarketDataAdapter(), payload, "BTC-USD")
    assert len(bars) == 4 and bars[0]["close"] == 101.0
    assert all(b["symbol"] == "BTC-USD" for b in bars)
    assert "bitstamp.net/api/v2/ohlc/btcusd/" in url
    # A USDT response must not satisfy a USD request (and vice versa).
    payload["data"]["pair"] = "BTC/USDT"
    with pytest.raises(ValueError, match="invalid_bitstamp_ohlc_response"):
        _fetch(BitstampPublicMarketDataAdapter(), payload, "BTC-USD")


def test_gemini_normalizes_newest_first_and_drops_out_of_window():
    rows = [[ts * 1000, o, h, l, c, v] for ts, o, h, l, c, v in _rows()]
    rows.append([(BASE_EPOCH - 3600) * 1000, 1, 1, 1, 1, 1])  # before window
    bars, url = _fetch(GeminiPublicMarketDataAdapter(),
                       list(reversed(rows)), "BTC-USD")
    assert [b["event_time"] for b in bars] == sorted(b["event_time"] for b in bars)
    assert len(bars) == 4 and "gemini.com/v2/candles/btcusd/1m" in url


def test_bybit_normalizes_usdt_pair_and_checks_echo():
    payload = {"retCode": 0, "retMsg": "OK", "result": {
        "category": "spot", "symbol": "BTCUSDT", "list": [
            [str(ts * 1000), str(o), str(h), str(l), str(c), str(v), "150"]
            for ts, o, h, l, c, v in reversed(_rows())]}}
    bars, url = _fetch(BybitPublicMarketDataAdapter(), payload, "BTCUSDT")
    assert len(bars) == 4 and all(b["symbol"] == "BTCUSDT" for b in bars)
    assert "bybit.com/v5/market/kline" in url and "category=spot" in url
    payload["result"]["symbol"] = "BTCUSD"
    with pytest.raises(ValueError, match="invalid_bybit_kline_response"):
        _fetch(BybitPublicMarketDataAdapter(), payload, "BTCUSDT")
    payload["result"]["symbol"] = "BTCUSDT"
    payload["retCode"] = 10001
    with pytest.raises(ValueError, match="invalid_bybit_kline_response"):
        _fetch(BybitPublicMarketDataAdapter(), payload, "BTCUSDT")


def test_okx_returns_only_confirmed_usdt_candles():
    rows = [[str(ts * 1000), str(o), str(h), str(l), str(c), str(v),
             "150", "150", "1"] for ts, o, h, l, c, v in _rows()]
    rows.append([str((BASE_EPOCH + 240) * 1000), "104", "105", "103",
                 "104", "1", "104", "104", "0"])  # still forming, at END
    bars, url = _fetch(OkxPublicMarketDataAdapter(),
                       {"code": "0", "msg": "", "data": list(reversed(rows))},
                       "BTC-USDT")
    assert len(bars) == 4
    assert all(b["symbol"] == "BTC-USDT" and b["is_closed"] is True for b in bars)
    assert "okx.com/api/v5/market/history-candles" in url
    assert "instId=BTC-USDT" in url
    with pytest.raises(ValueError, match="invalid_okx_candles_response"):
        _fetch(OkxPublicMarketDataAdapter(),
               {"code": "51001", "msg": "bad", "data": []}, "BTC-USDT")


def test_frankfurter_daily_reference_rate_bars():
    payload = {"amount": 1.0, "base": "EUR", "start_date": "2026-11-09",
               "end_date": "2026-11-13",
               "rates": {"2026-11-11": {"USD": 1.08},
                         "2026-11-12": {"USD": 1.09},
                         "2026-11-13": {"USD": 1.10}}}
    bars, url = _fetch(FrankfurterEcbDailyMarketDataAdapter(), payload,
                       "EUR-USD", "2026-11-09T00:00:00Z", "2026-11-14T00:00:00Z")
    assert [b["close"] for b in bars] == [1.08, 1.09, 1.10]
    assert all(b["open"] == b["high"] == b["low"] == b["close"]
               and b["volume"] == 0.0 for b in bars)
    assert "frankfurter.dev/v1/2026-11-09..2026-11-14" in url
    payload["base"] = "USD"
    with pytest.raises(ValueError, match="invalid_frankfurter_response"):
        _fetch(FrankfurterEcbDailyMarketDataAdapter(), payload, "EUR-USD",
               "2026-11-09T00:00:00Z", "2026-11-14T00:00:00Z")


@pytest.mark.parametrize("adapter,symbol", [
    (BitstampPublicMarketDataAdapter(), "btc-usd"),
    (BitstampPublicMarketDataAdapter(), "BTCUSD"),
    (GeminiPublicMarketDataAdapter(), "BTC/USD"),
    (BybitPublicMarketDataAdapter(), "BTC-USDT"),
    (BybitPublicMarketDataAdapter(), "btcusdt"),
    (OkxPublicMarketDataAdapter(), "BTCUSDT"),
    (FrankfurterEcbDailyMarketDataAdapter(), "EURUSD"),
    (FrankfurterEcbDailyMarketDataAdapter(), "EUR-EUR"),
    (FrankfurterEcbDailyMarketDataAdapter(), "EURO-USD"),
])
def test_strict_symbols_rejected_before_any_fetch(adapter, symbol):
    with patch("osiris_api.public_market_data._get") as get:
        with pytest.raises(ValueError):
            adapter.fetch_bars(symbol, START, END)
        get.assert_not_called()


@pytest.mark.parametrize("adapter,payload,symbol", [
    (BitstampPublicMarketDataAdapter(), {"data": {"pair": "BTC/USD", "ohlc": [
        {"timestamp": "x", "open": "1", "high": "1", "low": "1",
         "close": "1", "volume": "1"}]}}, "BTC-USD"),
    (GeminiPublicMarketDataAdapter(), [[BASE_EPOCH * 1000 + 1, 1, 1, 1, 1, 1]],
     "BTC-USD"),
    (BybitPublicMarketDataAdapter(), {"retCode": 0, "result": {
        "category": "linear", "symbol": "BTCUSDT", "list": []}}, "BTCUSDT"),
    (OkxPublicMarketDataAdapter(), {"code": "0", "data": [
        [str(BASE_EPOCH * 1000), "1", "1", "1", "1", "1", "1", "1", "2"]]},
     "BTC-USDT"),
    (FrankfurterEcbDailyMarketDataAdapter(), {"amount": 1.0, "base": "EUR",
     "rates": {"2026-11-13": {"GBP": 0.85}}}, "EUR-USD"),
])
def test_malformed_upstream_payloads_fail_closed(adapter, payload, symbol):
    with patch("osiris_api.public_market_data._get",
               return_value=json.dumps(payload).encode()), \
            pytest.raises(ValueError):
        adapter.fetch_bars(symbol, START, END)


def test_parse_keyless_symbol_never_conflates_usdt_with_usd():
    assert parse_keyless_symbol("bybit-public", "BTCUSDT").quote == "USDT"
    assert parse_keyless_symbol("okx-public", "BTC-USDT").quote == "USDT"
    assert parse_keyless_symbol("bitstamp-public", "BTC-USD").quote == "USD"
    assert parse_keyless_symbol("gemini-public", "BTC-USD").quote == "USD"
    fx = parse_keyless_symbol("frankfurter-ecb", "EUR-USD")
    assert (fx.base, fx.quote, fx.asset_class) == ("EUR", "USD", "fx")
    for provider, symbol in [("bybit-public", "BTC-USDT"),
                             ("okx-public", "BTCUSDT"),
                             ("bitstamp-public", "btc-usd"),
                             ("frankfurter-ecb", "EURUSD")]:
        with pytest.raises(ValueError):
            parse_keyless_symbol(provider, symbol)


def test_probe_fail_closed_when_upstream_geo_blocked_or_empty():
    class Blocked:
        mode = "public"

        def fetch_bars(self, symbol, start, end):
            raise RuntimeError("public_market_data_upstream_unavailable")

    for provider in sorted(NEW_PROVIDERS):
        gateway = MarketDataGateway()
        _, _, asset, reference = KEYLESS_PROVIDERS[provider]
        gateway.register_adapter(provider, Blocked(),
                                 supported_asset_classes=[asset],
                                 entitlement_reference=reference)
        with pytest.raises(ValueError, match="keyless_connection_unavailable"):
            probe_keyless(provider, gateway=gateway)


def test_gateway_fetch_labels_new_sources_not_licensed():
    now = datetime.now(UTC)
    payload = {"code": "0", "msg": "", "data": [[
        str(int((now - timedelta(minutes=2)).replace(second=0, microsecond=0)
                .timestamp()) * 1000),
        "100", "101", "99", "100.5", "1", "100", "100", "1"]]}
    gateway = MarketDataGateway()
    _, _, asset, reference = KEYLESS_PROVIDERS["okx-public"]
    gateway.register_adapter("okx-public", OkxPublicMarketDataAdapter(),
                             supported_asset_classes=[asset],
                             entitlement_reference=reference)
    with patch("osiris_api.public_market_data._get",
               return_value=json.dumps(payload).encode()):
        result = gateway.fetch_bars(
            "okx-public", "BTC-USDT", (now - timedelta(hours=1)).isoformat(),
            now.isoformat(), asset_class="crypto")
    assert result["bars_returned"] == 1
    assert result["provenance"] == {
        "access": "keyless", "licensed": False, "vendor_rights_verified": False,
        "redistribution_authorized": False, "relay_to_peers_authorized": False,
    }
    assert result["live_execution"] is False
