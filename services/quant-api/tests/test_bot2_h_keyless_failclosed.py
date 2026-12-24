"""Keyless/ghost provider hardening: fail closed, never launder claims.

No live network: every upstream byte string is fabricated locally and
injected through the existing ``_get`` / fake-gateway seams. Keyless data
stays ``licensed=false`` with no relay/redistribution/live authorization;
these tests pin the provider layer refusing malformed, future-dated,
oversized, duplicate-key, or claim-carrying input instead of repairing it.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request

import pytest

from osiris_api import safe_http
from osiris_api.data.ghost_sniffer import (
    GhostSnifferRefused,
    parse_frame,
    verify_provenance,
)
from osiris_api.global_market_watch import PROVIDER_BINANCE, PROVIDER_OKX
from osiris_api.keyless_connection import probe_keyless, provenance
from osiris_api.public_market_data import (
    BinancePublicMarketDataAdapter,
    BybitPublicMarketDataAdapter,
    CoinbasePublicMarketDataAdapter,
    FrankfurterEcbDailyMarketDataAdapter,
    StooqDailyMarketDataAdapter,
    _get,
)
from osiris_api.safe_http import open_https_get
from osiris_api.stream_watch import parse_stream_message, run_stream_watch

PAST = datetime(2026, 11, 2, tzinfo=timezone.utc)
PAST_S = int(PAST.timestamp())
PAST_MS = PAST_S * 1000


def _fetch(adapter, payload, symbol, start, end):
    if isinstance(payload, (dict, list)):
        payload = json.dumps(payload).encode()
    with patch("osiris_api.public_market_data._get", return_value=payload):
        return adapter.fetch_bars(symbol, start, end)


# --- public_market_data: duplicate JSON keys must not launder identity ---

def test_bybit_duplicate_symbol_key_refused():
    row = [str(PAST_MS), "100", "110", "95", "105", "12.5", "turnover"]
    raw = (
        '{"retCode":0,"result":{"category":"spot","symbol":"ETHUSDT",'
        '"symbol":"BTCUSDT","list":[' + json.dumps(row) + "]}}"
    ).encode()
    with pytest.raises(ValueError, match="invalid_bybit_kline_response"):
        _fetch(BybitPublicMarketDataAdapter(), raw, "BTCUSDT",
               "2026-11-02T00:00:00Z", "2026-11-02T00:05:00Z")


def test_frankfurter_duplicate_rate_date_refused():
    raw = (
        '{"base":"EUR","amount":1.0,"rates":{"2026-11-02":{"USD":1.1},'
        '"2026-11-02":{"USD":9.9}}}'
    ).encode()
    with pytest.raises(ValueError, match="invalid_frankfurter_response"):
        _fetch(FrankfurterEcbDailyMarketDataAdapter(), raw, "EUR-USD",
               "2026-11-02T00:00:00Z", "2026-11-03T00:00:00Z")


def test_frankfurter_bool_amount_and_future_rate_refused():
    payload = {"base": "EUR", "amount": True,
               "rates": {"2026-11-02": {"USD": 1.1}}}
    with pytest.raises(ValueError, match="invalid_frankfurter_response"):
        _fetch(FrankfurterEcbDailyMarketDataAdapter(), payload, "EUR-USD",
               "2026-11-02T00:00:00Z", "2026-11-03T00:00:00Z")
    future = (datetime.now(timezone.utc) + timedelta(days=30)).date()
    payload = {"base": "EUR", "amount": 1.0,
               "rates": {future.isoformat(): {"USD": 1.1}}}
    start = (future - timedelta(days=1)).isoformat() + "T00:00:00Z"
    end = (future + timedelta(days=1)).isoformat() + "T00:00:00Z"
    with pytest.raises(ValueError, match="invalid_frankfurter_response"):
        _fetch(FrankfurterEcbDailyMarketDataAdapter(), payload, "EUR-USD",
               start, end)


# --- public_market_data: price/volume bounds and coercion ---

@pytest.mark.parametrize("bad", ["1e13", "1_000", " 100 ", "inf", "9" * 100])
def test_coinbase_unbounded_or_coerced_price_refused(bad):
    row = [PAST_S, bad, bad, bad, bad, 1]
    with pytest.raises(ValueError, match="invalid_market_data_ohlcv"):
        _fetch(CoinbasePublicMarketDataAdapter(), [row], "BTC-USD",
               "2026-11-02T00:00:00Z", "2026-11-02T00:05:00Z")


def test_coinbase_unbounded_volume_refused():
    row = [PAST_S, 99, 102, 100, 101, "1e19"]
    with pytest.raises(ValueError, match="invalid_market_data_ohlcv"):
        _fetch(CoinbasePublicMarketDataAdapter(), [row], "BTC-USD",
               "2026-11-02T00:00:00Z", "2026-11-02T00:05:00Z")


# --- public_market_data: future-dated bars never returned ---

def test_coinbase_future_candle_refused():
    future = datetime.now(timezone.utc).replace(second=0, microsecond=0) \
        + timedelta(hours=2)
    row = [int(future.timestamp()), 99, 102, 100, 101, 1]
    with pytest.raises(ValueError, match="invalid_coinbase_candle_timestamp"):
        _fetch(CoinbasePublicMarketDataAdapter(), [row], "BTC-USD",
               future.isoformat(), (future + timedelta(minutes=5)).isoformat())


def test_bybit_future_candle_refused():
    future = datetime.now(timezone.utc).replace(second=0, microsecond=0) \
        + timedelta(hours=2)
    row = [str(int(future.timestamp() * 1000)), "100", "110", "95", "105",
           "1", "105"]
    payload = {"retCode": 0, "result": {"category": "spot",
               "symbol": "BTCUSDT", "list": [row]}}
    with pytest.raises(ValueError, match="invalid_bybit_kline_timestamp"):
        _fetch(BybitPublicMarketDataAdapter(), payload, "BTCUSDT",
               future.isoformat(), (future + timedelta(minutes=5)).isoformat())


# --- Binance: integer aligned open time, exact close time ---

@pytest.mark.parametrize("open_ms,close_ms", [
    (PAST_MS + 0.5, PAST_MS + 59999),      # fractional float timestamp
    (PAST_MS + 30000, PAST_MS + 89999),    # unaligned to the minute
    (PAST_MS, PAST_MS + 10**12),           # close far in the future
    (str(PAST_MS), PAST_MS + 59999),       # string coercion
])
def test_binance_malformed_kline_times_refused(open_ms, close_ms):
    row = [open_ms, "100", "110", "95", "105", "12.5", close_ms,
           "1300", 10, "6", "600", "0"]
    with pytest.raises(ValueError, match="invalid_binance_kline_timestamp"):
        _fetch(BinancePublicMarketDataAdapter(), [row], "BTCUSDT",
               "2026-11-02T00:00:00Z", "2026-11-02T00:05:00Z")


# --- Stooq CSV: strict header, mapped date errors, bounded rows, no future ---

def _stooq(payload, start="2026-11-02T00:00:00Z", end="2026-11-03T00:00:00Z"):
    return _fetch(StooqDailyMarketDataAdapter(), payload, "spy.us", start, end)


def test_stooq_duplicate_or_extra_header_refused():
    dup = b"Date,Date,Open,High,Low,Close,Volume\n2026-11-02,2026-11-02,10,12,9,11,1000\n"
    with pytest.raises(ValueError, match="invalid_stooq_csv"):
        _stooq(dup)
    extra = b"Date,Open,High,Low,Close,Volume,Licensed\n2026-11-02,10,12,9,11,1000,true\n"
    with pytest.raises(ValueError, match="invalid_stooq_csv"):
        _stooq(extra)


def test_stooq_invalid_date_is_mapped_error_not_crash():
    bad = b"Date,Open,High,Low,Close,Volume\nnot-a-date,10,12,9,11,1000\n"
    with pytest.raises(ValueError, match="invalid_stooq_csv_response"):
        _stooq(bad)


def test_stooq_future_row_and_row_flood_refused():
    future = (datetime.now(timezone.utc) + timedelta(days=30)).date()
    payload = ("Date,Open,High,Low,Close,Volume\n"
               f"{future.isoformat()},10,12,9,11,1000\n").encode()
    start = (future - timedelta(days=1)).isoformat() + "T00:00:00Z"
    end = (future + timedelta(days=1)).isoformat() + "T00:00:00Z"
    with pytest.raises(ValueError, match="invalid_stooq_csv_response"):
        _stooq(payload, start, end)
    flood = b"Date,Open,High,Low,Close,Volume\n" + \
        b"2020-01-01,10,12,9,11,1000\n" * 10001
    with pytest.raises(ValueError, match="stooq_response_exceeds_limit"):
        _stooq(flood)


# --- bounded timeouts at both fetch layers ---

@pytest.mark.parametrize("timeout", [None, float("inf"), float("nan"), 0, -1, True, 31])
def test_public_get_rejects_unbounded_timeout(timeout):
    with patch("osiris_api.public_market_data.urlopen") as opener:
        with pytest.raises(ValueError, match="invalid_http_timeout"):
            _get("https://api.exchange.coinbase.com/products", timeout=timeout)
    opener.assert_not_called()


@pytest.mark.parametrize("timeout", [None, float("inf"), float("nan"), 0, -1, True, 31])
def test_safe_http_rejects_unbounded_timeout(timeout):
    request = Request("https://api.exchange.coinbase.com/products")
    with pytest.raises(URLError):
        open_https_get(request, timeout=timeout)


def test_safe_http_rejects_same_origin_path_change(monkeypatch):
    class Response:
        status = 200

        def geturl(self):
            return "https://api.exchange.coinbase.com/other-path"

        def close(self):
            pass

    class Opener:
        def open(self, request, timeout):
            return Response()

    monkeypatch.setattr(safe_http, "build_opener", lambda *h: Opener())
    request = Request("https://api.exchange.coinbase.com/products")
    with pytest.raises(URLError):
        open_https_get(request, timeout=8)


# --- stream_watch parse layer ---

def _binance_frame(**overrides):
    data = {"e": "24hrMiniTicker", "E": PAST_MS, "s": "BTCUSDT",
            "c": "69001.0", "v": "1"}
    data.update(overrides)
    return json.dumps({"data": data})


def test_stream_frame_size_utf8_and_duplicate_keys_refused():
    with pytest.raises(ValueError, match="invalid_stream_frame"):
        parse_stream_message(PROVIDER_BINANCE, "x" * 300_000)
    with pytest.raises(ValueError, match="invalid_stream_frame"):
        parse_stream_message(PROVIDER_BINANCE, b"\xff\xfe{}")
    dup = ('{"data":{"e":"24hrMiniTicker","s":"ETHUSDT","s":"BTCUSDT",'
           '"c":"1","v":"1"}}')
    with pytest.raises(ValueError, match="invalid_stream_frame"):
        parse_stream_message(PROVIDER_BINANCE, dup)
    with pytest.raises(ValueError, match="invalid_stream_frame"):
        parse_stream_message(PROVIDER_BINANCE, "[" * 5000 + "]" * 5000)


def test_stream_malformed_instrument_and_provider_refused():
    with pytest.raises(ValueError):
        parse_stream_message(PROVIDER_BINANCE, _binance_frame(s=["BTCUSDT"]))
    with pytest.raises(ValueError):
        parse_stream_message(PROVIDER_BINANCE, _binance_frame(s="B" * 100))
    with pytest.raises(ValueError, match="unknown_stream_source"):
        parse_stream_message(["binance"], _binance_frame())


def test_stream_volume_coercion_never_negative_or_bool():
    for bad in ("-5", True, "1e30", "9" * 100):
        quotes = parse_stream_message(PROVIDER_BINANCE, _binance_frame(v=bad))
        assert quotes[0]["volume_24h"] is None


def test_stream_okx_batch_bounded():
    row = {"instId": "BTC-USDT", "last": "1", "volCcy24h": "1",
           "ts": str(PAST_MS)}
    frame = json.dumps({"data": [row] * 101})
    with pytest.raises(ValueError, match="invalid_stream_frame"):
        parse_stream_message(PROVIDER_OKX, frame)


def test_run_stream_watch_validates_bounds_and_allowlist():
    with pytest.raises(ValueError, match="invalid_max_age_seconds"):
        run_stream_watch(object(), stream_seconds=5,
                         max_age_seconds=float("nan"))
    with pytest.raises(ValueError, match="providers_not_allowlisted"):
        run_stream_watch(object(), stream_seconds=5,
                         allowed_providers={"made-up-feed"})
    with pytest.raises(ValueError, match="invalid_stream_watchlist"):
        run_stream_watch(object(), stream_seconds=5,
                         watchlist={PROVIDER_BINANCE: "BTCUSDT"})


# --- ghost_sniffer provenance: no claim laundering ---

def _observation(**overrides):
    payload = json.dumps({"price": 69000.5}, separators=(",", ":"),
                         sort_keys=True)
    obs = {
        "schema": "osiris.observation.v1",
        "instrument": "BTCUSDT",
        "observed_at": PAST.isoformat(),
        "provider": PROVIDER_BINANCE,
        "payload": payload,
        "payload_sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }
    obs.update(overrides)
    return obs


def test_verify_provenance_refuses_claim_fields():
    for claim in ("licensed", "relay_to_peers_authorized",
                  "redistribution_authorized", "live_trading_authorized"):
        with pytest.raises(GhostSnifferRefused):
            verify_provenance(_observation(**{claim: True}))


def test_verify_provenance_refuses_bad_timestamp_and_types():
    for bad in ("not-a-time", "2026-11-02T00:00:00", "x" * 100):
        with pytest.raises(GhostSnifferRefused):
            verify_provenance(_observation(observed_at=bad))
    with pytest.raises(GhostSnifferRefused):
        verify_provenance(_observation(provider=["binance"]))
    with pytest.raises(GhostSnifferRefused):
        verify_provenance(_observation(instrument="B" * 100))


def test_verify_provenance_refuses_duplicate_keys_and_oversize():
    payload = '{"price":1,"price":69000.5}'
    obs = _observation(
        payload=payload,
        payload_sha256=hashlib.sha256(payload.encode()).hexdigest())
    with pytest.raises(GhostSnifferRefused):
        verify_provenance(obs)
    big = json.dumps({"price": 1, "pad": "x" * 300_000})
    obs = _observation(
        payload=big,
        payload_sha256=hashlib.sha256(big.encode()).hexdigest())
    with pytest.raises(GhostSnifferRefused):
        verify_provenance(obs)


def test_parse_frame_refuses_bad_provider_type_and_huge_price():
    with pytest.raises(GhostSnifferRefused):
        parse_frame(["binance"], "{}")
    with pytest.raises(GhostSnifferRefused):
        parse_frame(PROVIDER_BINANCE, _binance_frame(c="1e13"))


# --- keyless_connection probe: gateway result is not trusted blindly ---

class _FakeGateway:
    def __init__(self, result):
        self.result = result

    def fetch_bars(self, provider, symbol, start, end, *, asset_class):
        return self.result


def _bar(event_time, symbol="BTC-USD"):
    return {"symbol": symbol, "event_time": event_time, "open": 1.0,
            "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}


def test_probe_refuses_unhashable_provider():
    with pytest.raises(ValueError, match="unsupported_keyless_provider"):
        provenance(["coinbase-public"])
    with pytest.raises(ValueError, match="unsupported_keyless_provider"):
        probe_keyless(["coinbase-public"])


def test_probe_refuses_future_mismatched_or_wrong_symbol_bars():
    now = datetime.now(timezone.utc)
    future = (now + timedelta(hours=2)).isoformat()
    cases = [
        {"bars": [_bar(future)], "bars_returned": 1},
        {"bars": [_bar(now.isoformat())], "bars_returned": 99},
        {"bars": [_bar(now.isoformat(), symbol="ETH-USD")],
         "bars_returned": 1},
        {"bars": [_bar("not-a-time")], "bars_returned": 1},
    ]
    for result in cases:
        with pytest.raises(ValueError, match="keyless_connection_unavailable"):
            probe_keyless("coinbase-public", gateway=_FakeGateway(result),
                          clock=lambda: now)
