"""Unauthenticated, read-only public market-data adapters.

No adapter in this module submits orders or requires broker credentials.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import csv
import io
import json
import math
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

# Redirect/proxy-refusing opener: bytes must come from the exact
# reviewed https origin they are labelled as (see safe_http).
from .safe_http import open_https_get as urlopen
from typing import Any

_ALLOWED_GRANULARITIES = frozenset({60, 300, 900, 3600, 21600, 86400})
MAX_PUBLIC_RESPONSE_BYTES = 2_097_152
#: Sanity bounds, not market claims: no keyless spot price or base volume
#: comes near these, and anything beyond them would overflow downstream
#: float arithmetic instead of describing a real bar.
MAX_BAR_PRICE = 1e12
MAX_BAR_VOLUME = 1e18
_NUMBER_TEXT = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?")


def _reject_duplicate_keys(pairs: list) -> dict:
    """``json.loads`` last-wins would let a payload carry two different
    values for an identity field (symbol echo, code, rate date) and have
    only the second one checked -- duplicate keys are refused outright."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _loads(raw: bytes, error: str) -> Any:
    try:
        return json.loads(raw.decode("utf-8"),
                          object_pairs_hook=_reject_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(error) from exc


def _time_range(start: str, end: str) -> tuple[datetime, datetime]:
    if (not isinstance(start, str) or not isinstance(end, str)
            or len(start) > 64 or len(end) > 64):
        raise ValueError("invalid_market_data_time_range")
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_market_data_time_range") from exc
    if first.tzinfo is None or last.tzinfo is None or last <= first:
        raise ValueError("invalid_market_data_time_range")
    first, last = first.astimezone(timezone.utc), last.astimezone(timezone.utc)
    # Epoch arithmetic downstream assumes a representable window; a
    # year-0001 or year-9999 range is a caller bug, not history.
    if not (datetime(1970, 1, 1, tzinfo=timezone.utc) <= first
            and last <= datetime(2100, 1, 1, tzinfo=timezone.utc)):
        raise ValueError("invalid_market_data_time_range")
    return first, last


def _get(url: str, *, timeout: float = 8.0) -> bytes:
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or not 0 < timeout <= 30):
        raise ValueError("invalid_http_timeout")
    request = Request(url, headers={
        "Accept": "application/json,text/csv",
        "User-Agent": "Osiris-Eye/0.2 public-market-data",
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_PUBLIC_RESPONSE_BYTES + 1)
            if len(raw) > MAX_PUBLIC_RESPONSE_BYTES:
                raise ValueError("public_market_data_response_too_large")
            return raw
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("public_market_data_upstream_unavailable") from exc


def _bar(symbol: str, timestamp: datetime, available_at: str,
         open_price: Any, high: Any, low: Any, close: Any, volume: Any) -> dict[str, Any]:
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        raise ValueError("invalid_market_data_timestamp")
    raw_values = (open_price, high, low, close, volume)
    # No silent coercion: bools, containers, padded/underscored/inf/nan
    # text and unbounded digit strings are malformed bars, not numbers.
    for value in raw_values:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ValueError("invalid_market_data_ohlcv")
        if isinstance(value, str) and (
                len(value) > 64 or not _NUMBER_TEXT.fullmatch(value)):
            raise ValueError("invalid_market_data_ohlcv")
    try:
        values = [float(value) for value in raw_values]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid_market_data_ohlcv") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("invalid_market_data_ohlcv")
    open_value, high_value, low_value, close_value, volume_value = values
    if (max(open_value, high_value, low_value, close_value) > MAX_BAR_PRICE
            or volume_value > MAX_BAR_VOLUME):
        raise ValueError("invalid_market_data_ohlcv")
    if (min(open_value, high_value, low_value, close_value) <= 0
            or volume_value < 0
            or high_value < max(open_value, close_value, low_value)
            or low_value > min(open_value, close_value, high_value)):
        raise ValueError("inconsistent_market_data_ohlcv")
    return {
        "symbol": symbol,
        "event_time": timestamp.astimezone(timezone.utc).isoformat(),
        "available_at": available_at,
        "open": open_value, "high": high_value, "low": low_value,
        "close": close_value, "volume": volume_value,
    }


class CoinbasePublicMarketDataAdapter:
    """Fetch public Coinbase Exchange OHLCV candles without API credentials."""

    name = "Coinbase Exchange public market data"
    mode = "public"

    def __init__(self, *, granularity: int = 60, timeout_seconds: float = 8.0) -> None:
        if type(granularity) is not int or granularity not in _ALLOWED_GRANULARITIES:
            raise ValueError("unsupported_candle_granularity")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or not 1 <= timeout_seconds <= 30):
            raise ValueError("invalid_http_timeout")
        self.granularity, self.timeout_seconds = granularity, timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if not isinstance(symbol, str):
            raise ValueError("coinbase_symbol_must_be_BASE-QUOTE")
        product_id = symbol.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{2,15}-[A-Z0-9]{2,15}", product_id):
            raise ValueError("coinbase_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > self.granularity * 300:
            raise ValueError("requested_range_exceeds_300_candles")
        query = urlencode({
            "granularity": self.granularity,
            "start": first.isoformat(), "end": last.isoformat(),
        })
        payload = _loads(_get(
            f"https://api.exchange.coinbase.com/products/{product_id}/candles?{query}",
            timeout=self.timeout_seconds,
        ), "invalid_coinbase_candles_response")
        if not isinstance(payload, list) or len(payload) > 300:
            raise ValueError("invalid_coinbase_candles_response")
        retrieved_at = datetime.now(timezone.utc)
        available = retrieved_at.isoformat()
        bars = []
        seen = set()
        for candle in payload:
            if not isinstance(candle, list) or len(candle) != 6:
                raise ValueError("invalid_coinbase_candle")
            timestamp, low, high, open_price, close, volume = candle
            if isinstance(timestamp, bool) or not isinstance(timestamp, int):
                raise ValueError("invalid_coinbase_candle_timestamp")
            try:
                opened_at = datetime.fromtimestamp(timestamp, timezone.utc)
                closed_at = opened_at + timedelta(seconds=self.granularity)
            except (OverflowError, OSError, ValueError) as exc:
                raise ValueError("invalid_coinbase_candle_timestamp") from exc
            if timestamp % self.granularity:
                raise ValueError("invalid_coinbase_candle_timestamp")
            if opened_at > retrieved_at:
                # A candle that opens in the future is not market data;
                # a still-forming current candle stays allowed and is
                # flagged is_closed=False below.
                raise ValueError("invalid_coinbase_candle_timestamp")
            bar = _bar(product_id, opened_at, available, open_price, high, low, close, volume)
            # Coinbase documents that responses can contain candles preceding
            # start. Never let those observations enter the requested history.
            if opened_at < first or opened_at >= last:
                continue
            if timestamp in seen:
                raise ValueError("duplicate_coinbase_candle")
            seen.add(timestamp)
            bar.update({"candle_end_time": closed_at.isoformat(),
                        "is_closed": closed_at <= retrieved_at})
            bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class BinancePublicMarketDataAdapter:
    """Fetch public Binance Spot klines; no API key or trading permission is used."""

    name = "Binance public spot market data"
    mode = "public"

    def __init__(self, *, interval: str = "1m", timeout_seconds: float = 8.0) -> None:
        if interval not in {"1m", "5m", "15m", "1h", "4h", "1d"}:
            raise ValueError("unsupported_binance_interval")
        if type(timeout_seconds) not in (int, float) \
                or not 1 <= timeout_seconds <= 30:
            raise ValueError("invalid_http_timeout")
        self.interval, self.timeout_seconds = interval, timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if not isinstance(symbol, str):
            raise ValueError("invalid_binance_symbol")
        product = symbol.strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{5,20}", product):
            raise ValueError("invalid_binance_symbol")
        first, last = _time_range(start, end)
        interval_seconds = {
            "1m": 60, "5m": 300, "15m": 900,
            "1h": 3600, "4h": 14400, "1d": 86400,
        }[self.interval]
        if (last - first).total_seconds() > interval_seconds * 1000:
            raise ValueError("requested_range_exceeds_binance_limit")
        query = urlencode({
            "symbol": product, "interval": self.interval,
            "startTime": int(first.timestamp() * 1000),
            "endTime": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _loads(_get(
            f"https://api.binance.com/api/v3/klines?{query}",
            timeout=self.timeout_seconds,
        ), "invalid_binance_klines_response")
        if not isinstance(payload, list) or len(payload) > 1000:
            raise ValueError("invalid_binance_klines_response")
        received = datetime.now(timezone.utc)
        available = received.isoformat()
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 12:
                raise ValueError("invalid_binance_kline")
            try:
                # Integer epoch ms, aligned to the interval, with the
                # exact close instant: fractional/unaligned/string times
                # and far-future closes are malformed, not coerced.
                if (type(row[0]) is not int or type(row[6]) is not int
                        or row[0] % (interval_seconds * 1000)
                        or row[6] != row[0] + interval_seconds * 1000 - 1):
                    raise ValueError("invalid_binance_kline_timestamp")
                timestamp = datetime.fromtimestamp(row[0] / 1000, timezone.utc)
                if timestamp > received:
                    raise ValueError("invalid_binance_kline_timestamp")
                bar = _bar(product, timestamp, available, row[1], row[2],
                           row[3], row[4], row[5])
                if timestamp < first or timestamp >= last:
                    raise ValueError("binance_kline_outside_requested_range")
            except (OverflowError, OSError) as exc:
                raise ValueError("invalid_binance_kline_timestamp") from exc
            if bar["event_time"] in seen:
                raise ValueError("duplicate_binance_kline")
            seen.add(bar["event_time"])
            bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class KrakenPublicMarketDataAdapter:
    """Explicit BTC/USD and ETH/USD public minute candles, without credentials.

    Kraken includes its current uncommitted candle. Only fully closed records
    inside the requested interval are returned. No USD/USDT substitution occurs.
    """

    name = "Kraken public USD spot market data"
    mode = "public"
    PRODUCTS = {"BTC-USD": ("XBTUSD", "XXBTZUSD"), "ETH-USD": ("ETHUSD", "XETHZUSD")}

    def __init__(self, *, timeout_seconds: float = 8.0):
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 1 <= timeout_seconds <= 30):
            raise ValueError("invalid_http_timeout")
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if symbol not in self.PRODUCTS:
            raise ValueError("unsupported_kraken_usd_product")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 720 * 60:
            raise ValueError("requested_range_exceeds_kraken_limit")
        pair, result_key = self.PRODUCTS[symbol]
        query = urlencode({"pair": pair, "interval": 1, "since": int(first.timestamp())})
        payload = _loads(_get("https://api.kraken.com/0/public/OHLC?" + query,
                              timeout=self.timeout_seconds),
                         "invalid_kraken_response")
        if (not isinstance(payload, dict) or payload.get("error") != []
                or not isinstance(payload.get("result"), dict)
                or set(payload["result"]) != {result_key, "last"}):
            raise ValueError("invalid_kraken_response")
        raw = payload["result"][result_key]
        if not isinstance(raw, list) or len(raw) > 721:
            raise ValueError("invalid_kraken_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in raw:
            if (not isinstance(row, list) or len(row) != 8
                    or type(row[0]) is not int or row[0] % 60
                    or type(row[7]) is not int or row[7] < 0):
                raise ValueError("invalid_kraken_candle")
            try:
                opened = datetime.fromtimestamp(row[0], timezone.utc)
                closed = opened + timedelta(minutes=1)
            except (ValueError, OSError, OverflowError):
                raise ValueError("invalid_kraken_candle") from None
            if row[0] in seen:
                raise ValueError("duplicate_kraken_candle")
            seen.add(row[0])
            bar = _bar(symbol, opened, received.isoformat(), row[1], row[2], row[3], row[4], row[6])
            if opened < first or closed > last or closed > received:
                continue
            bar.update(candle_end_time=closed.isoformat(), is_closed=True)
            bars.append(bar)
        return sorted(bars, key=lambda row: row["event_time"])


class StooqDailyMarketDataAdapter:
    """Fetch best-effort daily historical OHLCV CSV from Stooq; not a real-time feed."""

    name = "Stooq daily historical market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        if type(timeout_seconds) not in (int, float) \
                or not 1 <= timeout_seconds <= 30:
            raise ValueError("invalid_http_timeout")
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if not isinstance(symbol, str):
            raise ValueError("invalid_stooq_symbol")
        ticker = symbol.strip().lower()
        if not re.fullmatch(r"[a-z0-9.^_-]{1,24}", ticker):
            raise ValueError("invalid_stooq_symbol")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 5000 * 86400:
            raise ValueError("requested_range_exceeds_stooq_limit")
        query = urlencode({
            "s": ticker, "d1": first.strftime("%Y%m%d"),
            "d2": last.strftime("%Y%m%d"), "i": "d",
        })
        raw = _get(f"https://stooq.com/q/d/l/?{query}", timeout=self.timeout_seconds)
        try:
            reader = csv.DictReader(io.StringIO(raw.decode("utf-8")))
            # Exact header: a duplicated column would let DictReader
            # last-wins launder which Date/Close was checked, and an
            # extra column is not the reviewed CSV shape.
            if (not reader.fieldnames
                    or len(reader.fieldnames) != 6
                    or set(reader.fieldnames) != {
                        "Date", "Open", "High", "Low", "Close", "Volume"}):
                raise ValueError("invalid_stooq_csv_header")
            received = datetime.now(timezone.utc)
            available = received.isoformat()
            bars, seen = [], set()
            rows = 0
            for row in reader:
                rows += 1
                if rows > 10000:
                    raise ValueError("stooq_response_exceeds_limit")
                if None in row or any(value is None for value in row.values()):
                    raise ValueError("invalid_stooq_csv_response")
                day = datetime.strptime(row["Date"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                # Never return bars outside the requested window: a row
                # after `end` is future data relative to the request
                # (lookahead), whatever the upstream chose to send.
                if day < first or day >= last:
                    continue
                if day.date() > received.date():
                    # Inside the window but dated after today: not an
                    # observed daily bar, whatever the window asked for.
                    raise ValueError("invalid_stooq_csv_response")
                if day in seen:
                    raise ValueError("duplicate_stooq_bar")
                seen.add(day)
                bars.append(_bar(ticker.upper(), day, available, row["Open"], row["High"],
                                 row["Low"], row["Close"], row["Volume"]))
                if len(bars) > 5000:
                    raise ValueError("stooq_response_exceeds_limit")
            return sorted(bars, key=lambda bar: bar["event_time"])
        except (UnicodeDecodeError, KeyError, TypeError, ValueError) as exc:
            # Preserve the specific fail-closed codes above; map only
            # raw parse failures (bad date, bad encoding) to the
            # response error instead of leaking them as crashes.
            if str(exc) in {
                    "invalid_stooq_csv_header", "invalid_stooq_csv_response",
                    "duplicate_stooq_bar", "stooq_response_exceeds_limit",
                    "invalid_market_data_ohlcv",
                    "inconsistent_market_data_ohlcv"}:
                raise
            raise ValueError("invalid_stooq_csv_response") from exc


def _check_timeout(timeout_seconds: float) -> None:
    if (type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or not 1 <= timeout_seconds <= 30):
        raise ValueError("invalid_http_timeout")


def _json_get(url: str, *, timeout: float, error: str) -> Any:
    return _loads(_get(url, timeout=timeout), error)


def _pair_symbol(symbol: Any, error: str) -> tuple[str, str, str]:
    """Strict BASE-QUOTE; USDT is never rewritten to USD or vice versa."""
    if not isinstance(symbol, str) or not re.fullmatch(
            r"[A-Z0-9]{2,15}-[A-Z0-9]{2,15}", symbol):
        raise ValueError(error)
    base, quote = symbol.split("-", 1)
    return symbol, base, quote


def _epoch_bar(symbol: str, epoch_seconds: Any, step_seconds: int,
               available: str, received: datetime, first: datetime,
               last: datetime, ohlcv: tuple, error: str) -> dict[str, Any] | None:
    if isinstance(epoch_seconds, bool) or not isinstance(epoch_seconds, int):
        raise ValueError(error)
    if epoch_seconds % step_seconds:
        raise ValueError(error)
    try:
        opened = datetime.fromtimestamp(epoch_seconds, timezone.utc)
        closed = opened + timedelta(seconds=step_seconds)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError(error) from exc
    if opened > received:
        # Future-dated candle: refuse, never present it as observed
        # data. A still-forming current candle (opened <= received)
        # remains allowed and is flagged is_closed=False.
        raise ValueError(error)
    bar = _bar(symbol, opened, available, *ohlcv)
    if opened < first or opened >= last:
        return None
    bar.update({"candle_end_time": closed.isoformat(),
                "is_closed": closed <= received})
    return bar


class BitstampPublicMarketDataAdapter:
    """Fetch public Bitstamp OHLC without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USD and BTC-USDT are different
    markets); the response pair must echo the requested base/quote.
    """

    name = "Bitstamp public spot market data"
    mode = "public"
    _STEPS = frozenset({60, 180, 300, 900, 1800, 3600, 7200, 14400,
                         21600, 43200, 86400, 259200})

    def __init__(self, *, step: int = 60, timeout_seconds: float = 8.0) -> None:
        if type(step) is not int or step not in self._STEPS:
            raise ValueError("unsupported_bitstamp_step")
        _check_timeout(timeout_seconds)
        self.step, self.timeout_seconds = step, timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(symbol, "bitstamp_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        span = (last - first).total_seconds()
        if span > self.step * 1000:
            raise ValueError("requested_range_exceeds_bitstamp_limit")
        limit = min(1000, int(span // self.step) + 2)
        query = urlencode({
            "step": self.step, "limit": limit,
            "start": int(first.timestamp()), "end": int(last.timestamp()),
        })
        payload = _json_get(
            f"https://www.bitstamp.net/api/v2/ohlc/{base.lower()}{quote.lower()}/?{query}",
            timeout=self.timeout_seconds, error="invalid_bitstamp_ohlc_response")
        data = payload.get("data") if isinstance(payload, dict) else None
        if (not isinstance(data, dict) or data.get("pair") != f"{base}/{quote}"
                or not isinstance(data.get("ohlc"), list)
                or len(data["ohlc"]) > 1000):
            raise ValueError("invalid_bitstamp_ohlc_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in data["ohlc"]:
            if not isinstance(row, dict) or set(row) != {
                    "timestamp", "open", "high", "low", "close", "volume"}:
                raise ValueError("invalid_bitstamp_candle")
            raw_ts = row["timestamp"]
            if not isinstance(raw_ts, str) or not re.fullmatch(r"\d{1,12}", raw_ts):
                raise ValueError("invalid_bitstamp_candle_timestamp")
            epoch = int(raw_ts)
            if epoch in seen:
                raise ValueError("duplicate_bitstamp_candle")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, self.step, received.isoformat(),
                             received, first, last,
                             (row["open"], row["high"], row["low"],
                              row["close"], row["volume"]),
                             "invalid_bitstamp_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class GeminiPublicMarketDataAdapter:
    """Fetch public Gemini candles without API credentials.

    Gemini returns recent 1-minute candles newest-first with no range
    parameters; rows outside the requested window are dropped, never
    backfilled. Symbol is strict BASE-QUOTE (USD != USDT).
    """

    name = "Gemini public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(symbol, "gemini_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1440 * 60:
            raise ValueError("requested_range_exceeds_gemini_limit")
        payload = _json_get(
            f"https://api.gemini.com/v2/candles/{base.lower()}{quote.lower()}/1m",
            timeout=self.timeout_seconds, error="invalid_gemini_candles_response")
        if not isinstance(payload, list) or len(payload) > 2000:
            raise ValueError("invalid_gemini_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError("invalid_gemini_candle")
            ts_ms = row[0]
            if isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms % 60000:
                raise ValueError("invalid_gemini_candle_timestamp")
            epoch = ts_ms // 1000
            if epoch in seen:
                raise ValueError("duplicate_gemini_candle")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_gemini_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class BybitPublicMarketDataAdapter:
    """Fetch public Bybit spot klines; no API key is used.

    Symbol is the concatenated spot pair (BTCUSDT); the quote is part of
    the symbol, so a USDT pair is never presented as a USD pair. Bybit
    geo-blocks some regions (HTTP 403): that fails closed upstream.
    """

    name = "Bybit public spot market data"
    mode = "public"

    def __init__(self, *, interval: str = "1", timeout_seconds: float = 8.0) -> None:
        if interval not in {"1", "3", "5", "15", "30", "60", "120", "240",
                            "360", "720", "D"}:
            raise ValueError("unsupported_bybit_interval")
        _check_timeout(timeout_seconds)
        self.interval, self.timeout_seconds = interval, timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{5,20}", symbol):
            raise ValueError("invalid_bybit_symbol")
        first, last = _time_range(start, end)
        step = 86400 if self.interval == "D" else int(self.interval) * 60
        if (last - first).total_seconds() > step * 1000:
            raise ValueError("requested_range_exceeds_bybit_limit")
        query = urlencode({
            "category": "spot", "symbol": symbol, "interval": self.interval,
            "start": int(first.timestamp() * 1000),
            "end": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _json_get(
            f"https://api.bybit.com/v5/market/kline?{query}",
            timeout=self.timeout_seconds, error="invalid_bybit_kline_response")
        result = payload.get("result") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("retCode") != 0
                or not isinstance(result, dict)
                or result.get("category") != "spot"
                or result.get("symbol") != symbol
                or not isinstance(result.get("list"), list)
                or len(result["list"]) > 1000):
            raise ValueError("invalid_bybit_kline_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in result["list"]:
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError("invalid_bybit_kline")
            if not isinstance(row[0], str) or not re.fullmatch(r"\d{1,16}", row[0]):
                raise ValueError("invalid_bybit_kline_timestamp")
            ts_ms = int(row[0])
            if ts_ms % (step * 1000):
                raise ValueError("invalid_bybit_kline_timestamp")
            epoch = ts_ms // 1000
            if epoch in seen:
                raise ValueError("duplicate_bybit_kline")
            seen.add(epoch)
            bar = _epoch_bar(symbol, epoch, step, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_bybit_kline_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class OkxPublicMarketDataAdapter:
    """Fetch public OKX spot candles without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USDT is not BTC-USD). Only candles
    OKX marks confirmed (closed) are returned.
    """

    name = "OKX public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, _base, _quote = _pair_symbol(symbol, "okx_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 300 * 60:
            raise ValueError("requested_range_exceeds_okx_limit")
        query = urlencode({
            "instId": product, "bar": "1m", "limit": 300,
            "after": int(last.timestamp() * 1000),
            "before": int(first.timestamp() * 1000),
        })
        payload = _json_get(
            f"https://www.okx.com/api/v5/market/history-candles?{query}",
            timeout=self.timeout_seconds, error="invalid_okx_candles_response")
        if (not isinstance(payload, dict) or payload.get("code") != "0"
                or not isinstance(payload.get("data"), list)
                or len(payload["data"]) > 300):
            raise ValueError("invalid_okx_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload["data"]:
            if not isinstance(row, list) or len(row) != 9:
                raise ValueError("invalid_okx_candle")
            if not isinstance(row[0], str) or not re.fullmatch(r"\d{1,16}", row[0]):
                raise ValueError("invalid_okx_candle_timestamp")
            ts_ms = int(row[0])
            if ts_ms % 60000:
                raise ValueError("invalid_okx_candle_timestamp")
            if row[8] not in ("0", "1"):
                raise ValueError("invalid_okx_candle")
            epoch = ts_ms // 1000
            if epoch in seen:
                raise ValueError("duplicate_okx_candle")
            seen.add(epoch)
            if row[8] != "1":
                continue  # unconfirmed (still forming) candle
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_okx_candle_timestamp")
            if bar is not None:
                bar["is_closed"] = True
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class FrankfurterEcbDailyMarketDataAdapter:
    """Daily ECB reference FX rates via Frankfurter, without credentials.

    These are once-a-business-day reference rates, not tradable quotes:
    open/high/low/close all carry the published rate and volume is 0.
    Symbol is strict BASE-QUOTE ISO currencies (EUR-USD = USD per EUR).
    """

    name = "Frankfurter ECB daily reference rates"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 10.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        if not isinstance(symbol, str) or not re.fullmatch(
                r"[A-Z]{3}-[A-Z]{3}", symbol):
            raise ValueError("frankfurter_symbol_must_be_BASE-QUOTE")
        base, quote = symbol.split("-", 1)
        if base == quote:
            raise ValueError("frankfurter_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 366 * 86400:
            raise ValueError("requested_range_exceeds_frankfurter_limit")
        query = urlencode({"base": base, "symbols": quote})
        span = f"{first.date().isoformat()}..{last.date().isoformat()}"
        payload = _json_get(
            f"https://api.frankfurter.dev/v1/{span}?{query}",
            timeout=self.timeout_seconds, error="invalid_frankfurter_response")
        amount = payload.get("amount") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("base") != base
                or isinstance(amount, bool)
                or not isinstance(amount, (int, float)) or amount != 1.0
                or not isinstance(payload.get("rates"), dict)
                or len(payload["rates"]) > 400):
            raise ValueError("invalid_frankfurter_response")
        received = datetime.now(timezone.utc)
        available = received.isoformat()
        bars, seen = [], set()
        for day_text, rates in payload["rates"].items():
            if not isinstance(rates, dict) or set(rates) != {quote}:
                raise ValueError("invalid_frankfurter_response")
            try:
                day = datetime.strptime(day_text, "%Y-%m-%d").replace(
                    tzinfo=timezone.utc)
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid_frankfurter_response") from exc
            if day < first or day >= last:
                continue
            if day.date() > received.date():
                raise ValueError("invalid_frankfurter_response")
            if day in seen:
                raise ValueError("duplicate_frankfurter_rate")
            seen.add(day)
            rate = rates[quote]
            bars.append(_bar(symbol, day, available,
                             rate, rate, rate, rate, 0.0))
        return sorted(bars, key=lambda bar: bar["event_time"])


def _concat_symbol(symbol: Any, error: str) -> str:
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{5,20}", symbol):
        raise ValueError(error)
    return symbol


def _digit_epoch(value: Any, error: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,16}", value):
        raise ValueError(error)
    return int(value)


class KucoinPublicMarketDataAdapter:
    """Fetch public KuCoin spot candles without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USDT is not BTC-USD). KuCoin rows are
    [epoch_s, open, close, high, low, base_volume, turnover] as strings,
    newest first; code must be exactly "200000".
    """

    name = "KuCoin public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, _base, _quote = _pair_symbol(symbol, "kucoin_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1500 * 60:
            raise ValueError("requested_range_exceeds_kucoin_limit")
        query = urlencode({
            "type": "1min", "symbol": product,
            "startAt": int(first.timestamp()), "endAt": int(last.timestamp()),
        })
        payload = _json_get(
            f"https://api.kucoin.com/api/v1/market/candles?{query}",
            timeout=self.timeout_seconds, error="invalid_kucoin_candles_response")
        if (not isinstance(payload, dict) or payload.get("code") != "200000"
                or not isinstance(payload.get("data"), list)
                or len(payload["data"]) > 1500):
            raise ValueError("invalid_kucoin_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload["data"]:
            if not isinstance(row, list) or len(row) != 7:
                raise ValueError("invalid_kucoin_candle")
            epoch = _digit_epoch(row[0], "invalid_kucoin_candle_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_kucoin_candle")
            seen.add(epoch)
            # Row order is open, CLOSE, high, low -- not OHLC.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[3], row[4], row[2], row[5]),
                             "invalid_kucoin_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class GatePublicMarketDataAdapter:
    """Fetch public Gate.io spot candlesticks without API credentials.

    Provider symbol is strict BASE-QUOTE (BTC-USDT); upstream uses
    BTC_USDT. Rows are [epoch_s, quote_volume, close, high, low, open,
    base_volume, closed] as strings; only closed="true" candles return.
    """

    name = "Gate.io public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(symbol, "gate_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1000 * 60:
            raise ValueError("requested_range_exceeds_gate_limit")
        query = urlencode({
            "currency_pair": f"{base}_{quote}", "interval": "1m",
            "from": int(first.timestamp()), "to": int(last.timestamp()),
        })
        payload = _json_get(
            f"https://api.gateio.ws/api/v4/spot/candlesticks?{query}",
            timeout=self.timeout_seconds, error="invalid_gate_candles_response")
        if not isinstance(payload, list) or len(payload) > 1000:
            raise ValueError("invalid_gate_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 8:
                raise ValueError("invalid_gate_candle")
            epoch = _digit_epoch(row[0], "invalid_gate_candle_timestamp")
            if row[7] not in ("true", "false"):
                raise ValueError("invalid_gate_candle")
            if epoch in seen:
                raise ValueError("duplicate_gate_candle")
            seen.add(epoch)
            if row[7] != "true":
                continue  # still forming
            # Row order is quote_vol, CLOSE, high, low, OPEN, base_vol.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[5], row[3], row[4], row[2], row[6]),
                             "invalid_gate_candle_timestamp")
            if bar is not None:
                bar["is_closed"] = True
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class HtxPublicMarketDataAdapter:
    """Fetch public HTX (Huobi) spot klines without API credentials.

    Symbol is the concatenated pair (BTCUSDT; USDT stays USDT). Upstream
    takes only a size, so rows outside the window are dropped, never
    backfilled; the channel echo must match the requested pair.
    """

    name = "HTX public spot market data"
    mode = "public"
    _KEYS = frozenset({"id", "open", "close", "low", "high", "amount",
                       "vol", "count"})

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product = _concat_symbol(symbol, "invalid_htx_symbol")
        first, last = _time_range(start, end)
        span_minutes = int((last - first).total_seconds() // 60) + 2
        if span_minutes > 2000:
            raise ValueError("requested_range_exceeds_htx_limit")
        query = urlencode({"symbol": product.lower(), "period": "1min",
                           "size": span_minutes})
        payload = _json_get(
            f"https://api.huobi.pro/market/history/kline?{query}",
            timeout=self.timeout_seconds, error="invalid_htx_kline_response")
        if (not isinstance(payload, dict) or payload.get("status") != "ok"
                or payload.get("ch") != f"market.{product.lower()}.kline.1min"
                or not isinstance(payload.get("data"), list)
                or len(payload["data"]) > 2000):
            raise ValueError("invalid_htx_kline_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload["data"]:
            if not isinstance(row, dict) or set(row) != self._KEYS:
                raise ValueError("invalid_htx_kline")
            if type(row["count"]) is not int or row["count"] < 0:
                raise ValueError("invalid_htx_kline")
            epoch = row["id"]
            if isinstance(epoch, bool) or not isinstance(epoch, int):
                raise ValueError("invalid_htx_kline_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_htx_kline")
            seen.add(epoch)
            # amount is base volume; vol is quote turnover.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row["open"], row["high"], row["low"],
                              row["close"], row["amount"]),
                             "invalid_htx_kline_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class BitfinexPublicMarketDataAdapter:
    """Fetch public Bitfinex spot candles without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USD is a USD market, not USDT).
    Rows are [epoch_ms, open, close, high, low, volume], oldest first
    when sort=1. Upstream pair is tBASEQUOTE for 3+3 symbols, else
    tBASE:QUOTE.
    """

    name = "Bitfinex public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(symbol, "bitfinex_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 10000 * 60:
            raise ValueError("requested_range_exceeds_bitfinex_limit")
        pair = f"t{base}{quote}" if len(base) == 3 and len(quote) == 3 \
            else f"t{base}:{quote}"
        query = urlencode({
            "start": int(first.timestamp() * 1000),
            "end": int(last.timestamp() * 1000), "limit": 10000, "sort": 1,
        })
        payload = _json_get(
            f"https://api-pub.bitfinex.com/v2/candles/trade:1m:{pair}/hist?{query}",
            timeout=self.timeout_seconds, error="invalid_bitfinex_candles_response")
        if not isinstance(payload, list) or len(payload) > 10000:
            raise ValueError("invalid_bitfinex_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 6:
                raise ValueError("invalid_bitfinex_candle")
            ts_ms = row[0]
            if isinstance(ts_ms, bool) or not isinstance(ts_ms, int) or ts_ms % 60000:
                raise ValueError("invalid_bitfinex_candle_timestamp")
            epoch = ts_ms // 1000
            if epoch in seen:
                raise ValueError("duplicate_bitfinex_candle")
            seen.add(epoch)
            # Row order is open, CLOSE, high, low.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[3], row[4], row[2], row[5]),
                             "invalid_bitfinex_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class MexcPublicMarketDataAdapter:
    """Fetch public MEXC spot klines without API credentials.

    Symbol is the concatenated pair (BTCUSDT; USDT stays USDT). Rows
    are [open_ms, open, high, low, close, base_volume, close_ms,
    quote_volume]; close_ms must be the minute after open_ms.
    """

    name = "MEXC public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product = _concat_symbol(symbol, "invalid_mexc_symbol")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1000 * 60:
            raise ValueError("requested_range_exceeds_mexc_limit")
        query = urlencode({
            "symbol": product, "interval": "1m",
            "startTime": int(first.timestamp() * 1000),
            "endTime": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _json_get(
            f"https://api.mexc.com/api/v3/klines?{query}",
            timeout=self.timeout_seconds, error="invalid_mexc_klines_response")
        if not isinstance(payload, list) or len(payload) > 1000:
            raise ValueError("invalid_mexc_klines_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 8:
                raise ValueError("invalid_mexc_kline")
            ts_ms, close_ms = row[0], row[6]
            if (isinstance(ts_ms, bool) or not isinstance(ts_ms, int)
                    or ts_ms % 60000
                    or isinstance(close_ms, bool) or not isinstance(close_ms, int)
                    or close_ms != ts_ms + 60000):
                raise ValueError("invalid_mexc_kline_timestamp")
            epoch = ts_ms // 1000
            if epoch in seen:
                raise ValueError("duplicate_mexc_kline")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_mexc_kline_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


def _ms_epoch(value: Any, error: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value % 60000:
        raise ValueError(error)
    return value // 1000


class BitgetPublicMarketDataAdapter:
    """Fetch public Bitget spot candles without API credentials.

    Symbol is the concatenated pair (BTCUSDT; USDT stays USDT). Rows are
    [epoch_ms, open, high, low, close, base_volume, quote_volume,
    quote_volume] as strings, oldest first; code must be exactly
    "00000".
    """

    name = "Bitget public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product = _concat_symbol(symbol, "invalid_bitget_symbol")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1000 * 60:
            raise ValueError("requested_range_exceeds_bitget_limit")
        query = urlencode({
            "symbol": product, "granularity": "1min",
            "startTime": int(first.timestamp() * 1000),
            "endTime": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _json_get(
            f"https://api.bitget.com/api/v2/spot/market/candles?{query}",
            timeout=self.timeout_seconds, error="invalid_bitget_candles_response")
        if (not isinstance(payload, dict) or payload.get("code") != "00000"
                or not isinstance(payload.get("data"), list)
                or len(payload["data"]) > 1000):
            raise ValueError("invalid_bitget_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload["data"]:
            if not isinstance(row, list) or len(row) != 8:
                raise ValueError("invalid_bitget_candle")
            ts_ms = _digit_epoch(row[0], "invalid_bitget_candle_timestamp")
            epoch = _ms_epoch(ts_ms, "invalid_bitget_candle_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_bitget_candle")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_bitget_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class CryptoComPublicMarketDataAdapter:
    """Fetch public Crypto.com Exchange candlesticks, no credentials.

    Symbol is strict BASE-QUOTE (BTC-USDT is not BTC-USD); upstream
    instrument is BASE_QUOTE. The method and interval echoes must match
    the request; count is explicit because the upstream default is 25.
    """

    name = "Crypto.com public spot market data"
    mode = "public"
    _KEYS = frozenset({"o", "h", "l", "c", "v", "t"})

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(
            symbol, "cryptocom_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        span_minutes = int((last - first).total_seconds() // 60) + 2
        if span_minutes > 1000:
            raise ValueError("requested_range_exceeds_cryptocom_limit")
        query = urlencode({
            "instrument_name": f"{base}_{quote}", "timeframe": "1m",
            "start_ts": int(first.timestamp() * 1000),
            "end_ts": int(last.timestamp() * 1000), "count": span_minutes,
        })
        payload = _json_get(
            "https://api.crypto.com/exchange/v1/public/get-candlestick?"
            + query,
            timeout=self.timeout_seconds,
            error="invalid_cryptocom_candlestick_response")
        result = payload.get("result") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("code") != 0
                or type(payload.get("code")) is not int
                or payload.get("method") != "public/get-candlestick"
                or not isinstance(result, dict)
                or result.get("interval") != "1m"
                or not isinstance(result.get("data"), list)
                or len(result["data"]) > 1000):
            raise ValueError("invalid_cryptocom_candlestick_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in result["data"]:
            if not isinstance(row, dict) or set(row) != self._KEYS:
                raise ValueError("invalid_cryptocom_candlestick")
            epoch = _ms_epoch(row["t"], "invalid_cryptocom_candlestick_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_cryptocom_candlestick")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row["o"], row["h"], row["l"], row["c"], row["v"]),
                             "invalid_cryptocom_candlestick_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class PoloniexPublicMarketDataAdapter:
    """Fetch public Poloniex spot candles without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USDT is not BTC-USD); upstream
    market is BASE_QUOTE. Rows are [low, high, open, close, amount,
    quantity, buy_amount, buy_quantity, trade_count, epoch_ms,
    weighted_average, interval, start_ms, close_ms]; the interval echo
    and start/close bounds must agree with the candle timestamp.
    """

    name = "Poloniex public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(
            symbol, "poloniex_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1000 * 60:
            raise ValueError("requested_range_exceeds_poloniex_limit")
        query = urlencode({
            "interval": "MINUTE_1",
            "startTime": int(first.timestamp() * 1000),
            "endTime": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _json_get(
            f"https://api.poloniex.com/markets/{base}_{quote}/candles?{query}",
            timeout=self.timeout_seconds, error="invalid_poloniex_candles_response")
        if not isinstance(payload, list) or len(payload) > 1000:
            raise ValueError("invalid_poloniex_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if not isinstance(row, list) or len(row) != 14:
                raise ValueError("invalid_poloniex_candle")
            if (type(row[8]) is not int or row[8] < 0
                    or row[11] != "MINUTE_1" or row[12] != row[9]
                    or not isinstance(row[9], int)
                    or row[13] != row[9] + 59999):
                raise ValueError("invalid_poloniex_candle")
            epoch = _ms_epoch(row[9], "invalid_poloniex_candle_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_poloniex_candle")
            seen.add(epoch)
            # Row order is LOW, HIGH, open, close; quantity is base volume.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[2], row[1], row[0], row[3], row[5]),
                             "invalid_poloniex_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class BingxPublicMarketDataAdapter:
    """Fetch public BingX spot klines without API credentials.

    Symbol is strict BASE-QUOTE (BTC-USDT is not BTC-USD). Rows are
    [open_ms, open, high, low, close, base_volume, close_ms,
    quote_volume] newest first; close_ms is open_ms + 59999 and code
    must be exactly 0.
    """

    name = "BingX public spot market data"
    mode = "public"

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, _base, _quote = _pair_symbol(
            symbol, "bingx_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        if (last - first).total_seconds() > 1000 * 60:
            raise ValueError("requested_range_exceeds_bingx_limit")
        query = urlencode({
            "symbol": product, "interval": "1m",
            "startTime": int(first.timestamp() * 1000),
            "endTime": int(last.timestamp() * 1000), "limit": 1000,
        })
        payload = _json_get(
            "https://open-api.bingx.com/openApi/spot/v2/market/kline?"
            + query,
            timeout=self.timeout_seconds, error="invalid_bingx_klines_response")
        if (not isinstance(payload, dict) or payload.get("code") != 0
                or type(payload.get("code")) is not int
                or not isinstance(payload.get("data"), list)
                or len(payload["data"]) > 1000):
            raise ValueError("invalid_bingx_klines_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload["data"]:
            if not isinstance(row, list) or len(row) != 8:
                raise ValueError("invalid_bingx_kline")
            if row[6] != (row[0] + 59999 if isinstance(row[0], int) else None):
                raise ValueError("invalid_bingx_kline_timestamp")
            epoch = _ms_epoch(row[0], "invalid_bingx_kline_timestamp")
            if epoch in seen:
                raise ValueError("duplicate_bingx_kline")
            seen.add(epoch)
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row[1], row[2], row[3], row[4], row[5]),
                             "invalid_bingx_kline_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])


class UpbitPublicMarketDataAdapter:
    """Fetch public Upbit minute candles without API credentials.

    Symbol is strict BASE-QUOTE (BTC-KRW); upstream market is
    QUOTE-BASE (KRW-BTC) and prices stay in KRW, never relabelled USD.
    The market echo, unit=1 and UTC/KST (+09:00) candle times must all
    agree; upstream caps one request at 200 candles.
    """

    name = "Upbit public spot market data"
    mode = "public"
    _KEYS = frozenset({
        "market", "candle_date_time_utc", "candle_date_time_kst",
        "opening_price", "high_price", "low_price", "trade_price",
        "timestamp", "candle_acc_trade_price", "candle_acc_trade_volume",
        "unit",
    })

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        _check_timeout(timeout_seconds)
        self.timeout_seconds = timeout_seconds

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[dict[str, Any]]:
        product, base, quote = _pair_symbol(
            symbol, "upbit_symbol_must_be_BASE-QUOTE")
        first, last = _time_range(start, end)
        count = int((last - first).total_seconds() // 60) + 2
        if count > 200:
            raise ValueError("requested_range_exceeds_upbit_limit")
        query = urlencode({
            "market": f"{quote}-{base}", "count": count,
            "to": last.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        payload = _json_get(
            f"https://api.upbit.com/v1/candles/minutes/1?{query}",
            timeout=self.timeout_seconds, error="invalid_upbit_candles_response")
        if not isinstance(payload, list) or len(payload) > 200:
            raise ValueError("invalid_upbit_candles_response")
        received = datetime.now(timezone.utc)
        bars, seen = [], set()
        for row in payload:
            if (not isinstance(row, dict) or set(row) != self._KEYS
                    or row["market"] != f"{quote}-{base}"
                    or type(row["unit"]) is not int or row["unit"] != 1
                    or type(row["timestamp"]) is not int):
                raise ValueError("invalid_upbit_candle")
            try:
                opened = datetime.strptime(
                    row["candle_date_time_utc"], "%Y-%m-%dT%H:%M:%S")
                kst = datetime.strptime(
                    row["candle_date_time_kst"], "%Y-%m-%dT%H:%M:%S")
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid_upbit_candle_timestamp") from exc
            if opened.second or kst - opened != timedelta(hours=9):
                raise ValueError("invalid_upbit_candle_timestamp")
            epoch = int(opened.replace(tzinfo=timezone.utc).timestamp())
            if epoch in seen:
                raise ValueError("duplicate_upbit_candle")
            seen.add(epoch)
            # trade_price is the close; acc_trade_volume is base volume.
            bar = _epoch_bar(product, epoch, 60, received.isoformat(),
                             received, first, last,
                             (row["opening_price"], row["high_price"],
                              row["low_price"], row["trade_price"],
                              row["candle_acc_trade_volume"]),
                             "invalid_upbit_candle_timestamp")
            if bar is not None:
                bars.append(bar)
        return sorted(bars, key=lambda bar: bar["event_time"])
