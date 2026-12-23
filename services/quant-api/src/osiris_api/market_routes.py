"""Authenticated HTTP routes for the provider-neutral market-data gateway."""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .ibkr_adapter import IBKRPaperMarketDataAdapter, IBKRConfigurationError
from .market_gateway import MarketDataGateway, MarketDataUnavailable
from .market_universe import ASSET_CLASSES, audit_instruments
from .provider_bootstrap import provider_readiness
from .provider_router import MultiProviderMarketDataRouter
from .universal_aggregator import UniversalMarketDataAggregator
from .public_market_data import (
    BinancePublicMarketDataAdapter, BingxPublicMarketDataAdapter,
    BitfinexPublicMarketDataAdapter, BitgetPublicMarketDataAdapter,
    CryptoComPublicMarketDataAdapter,
    BitstampPublicMarketDataAdapter,
    BybitPublicMarketDataAdapter, CoinbasePublicMarketDataAdapter,
    FrankfurterEcbDailyMarketDataAdapter, GatePublicMarketDataAdapter,
    GeminiPublicMarketDataAdapter, HtxPublicMarketDataAdapter,
    KrakenPublicMarketDataAdapter, KucoinPublicMarketDataAdapter,
    MexcPublicMarketDataAdapter, OkxPublicMarketDataAdapter,
    PoloniexPublicMarketDataAdapter, StooqDailyMarketDataAdapter,
    UpbitPublicMarketDataAdapter,
)

router = APIRouter(tags=["market-data"])

