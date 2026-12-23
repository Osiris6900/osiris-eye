"""Keyless expansion sources: KuCoin/Gate/HTX/Bitfinex/MEXC, fail-closed.

Offline fixtures shaped like the live public responses probed 2026-12-23.
Keyless is not licensed: labels stay false, USDT is never conflated with
USD, malformed/echo-mismatched upstream payloads fail closed.
"""
import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from osiris_api.control_plane.connections import PROVIDERS
from osiris_api.keyless_connection import KEYLESS_PROVIDERS, probe_keyless, provenance
from osiris_api.keyless_stream_validation import parse_keyless_symbol
from osiris_api.market_gateway import MarketDataGateway
from osiris_api.public_market_data import (
    BitfinexPublicMarketDataAdapter,
    GatePublicMarketDataAdapter,
    HtxPublicMarketDataAdapter,
    KucoinPublicMarketDataAdapter,
    MexcPublicMarketDataAdapter,
)

NEW = {"kucoin-public", "gate-public", "htx-public",
       "bitfinex-public", "mexc-public"}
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
    for provider in NEW:
        labels = provenance(provider)
        assert labels["licensed"] is False
        assert labels["vendor_rights_verified"] is False
        assert labels["redistribution_authorized"] is False
        assert labels["relay_to_peers_authorized"] is False
        assert labels["live_trading_authorized"] is False
    assert KEYLESS_PROVIDERS["kucoin-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["gate-public"][1] == "BTC-USDT"
    assert KEYLESS_PROVIDERS["htx-public"][1] == "BTCUSDT"
    assert KEYLESS_PROVIDERS["bitfinex-public"][1] == "BTC-USD"
    assert KEYLESS_PROVIDERS["mexc-public"][1] == "BTCUSDT"


def test_kucoin_close_before_high_low_order():
    payload = {"code": "200000", "data": [
        [str(ts), str(o), str(c), str(h), str(l), str(v), "150"]
        for ts, o, h, l, c, v in reversed(_rows())]}
    bars, url = _fetch(KucoinPublicMarketDataAdapter(), payload, "BTC-USDT")
    _check(bars, "BTC-USDT")
    assert "api.kucoin.com/api/v1/market/candles" in url
    assert "symbol=BTC-USDT" in url
    payload["code"] = "400100"
    with pytest.raises(ValueError, match="invalid_kucoin_candles_response"):
        _fetch(KucoinPublicMarketDataAdapter(), payload, "BTC-USDT")


def test_gate_only_closed_candles():
    rows = [[str(ts), "150", str(c), str(h), str(l), str(o), str(v), "true"]
            for ts, o, h, l, c, v in _rows()]
    rows.append([str(BASE + 240), "1", "104", "105", "103", "104", "1",
                 "false"])  # still forming, at END
    bars, url = _fetch(GatePublicMarketDataAdapter(), rows, "BTC-USDT")
    _check(bars, "BTC-USDT")
    assert all(b["is_closed"] is True for b in bars)
    assert "api.gateio.ws/api/v4/spot/candlesticks" in url
    assert "currency_pair=BTC_USDT" in url
    rows[0][7] = "yes"
    with pytest.raises(ValueError, match="invalid_gate_candle"):
        _fetch(GatePublicMarketDataAdapter(), rows, "BTC-USDT")


def test_htx_channel_echo_and_amount_volume():
    payload = {"ch": "market.btcusdt.kline.1min", "status": "ok", "ts": 1,
               "data": [{"id": ts, "open": o, "close": c, "low": l,
                         "high": h, "amount": v, "vol": 150.0, "count": 3}
                        for ts, o, h, l, c, v in reversed(_rows())]}
    bars, url = _fetch(HtxPublicMarketDataAdapter(), payload, "BTCUSDT")
    _check(bars, "BTCUSDT")
    assert "api.huobi.pro/market/history/kline" in url
    assert "symbol=btcusdt" in url
    payload["ch"] = "market.btcusd.kline.1min"  # USD echo != USDT request
    with pytest.raises(ValueError, match="invalid_htx_kline_response"):
        _fetch(HtxPublicMarketDataAdapter(), payload, "BTCUSDT")


def test_bitfinex_usd_pair_and_close_order():
    rows = [[ts * 1000, o, c, h, l, v] for ts, o, h, l, c, v in _rows()]
    bars, url = _fetch(BitfinexPublicMarketDataAdapter(), rows, "BTC-USD")
    _check(bars, "BTC-USD")
    assert "api-pub.bitfinex.com/v2/candles/trade:1m:tBTCUSD/hist" in url
    rows[0][0] += 1
    with pytest.raises(ValueError, match="invalid_bitfinex_candle_timestamp"):
        _fetch(BitfinexPublicMarketDataAdapter(), rows, "BTC-USD")


def test_mexc_klines_and_close_time_check():
    rows = [[ts * 1000, str(o), str(h), str(l), str(c), str(v),
             (ts + 60) * 1000, "150"] for ts, o, h, l, c, v in _rows()]
    bars, url = _fetch(MexcPublicMarketDataAdapter(), rows, "BTCUSDT")
    _check(bars, "BTCUSDT")
    assert "api.mexc.com/api/v3/klines" in url and "symbol=BTCUSDT" in url
    rows[0][6] += 60000
    with pytest.raises(ValueError, match="invalid_mexc_kline_timestamp"):
        _fetch(MexcPublicMarketDataAdapter(), rows, "BTCUSDT")


@pytest.mark.parametrize("adapter,symbol", [
    (KucoinPublicMarketDataAdapter(), "BTCUSDT"),
    (KucoinPublicMarketDataAdapter(), "btc-usdt"),
    (GatePublicMarketDataAdapter(), "BTC_USDT"),
    (HtxPublicMarketDataAdapter(), "BTC-USDT"),
    (HtxPublicMarketDataAdapter(), "btcusdt"),
    (BitfinexPublicMarketDataAdapter(), "BTCUSD"),
    (MexcPublicMarketDataAdapter(), "BTC-USDT"),
])
def test_strict_symbols_rejected_before_fetch(adapter, symbol):
    with patch("osiris_api.public_market_data._get") as get:
        with pytest.raises(ValueError):
            adapter.fetch_bars(symbol, START, END)
        get.assert_not_called()


def test_parse_never_conflates_usdt_with_usd():
    assert parse_keyless_symbol("kucoin-public", "BTC-USDT").quote == "USDT"
    assert parse_keyless_symbol("gate-public", "BTC-USDT").quote == "USDT"
    assert parse_keyless_symbol("htx-public", "BTCUSDT").quote == "USDT"
    assert parse_keyless_symbol("mexc-public", "BTCUSDT").quote == "USDT"
    assert parse_keyless_symbol("bitfinex-public", "BTC-USD").quote == "USD"
    for provider, symbol in [("kucoin-public", "BTCUSDT"),
                             ("htx-public", "BTC-USDT"),
                             ("bitfinex-public", "btc-usd")]:
        with pytest.raises(ValueError):
            parse_keyless_symbol(provider, symbol)


def test_probe_fail_closed_when_upstream_down():
    class Down:
        mode = "public"

        def fetch_bars(self, symbol, start, end):
            raise RuntimeError("public_market_data_upstream_unavailable")

    for provider in sorted(NEW):
        gateway = MarketDataGateway()
        _, _, asset, reference = KEYLESS_PROVIDERS[provider]
        gateway.register_adapter(provider, Down(),
                                 supported_asset_classes=[asset],
                                 entitlement_reference=reference)
        with pytest.raises(ValueError, match="keyless_connection_unavailable"):
            probe_keyless(provider, gateway=gateway)
