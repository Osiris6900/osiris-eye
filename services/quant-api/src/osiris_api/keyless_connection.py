"""End-to-end keyless (ghost) connection: probe + honest provenance.

Keyless means no API key is needed to read a public endpoint. It does NOT
mean licensed, entitled, or redistributable: public terms still govern use,
data must not be relayed to P2P peers as licensed data, and nothing here
authorizes live trading. The probe performs one bounded read-only fetch of
recent bars through the same public adapters the market gateway registers;
``connected`` is reported only when real bars come back and normalize.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .market_gateway import MarketDataGateway, MarketDataUnavailable
from .public_market_data import (
    BinancePublicMarketDataAdapter,
    BingxPublicMarketDataAdapter,
    BitgetPublicMarketDataAdapter,
    CryptoComPublicMarketDataAdapter,
    BitstampPublicMarketDataAdapter,
    BybitPublicMarketDataAdapter,
    CoinbasePublicMarketDataAdapter,
    BitfinexPublicMarketDataAdapter,
    FrankfurterEcbDailyMarketDataAdapter,
    GatePublicMarketDataAdapter,
    GeminiPublicMarketDataAdapter,
    HtxPublicMarketDataAdapter,
    KrakenPublicMarketDataAdapter,
    KucoinPublicMarketDataAdapter,
    MexcPublicMarketDataAdapter,
    OkxPublicMarketDataAdapter,
    PoloniexPublicMarketDataAdapter,
    StooqDailyMarketDataAdapter,
    UpbitPublicMarketDataAdapter,
)

# provider id -> (adapter factory, probe symbol, asset class, entitlement ref)
KEYLESS_PROVIDERS = {
    "coinbase-public": (CoinbasePublicMarketDataAdapter, "BTC-USD", "crypto",
                        "public-data:coinbase-exchange"),
    "binance-public": (BinancePublicMarketDataAdapter, "BTCUSDT", "crypto",
                       "public-data:binance-spot"),
    "kraken-public": (KrakenPublicMarketDataAdapter, "BTC-USD", "crypto",
                      "public-data:kraken-usd-spot"),
    "stooq-daily": (StooqDailyMarketDataAdapter, "SPY.US", "equity",
                    "public-data:stooq-daily"),
    "bitstamp-public": (BitstampPublicMarketDataAdapter, "BTC-USD", "crypto",
                        "public-data:bitstamp-spot"),
    "gemini-public": (GeminiPublicMarketDataAdapter, "BTC-USD", "crypto",
                      "public-data:gemini-spot"),
    # USDT pairs stay USDT: never conflated with a USD market.
    "bybit-public": (BybitPublicMarketDataAdapter, "BTCUSDT", "crypto",
                     "public-data:bybit-spot"),
    "okx-public": (OkxPublicMarketDataAdapter, "BTC-USDT", "crypto",
                   "public-data:okx-spot"),
    # ECB daily reference rate (USD per EUR), not a tradable quote.
    "frankfurter-ecb": (FrankfurterEcbDailyMarketDataAdapter, "EUR-USD", "fx",
                        "public-data:frankfurter-ecb-daily"),
    # USDT pairs stay USDT; Bitfinex probe is a genuine USD pair.
    "kucoin-public": (KucoinPublicMarketDataAdapter, "BTC-USDT", "crypto",
                      "public-data:kucoin-spot"),
    "gate-public": (GatePublicMarketDataAdapter, "BTC-USDT", "crypto",
                    "public-data:gate-spot"),
    "htx-public": (HtxPublicMarketDataAdapter, "BTCUSDT", "crypto",
                   "public-data:htx-spot"),
    "bitfinex-public": (BitfinexPublicMarketDataAdapter, "BTC-USD", "crypto",
                        "public-data:bitfinex-spot"),
    "mexc-public": (MexcPublicMarketDataAdapter, "BTCUSDT", "crypto",
                    "public-data:mexc-spot"),
    # USDT pairs stay USDT; Upbit probe is a genuine KRW pair (BTC-KRW),
    # never relabelled as a USD market.
    "bitget-public": (BitgetPublicMarketDataAdapter, "BTCUSDT", "crypto",
                      "public-data:bitget-spot"),
    "cryptocom-public": (CryptoComPublicMarketDataAdapter, "BTC-USDT",
                         "crypto", "public-data:cryptocom-spot"),
    "poloniex-public": (PoloniexPublicMarketDataAdapter, "BTC-USDT",
                        "crypto", "public-data:poloniex-spot"),
    "bingx-public": (BingxPublicMarketDataAdapter, "BTC-USDT", "crypto",
                     "public-data:bingx-spot"),
    "upbit-public": (UpbitPublicMarketDataAdapter, "BTC-KRW", "crypto",
                     "public-data:upbit-spot"),
}

# Daily providers publish on business days only; probe wide enough to
# span weekends/holidays. Intraday providers are row-capped per request.
_PROBE_WINDOWS = {
    "stooq-daily": timedelta(days=7),
    "frankfurter-ecb": timedelta(days=14),
}


def provenance(provider: str) -> dict:
    """Honest labelling for keyless public data. Never claims a licence."""
    if not isinstance(provider, str) or provider not in KEYLESS_PROVIDERS:
        raise ValueError("unsupported_keyless_provider")
    return {
        "provider": provider,
        "access": "keyless",
        "mode": "public",
        "entitlement": "public_data_no_broker_entitlement",
        "entitlement_reference": KEYLESS_PROVIDERS[provider][3],
        "licensed": False,
        "vendor_rights_verified": False,
        "redistribution_authorized": False,
        "relay_to_peers_authorized": False,
        "live_trading_authorized": False,
    }


def probe_keyless(provider: str, *, gateway: MarketDataGateway | None = None,
                  clock=lambda: datetime.now(UTC)) -> dict:
    """One bounded read-only fetch; fail-closed on any upstream problem."""
    if not isinstance(provider, str) or provider not in KEYLESS_PROVIDERS:
        raise ValueError("unsupported_keyless_provider")
    factory, symbol, asset_class, reference = KEYLESS_PROVIDERS[provider]
    if gateway is None:
        gateway = MarketDataGateway()
        gateway.register_adapter(
            provider, factory(), supported_asset_classes=[asset_class],
            entitlement_reference=reference,
        )
    now = clock()
    if not isinstance(now, datetime) or now.tzinfo is None \
            or now.utcoffset() is None:
        raise ValueError("keyless_connection_unavailable")
    now = now.astimezone(UTC)
    # Bounded window: public candle endpoints cap rows per request
    # (Coinbase 300), so probe hours, not days, for intraday providers.
    start = now - _PROBE_WINDOWS.get(provider, timedelta(hours=3))
    try:
        result = gateway.fetch_bars(
            provider, symbol, start.isoformat(), now.isoformat(),
            asset_class=asset_class,
        )
    except (MarketDataUnavailable, ValueError, TypeError, OverflowError):
        raise ValueError("keyless_connection_unavailable") from None
    # The gateway result is not trusted blindly: a mismatched count, a
    # wrong-symbol bar, or a future-dated latest bar must not be
    # reported as a healthy keyless connection.
    bars = result.get("bars") if isinstance(result, dict) else None
    if (not isinstance(bars, list) or not bars or len(bars) > 10000
            or type(result.get("bars_returned")) is not int
            or result["bars_returned"] != len(bars)):
        raise ValueError("keyless_connection_unavailable")
    latest = bars[-1]
    if not isinstance(latest, dict) or latest.get("symbol") != symbol:
        raise ValueError("keyless_connection_unavailable")
    event_time = latest.get("event_time")
    if not isinstance(event_time, str) or len(event_time) > 64:
        raise ValueError("keyless_connection_unavailable")
    try:
        stamp = datetime.fromisoformat(event_time.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("keyless_connection_unavailable") from None
    if stamp.tzinfo is None or stamp.utcoffset() is None \
            or stamp.astimezone(UTC) > now + timedelta(seconds=60) \
            or stamp.astimezone(UTC) < start - timedelta(days=1):
        raise ValueError("keyless_connection_unavailable")
    return {
        "schema": "osiris.keyless-connection-probe.v1",
        "connected": True,
        "read_only": True,
        "checked_at": now.isoformat(),
        "probe_symbol": symbol,
        "bars_returned": result["bars_returned"],
        "latest_bar_event_time": result["bars"][-1]["event_time"],
        **provenance(provider),
        "live_execution": False,
        "broker_order_submitted": False,
    }
