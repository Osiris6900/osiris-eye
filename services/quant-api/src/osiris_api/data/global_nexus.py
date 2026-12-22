"""Global nexus (spec path): multi-source keyless market aggregator.

Thin wrapper over :mod:`osiris_api.global_market_watch`, which polls the
keyless public endpoints (Binance/OKX/Bybit/Coinbase/Kraken/Bitstamp,
Frankfurter/ECB, open-er-api, Stooq) and normalizes quotes into the
``osiris.observation.v1`` contract. This module aggregates one such
collection honestly:

- every observation must pass :func:`verify_provenance` against the
  keyless provider allowlist, or it is dropped and reported as an error
  (never repaired, averaged, or fabricated);
- prices are never blended across venues -- the summary reports counts
  per provider/instrument and passes the observations through as-is;
- source failures stay visible in ``errors``/``latencies``.

Paper-only: ``live_trading_authorized`` is always ``False``.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Callable

from ..data_store import ResearchStore
from ..global_market_watch import (
    DEFAULT_PROVIDERS,
    DEFAULT_WATCHLIST,
    Transport,
    collect_market_observations,
    watch_and_ingest,
)
from .ghost_sniffer import GhostSnifferRefused, verify_provenance


class GlobalNexusRefused(ValueError):
    """Raised when the aggregator is misconfigured (fail closed)."""


class GlobalNexus:
    """Aggregate one keyless collection cycle across all watch sources."""

    def __init__(
        self,
        *,
        watchlist: dict[str, tuple[str, ...]] | None = None,
        allowed_providers: Iterable[str] | None = None,
    ) -> None:
        self.watchlist = DEFAULT_WATCHLIST if watchlist is None else watchlist
        if not self.watchlist:
            raise GlobalNexusRefused("empty_watchlist")
        unknown = set(self.watchlist) - DEFAULT_PROVIDERS
        if unknown:
            raise GlobalNexusRefused(
                "unknown_watch_source:" + ",".join(sorted(unknown)))
        self.allowed_providers = (
            set(self.watchlist) if allowed_providers is None
            else set(allowed_providers))
        if not self.allowed_providers or not self.allowed_providers <= DEFAULT_PROVIDERS:
            raise GlobalNexusRefused("providers_not_allowlisted")

    def collect(
        self,
        *,
        transport: Transport | None = None,
        timeout_seconds: float = 8.0,
        now: datetime | None = None,
        clock: Callable[[], float] | None = None,
    ) -> dict[str, Any]:
        """Collect, provenance-check, and summarize one cycle.

        ``transport`` is injectable for tests; production uses the real
        keyless HTTP transport from ``global_market_watch``.
        """
        kwargs: dict[str, Any] = {
            "watchlist": self.watchlist,
            "timeout_seconds": timeout_seconds,
            "now": now,
        }
        if transport is not None:
            kwargs["transport"] = transport
        if clock is not None:
            kwargs["clock"] = clock
        batch = collect_market_observations(**kwargs)

        accepted: list[dict[str, Any]] = []
        errors = list(batch.get("errors", []))
        for observation in batch.get("observations", []):
            try:
                accepted.append(verify_provenance(
                    observation, allowed_providers=self.allowed_providers))
            except GhostSnifferRefused as exc:
                errors.append({
                    "source": str(
                        observation.get("provider", "unknown")
                        if isinstance(observation, dict) else "unknown"),
                    "error": f"provenance_refused:{exc}",
                })

        return {
            "spec_path": "osiris_api.data.global_nexus",
            "observations": accepted,
            "errors": errors,
            "latencies": batch.get("latencies", []),
            "coverage": batch.get("coverage"),
            "collected_at": batch.get("collected_at"),
            "by_provider": dict(sorted(Counter(
                obs["provider"] for obs in accepted).items())),
            "by_instrument": dict(sorted(Counter(
                obs["instrument"] for obs in accepted).items())),
            "keyless": True,
            "paper_only": True,
            "live_execution": False,
            "live_trading_authorized": False,
        }

    def collect_and_ingest(
        self,
        store: ResearchStore,
        *,
        transport: Transport | None = None,
        timeout_seconds: float = 8.0,
        max_age_seconds: float = 300.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Collect and ingest through the existing fail-closed gates."""
        if store is None:
            raise GlobalNexusRefused("validated_store_required")
        kwargs: dict[str, Any] = {
            "allowed_providers": self.allowed_providers,
            "watchlist": self.watchlist,
            "timeout_seconds": timeout_seconds,
            "max_age_seconds": max_age_seconds,
            "now": now,
        }
        if transport is not None:
            kwargs["transport"] = transport
        result = watch_and_ingest(store, **kwargs)
        return {
            **result,
            "spec_path": "osiris_api.data.global_nexus",
            "paper_only": True,
            "live_trading_authorized": False,
        }


__all__ = ["DEFAULT_PROVIDERS", "GlobalNexus", "GlobalNexusRefused"]
