"""Ghost sniffer (spec path): keyless asyncio WebSocket feeder.

Thin wrapper over :mod:`osiris_api.stream_watch`, which already opens the
venues' public push feeds (Binance/OKX/Bybit/Coinbase, no key, no signup),
bounds every session, and routes each tick through the fail-closed
ingestion gates. This module adds only the spec-path surface plus an
explicit provenance check; it invents no quotes and cannot trade.

Provenance is fail-closed: an observation is accepted only if it carries
the ``osiris.observation.v1`` schema, an allowlisted keyless provider, and
a ``payload_sha256`` that actually matches its payload bytes. Anything
else raises :class:`GhostSnifferRefused` instead of being repaired or
guessed at. Paper-only: ``live_trading_authorized`` is always ``False``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from ..data_store import ResearchStore
from ..stream_watch import (
    DEFAULT_STREAM_WATCHLIST,
    STREAM_PROVIDERS,
    parse_stream_message,
    run_stream_watch,
)

OBSERVATION_SCHEMA = "osiris.observation.v1"


class GhostSnifferRefused(ValueError):
    """Raised when provenance or configuration fails closed."""


def verify_provenance(
    observation: object,
    *,
    allowed_providers: Iterable[str] = STREAM_PROVIDERS,
) -> dict[str, Any]:
    """Return ``observation`` only if its provenance checks out.

    Checks schema, provider allowlist, instrument/observed_at shape, and
    that ``payload_sha256`` is the real SHA-256 of the payload string.
    A hash match proves internal consistency only -- not source licence,
    host identity, or price truth -- and is never presented as more.
    """
    if not isinstance(observation, dict):
        raise GhostSnifferRefused("observation_not_a_mapping")
    if observation.get("schema") != OBSERVATION_SCHEMA:
        raise GhostSnifferRefused("unknown_observation_schema")
    provider = observation.get("provider")
    if provider not in set(allowed_providers):
        raise GhostSnifferRefused(f"provider_not_allowlisted:{provider}")
    instrument = observation.get("instrument")
    if not isinstance(instrument, str) or not instrument.strip():
        raise GhostSnifferRefused("missing_instrument")
    observed_at = observation.get("observed_at")
    if not isinstance(observed_at, str) or not observed_at.strip():
        raise GhostSnifferRefused("missing_observed_at")
    payload = observation.get("payload")
    if not isinstance(payload, str) or not payload:
        raise GhostSnifferRefused("missing_payload")
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise GhostSnifferRefused("payload_not_json") from exc
    if not isinstance(decoded, dict):
        raise GhostSnifferRefused("payload_not_an_object")
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if observation.get("payload_sha256") != digest:
        raise GhostSnifferRefused("payload_hash_mismatch")
    return observation


def parse_frame(provider: str, raw: bytes | str) -> list[dict[str, Any]]:
    """Parse one venue frame via ``stream_watch``; refuse bad providers.

    Control frames yield ``[]`` (handled upstream). Quotes with a
    non-finite or non-positive price are refused here rather than
    forwarded, so no caller can mistake them for usable market data.
    """
    if provider not in STREAM_PROVIDERS:
        raise GhostSnifferRefused(f"unknown_stream_source:{provider}")
    try:
        quotes = parse_stream_message(provider, raw)
    except ValueError as exc:
        raise GhostSnifferRefused(str(exc)) from exc
    for quote in quotes:
        price = quote.get("price")
        if (isinstance(price, bool) or not isinstance(price, (int, float))
                or not math.isfinite(price) or price <= 0):
            raise GhostSnifferRefused("non_positive_or_non_finite_price")
    return quotes


class GhostSniffer:
    """Bounded keyless push-feed session feeding the gated store.

    ``store`` is required: sniffed ticks only ever land through the same
    ingestion gates as polled quotes. There is deliberately no API-key,
    credential, or order parameter anywhere in this surface.
    """

    def __init__(
        self,
        store: ResearchStore,
        *,
        watchlist: dict[str, tuple[str, ...]] | None = None,
        allowed_providers: Iterable[str] | None = None,
    ) -> None:
        if store is None:
            raise GhostSnifferRefused("validated_store_required")
        self.store = store
        self.watchlist = DEFAULT_STREAM_WATCHLIST if watchlist is None else watchlist
        if not self.watchlist:
            raise GhostSnifferRefused("empty_stream_watchlist")
        unknown = set(self.watchlist) - STREAM_PROVIDERS
        if unknown:
            raise GhostSnifferRefused(
                "unknown_stream_source:" + ",".join(sorted(unknown)))
        self.allowed_providers = (
            set(self.watchlist) if allowed_providers is None
            else set(allowed_providers))
        if not self.allowed_providers or not self.allowed_providers <= STREAM_PROVIDERS:
            raise GhostSnifferRefused("providers_not_allowlisted")

    def run(
        self,
        *,
        stream_seconds: float,
        max_age_seconds: float = 300.0,
        connect: Callable[[str], Any] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Any] | None = None,
        max_messages: int | None = None,
    ) -> dict[str, Any]:
        """Run one bounded session (sync facade over ``run_stream_watch``).

        ``clock``/``sleep``/``max_messages`` pass through unchanged so
        tests can drive a session on a fake clock and frame budget.
        """
        kwargs: dict[str, Any] = {}
        if now_fn is not None:
            kwargs["now_fn"] = now_fn
        if clock is not None:
            kwargs["clock"] = clock
        if sleep is not None:
            kwargs["sleep"] = sleep
        if max_messages is not None:
            kwargs["max_messages"] = max_messages
        result = run_stream_watch(
            self.store,
            stream_seconds=stream_seconds,
            watchlist=self.watchlist,
            allowed_providers=self.allowed_providers,
            max_age_seconds=max_age_seconds,
            connect=connect,
            **kwargs,
        )
        return {
            **result,
            "spec_path": "osiris_api.data.ghost_sniffer",
            "keyless": True,
            "paper_only": True,
            "live_trading_authorized": False,
        }

    async def sniff(
        self,
        *,
        stream_seconds: float,
        max_age_seconds: float = 300.0,
        connect: Callable[[str], Any] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Any] | None = None,
        max_messages: int | None = None,
    ) -> dict[str, Any]:
        """Asyncio entry point.

        ``run_stream_watch`` owns its own event loop (``asyncio.run``), so
        it is executed in a worker thread; the venues' WebSocket sessions
        inside it remain asyncio tasks. No second loop is faked here.
        """
        return await asyncio.to_thread(
            self.run,
            stream_seconds=stream_seconds,
            max_age_seconds=max_age_seconds,
            connect=connect,
            now_fn=now_fn,
            clock=clock,
            sleep=sleep,
            max_messages=max_messages,
        )


__all__ = [
    "OBSERVATION_SCHEMA",
    "STREAM_PROVIDERS",
    "GhostSniffer",
    "GhostSnifferRefused",
    "parse_frame",
    "verify_provenance",
]