def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status._require_research_read``: imported
    lazily so this router does not couple to the control plane at
    import time. ``principal`` raises 503 when the control plane /
    admin identity is not configured, 401 for a missing or invalid
    credential (including the shared API token, which is not a role),
    and 403 for a role without the scope (a viewer has only ``read``,
    never ``research-read``). Rejections carry ``Cache-Control:
    no-store`` so a denial is never cached by an intermediary.
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this per-role check is the single gate; POST routes
    under the same prefixes keep the shared-token contract.
    Paper-only: no route here submits orders or enables live trading.
    """
    from .control_plane.api import database, principal

    try:
        return principal(request, database(), "research-read")
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail,
                            headers=headers) from None

market_data_gateway = MarketDataGateway()

# Public feeds are read-only, require no trading credentials, and can be disabled.
if os.getenv("OSIRIS_PUBLIC_COINBASE_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
    granularity = int(os.getenv("OSIRIS_PUBLIC_COINBASE_GRANULARITY", "60"))
    market_data_gateway.register_adapter(
        "coinbase-public", CoinbasePublicMarketDataAdapter(granularity=granularity),
        supported_asset_classes=["crypto"],
        entitlement_reference="public-data:coinbase-exchange",
    )

if os.getenv("OSIRIS_PUBLIC_BINANCE_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
    market_data_gateway.register_adapter(
        "binance-public",
        BinancePublicMarketDataAdapter(
            interval=os.getenv("OSIRIS_PUBLIC_BINANCE_INTERVAL", "1m")
        ),
        supported_asset_classes=["crypto"],
        entitlement_reference="public-data:binance-spot",
    )

if os.getenv("OSIRIS_PUBLIC_STOOQ_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
    market_data_gateway.register_adapter(
        "stooq-daily", StooqDailyMarketDataAdapter(),
        supported_asset_classes=["equity"],
        entitlement_reference="public-data:stooq-daily",
    )

if os.getenv("OSIRIS_PUBLIC_KRAKEN_ENABLED", "true").strip().lower() in {"1", "true", "yes"}:
    market_data_gateway.register_adapter(
        "kraken-public", KrakenPublicMarketDataAdapter(),
        supported_asset_classes=["crypto"],
        entitlement_reference="public-data:kraken-usd-spot",
    )


# Additional keyless ghost sources: explicit provider selection only.
# Default symbol routing below is unchanged; USDT pairs are never
# substituted for USD pairs, and ECB reference rates are not tradable.
for _provider, _adapter, _assets, _reference, _env in (
    ("bitstamp-public", BitstampPublicMarketDataAdapter, ["crypto"],
     "public-data:bitstamp-spot", "OSIRIS_PUBLIC_BITSTAMP_ENABLED"),
    ("gemini-public", GeminiPublicMarketDataAdapter, ["crypto"],
     "public-data:gemini-spot", "OSIRIS_PUBLIC_GEMINI_ENABLED"),
    ("bybit-public", BybitPublicMarketDataAdapter, ["crypto"],
     "public-data:bybit-spot", "OSIRIS_PUBLIC_BYBIT_ENABLED"),
    ("okx-public", OkxPublicMarketDataAdapter, ["crypto"],
     "public-data:okx-spot", "OSIRIS_PUBLIC_OKX_ENABLED"),
    ("frankfurter-ecb", FrankfurterEcbDailyMarketDataAdapter, ["fx"],
     "public-data:frankfurter-ecb-daily", "OSIRIS_PUBLIC_FRANKFURTER_ENABLED"),
    ("kucoin-public", KucoinPublicMarketDataAdapter, ["crypto"],
     "public-data:kucoin-spot", "OSIRIS_PUBLIC_KUCOIN_ENABLED"),
    ("gate-public", GatePublicMarketDataAdapter, ["crypto"],
     "public-data:gate-spot", "OSIRIS_PUBLIC_GATE_ENABLED"),
    ("htx-public", HtxPublicMarketDataAdapter, ["crypto"],
     "public-data:htx-spot", "OSIRIS_PUBLIC_HTX_ENABLED"),
    ("bitfinex-public", BitfinexPublicMarketDataAdapter, ["crypto"],
     "public-data:bitfinex-spot", "OSIRIS_PUBLIC_BITFINEX_ENABLED"),
    ("mexc-public", MexcPublicMarketDataAdapter, ["crypto"],
     "public-data:mexc-spot", "OSIRIS_PUBLIC_MEXC_ENABLED"),
    ("bitget-public", BitgetPublicMarketDataAdapter, ["crypto"],
     "public-data:bitget-spot", "OSIRIS_PUBLIC_BITGET_ENABLED"),
    ("cryptocom-public", CryptoComPublicMarketDataAdapter, ["crypto"],
     "public-data:cryptocom-spot", "OSIRIS_PUBLIC_CRYPTOCOM_ENABLED"),
    ("poloniex-public", PoloniexPublicMarketDataAdapter, ["crypto"],
     "public-data:poloniex-spot", "OSIRIS_PUBLIC_POLONIEX_ENABLED"),
    ("bingx-public", BingxPublicMarketDataAdapter, ["crypto"],
     "public-data:bingx-spot", "OSIRIS_PUBLIC_BINGX_ENABLED"),
    ("upbit-public", UpbitPublicMarketDataAdapter, ["crypto"],
     "public-data:upbit-spot", "OSIRIS_PUBLIC_UPBIT_ENABLED"),
):
    if os.getenv(_env, "true").strip().lower() in {"1", "true", "yes"}:
        market_data_gateway.register_adapter(
            _provider, _adapter(), supported_asset_classes=_assets,
            entitlement_reference=_reference,
        )
del _provider, _adapter, _assets, _reference, _env


def _register_ibkr_paper_adapter() -> None:
    """Register only explicitly configured IBKR paper access; never live accounts."""
    env = os.environ
    required = (
        "OSIRIS_IBKR_MODE", "OSIRIS_IBKR_PORT", "OSIRIS_IBKR_CLIENT_ID",
        "OSIRIS_IBKR_ACCOUNT", "OSIRIS_IBKR_ENTITLEMENT_REFERENCE",
    )
    if env.get("OSIRIS_IBKR_MODE", "").lower() != "paper" or any(not env.get(k, "").strip() for k in required):
        return
    try:
        adapter = IBKRPaperMarketDataAdapter.from_environment()
        market_data_gateway.register_adapter(
            "interactive_brokers", adapter,
            supported_asset_classes=["equity", "fx", "future", "option", "index"],
            entitlement_reference=env["OSIRIS_IBKR_ENTITLEMENT_REFERENCE"],
            credential_reference="env:OSIRIS_IBKR_ACCOUNT",
        )
    except (IBKRConfigurationError, ValueError):
        return


_register_ibkr_paper_adapter()


def _register_research_vendor_adapters() -> None:
    from .control_plane.vendors import VendorBarAdapter
    if os.getenv("OSIRIS_VENDOR_ADAPTERS_ENABLED", "").lower() not in {"1", "true"}:
        return
    profiles = {
        "alpaca": ({"key": "OSIRIS_ALPACA_API_KEY", "secret": "OSIRIS_ALPACA_API_SECRET"}, ["equity"]),
        "oanda": ({"key": "OSIRIS_OANDA_API_TOKEN"}, ["fx"]),
        "polygon": ({"key": "OSIRIS_POLYGON_API_KEY"}, ["equity"]),
        "twelvedata": ({"key": "OSIRIS_TWELVEDATA_API_KEY"}, ["equity"]),
    }
    for name, (bindings, assets) in profiles.items():
        reference = os.getenv(f"OSIRIS_{name.upper()}_ENTITLEMENT_REFERENCE", "")
        credentials = {field: os.getenv(variable, "") for field, variable in bindings.items()}
        if not reference or not all(credentials.values()):
            continue
        adapter = VendorBarAdapter(name, credentials, entitlement_reference=reference)
        market_data_gateway.register_adapter(name, adapter, supported_asset_classes=assets,
            entitlement_reference=reference, credential_reference="env:" + bindings["key"])


_register_research_vendor_adapters()


def _configured_provider_order() -> list[str]:
    return [item.strip() for item in os.getenv("OSIRIS_MARKET_PROVIDER_ORDER", "").split(",") if item.strip()]


def _default_provider_order(symbol: str) -> list[str]:
    """Choose only a feed whose native symbol convention matches the request."""
    normalized = symbol.strip().upper()
    if normalized.endswith(".US") or normalized.endswith(".UK"):
        return ["stooq-daily"]
    if "-" in normalized:
        return ["coinbase-public"]
    return ["binance-public"]


def _router_for_symbol(symbol: str) -> MultiProviderMarketDataRouter:
    order = _configured_provider_order() or _default_provider_order(symbol)
    return MultiProviderMarketDataRouter(market_data_gateway, order)


@router.get("/market-data/asset-classes")
def market_data_asset_classes(actor=Depends(_require_research_read)):
    return {
        "asset_classes": list(ASSET_CLASSES), "catalog_persisted": False,
        "exchange_connectivity_verified": False, "live_execution": False,
    }


@router.post("/market-data/instruments/audit")
def market_data_instruments_audit(payload: dict[str, Any]):
    instruments = payload.get("instruments")
    if not isinstance(instruments, list):
        raise HTTPException(status_code=422, detail="instruments_must_be_list")
    try:
        return audit_instruments(instruments)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/market-data/global-coverage")
def market_data_global_coverage(actor=Depends(_require_research_read)):
    providers = market_data_gateway.providers()["providers"]
    return {
        "asset_classes": list(ASSET_CLASSES),
        "implemented_public_connectors": [
            {"provider": "coinbase-public", "asset_classes": ["crypto"], "granularity": "configurable candles", "coverage": "Coinbase Exchange listed products"},
            {"provider": "binance-public", "asset_classes": ["crypto"], "granularity": os.getenv("OSIRIS_PUBLIC_BINANCE_INTERVAL", "1m"), "coverage": "Binance Spot listed pairs"},
            {"provider": "kraken-public", "asset_classes": ["crypto"], "granularity": "1m closed candles", "coverage": "BTC-USD and ETH-USD only; explicit provider selection"},
            {"provider": "stooq-daily", "asset_classes": ["equity"], "granularity": "daily", "coverage": "Stooq-supported symbols with market suffix; verify symbol coverage per listing"},
            {"provider": "bitstamp-public", "asset_classes": ["crypto"], "granularity": "1m candles", "coverage": "Bitstamp spot pairs as BASE-QUOTE; explicit provider selection"},
            {"provider": "gemini-public", "asset_classes": ["crypto"], "granularity": "1m candles, recent window only", "coverage": "Gemini spot pairs as BASE-QUOTE; explicit provider selection"},
            {"provider": "bybit-public", "asset_classes": ["crypto"], "granularity": "1m klines", "coverage": "Bybit spot pairs as BASEQUOTE (USDT stays USDT); geo-blocked regions fail closed; explicit provider selection"},
            {"provider": "okx-public", "asset_classes": ["crypto"], "granularity": "1m confirmed candles", "coverage": "OKX spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "frankfurter-ecb", "asset_classes": ["fx"], "granularity": "daily reference rate", "coverage": "ECB daily reference rates via Frankfurter as BASE-QUOTE; not tradable quotes; explicit provider selection"},
            {"provider": "kucoin-public", "asset_classes": ["crypto"], "granularity": "1m candles", "coverage": "KuCoin spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "gate-public", "asset_classes": ["crypto"], "granularity": "1m closed candles", "coverage": "Gate.io spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "htx-public", "asset_classes": ["crypto"], "granularity": "1m klines, recent window only", "coverage": "HTX spot pairs as BASEQUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "bitfinex-public", "asset_classes": ["crypto"], "granularity": "1m candles", "coverage": "Bitfinex spot pairs as BASE-QUOTE; explicit provider selection"},
            {"provider": "mexc-public", "asset_classes": ["crypto"], "granularity": "1m klines", "coverage": "MEXC spot pairs as BASEQUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "bitget-public", "asset_classes": ["crypto"], "granularity": "1m candles", "coverage": "Bitget spot pairs as BASEQUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "cryptocom-public", "asset_classes": ["crypto"], "granularity": "1m candlesticks", "coverage": "Crypto.com spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "poloniex-public", "asset_classes": ["crypto"], "granularity": "1m candles", "coverage": "Poloniex spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "bingx-public", "asset_classes": ["crypto"], "granularity": "1m klines", "coverage": "BingX spot pairs as BASE-QUOTE (USDT stays USDT); explicit provider selection"},
            {"provider": "upbit-public", "asset_classes": ["crypto"], "granularity": "1m candles, 200-candle window", "coverage": "Upbit spot pairs as BASE-QUOTE (KRW stays KRW, never USD); explicit provider selection"},
            {"provider": "interactive_brokers", "asset_classes": ["equity", "fx", "future", "option", "index"], "granularity": "broker entitlement dependent", "coverage": "only when paper adapter is explicitly configured"},
        ],
        "registered_provider_status": providers,
        "global_coverage_complete": False,
        "real_time_all_markets_verified": False,
        "live_execution": False,
        "note": "Connector support is not equivalent to full exchange coverage. Verify symbol mapping, data delay, exchange entitlements, rate limits and redistribution rights before production use.",
    }


@router.get("/market-data/providers")
def market_data_providers(actor=Depends(_require_research_read)):
    return market_data_gateway.providers()


@router.get("/market-data/bars")
def market_data_bars(
    provider: str = Query(..., min_length=1, max_length=100),
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    asset_class: str | None = Query(default=None, min_length=1, max_length=32),
    actor=Depends(_require_research_read),
):
    try:
        return market_data_gateway.fetch_bars(provider, symbol, start, end, asset_class=asset_class)
    except MarketDataUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/market-data/aggregate/bars")
def market_data_aggregate_bars(
    providers: str = Query(..., min_length=1, max_length=500),
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    asset_class: str | None = Query(default=None, min_length=1, max_length=32),
    divergence_threshold_bps: float = Query(default=50.0, ge=0, le=10000),
    actor=Depends(_require_research_read),
):
    try:
        aggregator = UniversalMarketDataAggregator(
            market_data_gateway, divergence_threshold_bps=divergence_threshold_bps
        )
        return aggregator.aggregate_bars(
            providers=[item.strip() for item in providers.split(",")],
            symbol=symbol, start=start, end=end, asset_class=asset_class,
        )
    except MarketDataUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/market-data/routing/providers")
def market_data_routing_providers(actor=Depends(_require_research_read)):
    configured = _configured_provider_order()
    providers = market_data_gateway.providers()["providers"]
    return {
        "providers": providers,
        "routing_policy": "operator_priority_order" if configured else "symbol_convention_default",
        "default_symbol_routes": {
            "BASE-QUOTE": ["coinbase-public"],
            "BASEQUOTE": ["binance-public"],
            "TICKER.US_or_TICKER.UK": ["stooq-daily"],
        },
        "live_market_data_enabled": False,
        "connectivity_verified": False,
        "note": "Symbol routing selects an adapter only; it does not prove upstream connectivity, exchange coverage, data licensing, or real-time entitlement.",
    }


@router.get("/market-data/routing/bars")
def market_data_routed_bars(
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    actor=Depends(_require_research_read),
):
    try:
        return _router_for_symbol(symbol).fetch_bars(symbol, start, end)
    except MarketDataUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/market-data/provider-readiness")
def market_data_provider_readiness(actor=Depends(_require_research_read)):
    return provider_readiness()
