"""Operator-safe provider onboarding catalog.

This module reports configuration readiness only. It never loads or returns secret
values, instantiates vendor SDKs, or claims that a provider is reachable.
"""
from __future__ import annotations

import os
from typing import Mapping

RESEARCH_VENDOR_ENABLE = "OSIRIS_VENDOR_ADAPTERS_ENABLED"

# The registrar and readiness endpoint must agree on what is implemented.
RESEARCH_VENDOR_PROFILES = {
    "alpaca": ("Alpaca", {"key": "OSIRIS_ALPACA_API_KEY", "secret": "OSIRIS_ALPACA_API_SECRET"},
               ("equity",), "read_only_equity_bars"),
    "oanda": ("OANDA", {"key": "OSIRIS_OANDA_API_TOKEN"}, ("fx",), "read_only_practice_bars"),
    "polygon": ("Polygon", {"key": "OSIRIS_POLYGON_API_KEY"}, ("equity",),
                "read_only_aggregate_bars"),
    "twelvedata": ("Twelve Data", {"key": "OSIRIS_TWELVEDATA_API_KEY"}, ("equity",),
                   "read_only_volume_bars"),
}


def research_vendor_entitlement_variable(provider: str) -> str:
    return f"OSIRIS_{provider.upper()}_ENTITLEMENT_REFERENCE"


def research_vendor_enabled(environ: Mapping[str, str]) -> bool:
    return environ.get(RESEARCH_VENDOR_ENABLE, "").lower() in {"1", "true"}


def _vendor_profile(provider: str) -> dict[str, object]:
    label, bindings, asset_classes, integration = RESEARCH_VENDOR_PROFILES[provider]
    return {
        "provider": provider, "label": label, "asset_classes": list(asset_classes),
        "required_env": [
            *bindings.values(), research_vendor_entitlement_variable(provider),
            RESEARCH_VENDOR_ENABLE,
        ],
        "integration_status": integration + "_adapter_implemented_configuration_required",
    }


# These are onboarding profiles, not claims of a working vendor adapter.
# Asset coverage must be checked against provider product and exchange entitlements.
PROVIDER_PROFILES: tuple[dict[str, object], ...] = (
    {"provider": "interactive_brokers", "label": "Interactive Brokers", "asset_classes": ["equity", "fx", "future", "option", "index"], "required_env": ["OSIRIS_IBKR_MODE", "OSIRIS_IBKR_HOST", "OSIRIS_IBKR_PORT", "OSIRIS_IBKR_CLIENT_ID", "OSIRIS_IBKR_ACCOUNT", "OSIRIS_IBKR_ENTITLEMENT_REFERENCE"], "integration_status": "read_only_paper_adapter_implemented"},
    {"provider": "stooq", "label": "Stooq", "asset_classes": ["equity"], "required_env": [], "integration_status": "public_daily_equity_adapter_implemented_no_key"},
    _vendor_profile("alpaca"),
    {"provider": "binance", "label": "Binance", "asset_classes": ["crypto"], "required_env": [], "integration_status": "public_spot_adapter_implemented_no_key"},
    {"provider": "coinbase", "label": "Coinbase", "asset_classes": ["crypto"], "required_env": [], "integration_status": "public_exchange_adapter_implemented_no_key"},
    _vendor_profile("oanda"),
    _vendor_profile("polygon"),
    _vendor_profile("twelvedata"),
)


def provider_readiness(environ: Mapping[str, str] | None = None) -> dict[str, object]:
    """Return provider onboarding status without exposing credential material."""
    env = os.environ if environ is None else environ
    providers = []
    for profile in PROVIDER_PROFILES:
        required = list(profile["required_env"])
        present = [name for name in required if bool(env.get(name, "").strip())]
        missing = [name for name in required if name not in present]
        disabled = (
            [RESEARCH_VENDOR_ENABLE]
            if RESEARCH_VENDOR_ENABLE in present and not research_vendor_enabled(env) else []
        )
        providers.append({
            "provider": profile["provider"],
            "label": profile["label"],
            "supported_asset_classes": list(profile["asset_classes"]),
            "required_environment_variables": required,
            "configured": not missing and not disabled,
            "configured_variable_count": len(present),
            "required_variable_count": len(required),
            "missing_environment_variables": missing,
            "disabled_environment_variables": disabled,
            "integration_status": profile["integration_status"],
            "connectivity_verified": False,
            "market_data_enabled": False,
        })
    return {
        "providers": providers,
        "provider_count": len(providers),
        "configured_provider_count": sum(bool(item["configured"]) for item in providers),
        "connectivity_verified": False,
        "live_market_data_enabled": False,
        "live_execution": False,
        "note": (
            "Configuration presence is not a connectivity, licensing, entitlement, "
            "or production-readiness check. No vendor adapter is activated by this catalog."
        ),
    }
