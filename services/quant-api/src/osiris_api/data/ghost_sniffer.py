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
import hmac
import json
import math
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any

from ..data_store import ResearchStore
from ..stream_watch import (
    DEFAULT_STREAM_WATCHLIST,
    STREAM_PROVIDERS,
    parse_stream_message,
    run_stream_watch,
)

OBSERVATION_SCHEMA = "osiris.observation.v1"

#: The exact observation shape. Extra fields -- above all claim fields
#: such as ``licensed``, ``relay_to_peers_authorized``,
#: ``redistribution_authorized`` or ``live_trading_authorized`` -- are
#: refused, never passed through a "verified" provenance check: keyless
#: ghost data is own-node only and carries none of those rights.
OBSERVATION_KEYS = frozenset({
    "schema", "instrument", "observed_at", "provider",
    "payload", "payload_sha256",
})
MAX_PAYLOAD_BYTES = 262_144
MAX_QUOTE_PRICE = 1e12
_INSTRUMENT_TEXT = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,31}")


def _reject_duplicate_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise GhostSnifferRefused("payload_duplicate_keys")
        result[key] = value
    return result


class GhostSnifferRefused(ValueError):
    """Raised when provenance or configuration fails closed."""


def verify_provenance(
    observation: object,
    *,
    allowed_providers: Iterable[str] = STREAM_PROVIDERS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return ``observation`` only if its provenance checks out.

    Checks the exact observation shape (no extra claim fields), schema,
    provider allowlist, bounded instrument, a real timezone-aware
    ``observed_at`` (not future-dated beyond clock skew when ``now`` is
    given), a bounded duplicate-key-free JSON payload, and that
    ``payload_sha256`` is the real SHA-256 of the payload string.
    A hash match proves internal consistency only -- not source licence,
    host identity, or price truth -- and is never presented as more.
    """
    if not isinstance(observation, dict):
        raise GhostSnifferRefused("observation_not_a_mapping")
    if set(observation) != OBSERVATION_KEYS:
        raise GhostSnifferRefused("observation_shape_not_exact")
    if observation.get("schema") != OBSERVATION_SCHEMA:
        raise GhostSnifferRefused("unknown_observation_schema")
    if isinstance(allowed_providers, str):
        raise GhostSnifferRefused("providers_not_allowlisted")
    try:
        allowed = set(allowed_providers)
    except TypeError:
        raise GhostSnifferRefused("providers_not_allowlisted") from None
    provider = observation.get("provider")
    if not isinstance(provider, str) or provider not in allowed:
        raise GhostSnifferRefused(
            f"provider_not_allowlisted:{str(provider)[:64]}")
    instrument = observation.get("instrument")
    if (not isinstance(instrument, str)
            or not _INSTRUMENT_TEXT.fullmatch(instrument.strip().upper())
            or instrument != instrument.strip()):
        raise GhostSnifferRefused("missing_instrument")
    observed_at = observation.get("observed_at")
    if not isinstance(observed_at, str) or not 1 <= len(observed_at) <= 64:
        raise GhostSnifferRefused("missing_observed_at")
    try:
        stamp = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        raise GhostSnifferRefused("invalid_observed_at") from None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise GhostSnifferRefused("invalid_observed_at")
    if now is not None:
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise GhostSnifferRefused("invalid_observed_at")
        if stamp.astimezone(timezone.utc) > now.astimezone(timezone.utc) \
                + timedelta(seconds=60):
            raise GhostSnifferRefused("future_observed_at")
    payload = observation.get("payload")
    if not isinstance(payload, str) or not payload:
        raise GhostSnifferRefused("missing_payload")
    if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise GhostSnifferRefused("payload_too_large")
    try:
        decoded = json.loads(payload, object_pairs_hook=_reject_duplicate_keys)
    except GhostSnifferRefused:
        raise
    except (ValueError, RecursionError) as exc:
        raise GhostSnifferRefused("payload_not_json") from exc
    if not isinstance(decoded, dict):
        raise GhostSnifferRefused("payload_not_an_object")
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    claimed = observation.get("payload_sha256")
    if not isinstance(claimed, str) or not hmac.compare_digest(claimed, digest):
        raise GhostSnifferRefused("payload_hash_mismatch")
    return observation


def parse_frame(provider: str, raw: bytes | str) -> list[dict[str, Any]]:
    """Parse one venue frame via ``stream_watch``; refuse bad providers.

    Control frames yield ``[]`` (handled upstream). Quotes with a
    non-finite or non-positive price are refused here rather than
    forwarded, so no caller can mistake them for usable market data.
    """
    if not isinstance(provider, str) or provider not in STREAM_PROVIDERS:
        raise GhostSnifferRefused(
            f"unknown_stream_source:{str(provider)[:64]}")
    try:
        quotes = parse_stream_message(provider, raw)
    except ValueError as exc:
        raise GhostSnifferRefused(str(exc)) from exc
    if len(quotes) > 100:
        raise GhostSnifferRefused("too_many_quotes_in_frame")
    for quote in quotes:
        price = quote.get("price")
        if (isinstance(price, bool) or not isinstance(price, (int, float))
                or not math.isfinite(price) or price <= 0
                or price > MAX_QUOTE_PRICE):
            raise GhostSnifferRefused("non_positive_or_non_finite_price")
        instrument = quote.get("instrument")
        if (not isinstance(instrument, str)
                or not _INSTRUMENT_TEXT.fullmatch(instrument)):
            raise GhostSnifferRefused("missing_instrument")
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
        if not isinstance(self.watchlist, dict) or not self.watchlist:
            raise GhostSnifferRefused("empty_stream_watchlist")
        unknown = {key for key in self.watchlist
                   if key not in STREAM_PROVIDERS}
        if unknown:
            raise GhostSnifferRefused(
                "unknown_stream_source:"
                + ",".join(sorted(str(key)[:64] for key in unknown)))
        for instruments in self.watchlist.values():
            if (not isinstance(instruments, (tuple, list)) or not instruments
                    or len(instruments) > 100
                    or any(not isinstance(name, str) or not name
                           or len(name) > 32 for name in instruments)):
                raise GhostSnifferRefused("invalid_stream_watchlist")
        if isinstance(allowed_providers, str):
            raise GhostSnifferRefused("providers_not_allowlisted")
        try:
            self.allowed_providers = (
                set(self.watchlist) if allowed_providers is None
                else set(allowed_providers))
        except TypeError:
            raise GhostSnifferRefused("providers_not_allowlisted") from None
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
