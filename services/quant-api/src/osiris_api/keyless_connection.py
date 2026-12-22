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
    CoinbasePublicMarketDataAdapter,
    KrakenPublicMarketDataAdapter,
    StooqDailyMarketDataAdapter,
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
}


def provenance(provider: str) -> dict:
    """Honest labelling for keyless public data. Never claims a licence."""
    if provider not in KEYLESS_PROVIDERS:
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
    if provider not in KEYLESS_PROVIDERS:
        raise ValueError("unsupported_keyless_provider")
    factory, symbol, asset_class, reference = KEYLESS_PROVIDERS[provider]
    if gateway is None:
        gateway = MarketDataGateway()
        gateway.register_adapter(
            provider, factory(), supported_asset_classes=[asset_class],
            entitlement_reference=reference,
        )
    now = clock()
    # Bounded window: public candle endpoints cap rows per request
    # (Coinbase 300), so probe hours, not days, for intraday providers.
    start = now - timedelta(days=7) if provider == "stooq-daily" else now - timedelta(hours=3)
    try:
        result = gateway.fetch_bars(
            provider, symbol, start.isoformat(), now.isoformat(),
            asset_class=asset_class,
        )
    except (MarketDataUnavailable, ValueError, TypeError, OverflowError):
        raise ValueError("keyless_connection_unavailable") from None
    if not result["bars"]:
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
