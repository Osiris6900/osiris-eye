"""Deterministic, fail-closed multi-provider routing for sandbox market data.

Failover keeps explicit priority order, with a per-provider circuit
breaker so a repeatedly failing primary is not retried on every call
(flapping): after ``failure_threshold`` consecutive unavailable
results the provider is skipped for ``cooldown_seconds`` (caller
clock, injectable for tests), then allowed one half-open trial.
Data-validation failures still propagate immediately and never count
toward the breaker -- bad data is not an availability signal.
"""
from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from typing import Any

from .market_gateway import MarketDataGateway, MarketDataUnavailable

_MAX_PROVIDERS = 32
_MAX_NAME = 128


def _bounded_reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:128] or "provider_unavailable"


class MultiProviderMarketDataRouter:
    """Try explicitly ordered providers; never downgrade data-validation failures."""

    def __init__(
        self,
        gateway: MarketDataGateway,
        provider_order: list[str],
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not isinstance(provider_order, list) or not provider_order \
                or len(provider_order) > _MAX_PROVIDERS:
            raise ValueError("provider_order_must_not_be_empty")
        normalized = [item.strip() for item in provider_order
                      if isinstance(item, str)]
        if len(normalized) != len(provider_order) or any(
                not item or len(item) > _MAX_NAME
                or any(ord(c) < 32 or ord(c) == 127 for c in item)
                for item in normalized):
            raise ValueError("invalid_provider_name")
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate_provider_in_order")
        if isinstance(failure_threshold, bool) \
                or not isinstance(failure_threshold, int) \
                or not 1 <= failure_threshold <= 100:
            raise ValueError("invalid_failure_threshold")
        if isinstance(cooldown_seconds, bool) \
                or not isinstance(cooldown_seconds, (int, float)):
            raise ValueError(  # noqa: TRY004 - uniform fail-closed type
                "invalid_cooldown_seconds")
        try:
            cooldown = float(cooldown_seconds)
        except OverflowError:
            raise ValueError("invalid_cooldown_seconds") from None
        if not math.isfinite(cooldown) or not 0 <= cooldown <= 3600:
            raise ValueError("invalid_cooldown_seconds")
        if clock is not None and not callable(clock):
            raise ValueError("invalid_clock")
        self._gateway = gateway
        self._provider_order = tuple(normalized)
        self._failure_threshold = failure_threshold
        self._cooldown = cooldown
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._consecutive_failures = {name: 0 for name in normalized}
        self._circuit_open_until = {name: 0.0 for name in normalized}

    def _now(self) -> float:
        try:
            now = float(self._clock())
        except (TypeError, ValueError, OverflowError):
            raise ValueError("untrusted_clock") from None
        if not math.isfinite(now):
            # A NaN clock would compare False against every cooldown
            # deadline and silently disable the breaker.
            raise ValueError("untrusted_clock")
        return now

    def providers(self) -> dict[str, Any]:
        status = self._gateway.providers()
        if not isinstance(status, dict) \
                or not isinstance(status.get("providers"), list):
            raise ValueError(  # noqa: TRY004 - uniform fail-closed type
                "invalid_provider_status")
        by_name = {}
        for item in status["providers"]:
            if not isinstance(item, dict) \
                    or not isinstance(item.get("provider"), str):
                raise ValueError(  # noqa: TRY004 - uniform fail-closed
                    "invalid_provider_status")
            by_name[item["provider"]] = item
        now = self._now()
        ordered = []
        with self._lock:
            for priority, name in enumerate(self._provider_order, start=1):
                item = dict(by_name.get(name, {
                    "provider": name, "mode": None, "configured": False,
                    "operator_entitlement_reference_present": False,
                    "available": False,
                }))
                item["priority"] = priority
                item["consecutive_failures"] = \
                    self._consecutive_failures[name]
                item["circuit_open"] = \
                    now < self._circuit_open_until[name]
                ordered.append(item)
        return {
            "providers": ordered,
            "routing_policy": "priority_order_failover",
            "live_market_data_enabled": False,
            "note": "Availability means sandbox/synthetic adapter plus operator reference; licensing is not independently verified.",
        }

    def fetch_bars(self, symbol: str, start: str, end: str) -> dict[str, Any]:
        for field, value in (("symbol", symbol), ("start", start),
                             ("end", end)):
            if not isinstance(value, str) or not value.strip() \
                    or len(value) > 256 \
                    or any(ord(c) < 32 or ord(c) == 127 for c in value):
                raise ValueError(f"invalid_{field}")
        failures: list[dict[str, str]] = []
        for provider in self._provider_order:
            now = self._now()
            with self._lock:
                circuit_open = now < self._circuit_open_until[provider]
            if circuit_open:
                failures.append({"provider": provider,
                                 "reason": "circuit_open_cooldown"})
                continue
            try:
                result = self._gateway.fetch_bars(
                    provider, symbol, start, end)
            except MarketDataUnavailable as exc:
                with self._lock:
                    self._consecutive_failures[provider] += 1
                    if self._consecutive_failures[provider] \
                            >= self._failure_threshold:
                        self._circuit_open_until[provider] = \
                            now + self._cooldown
                failures.append({"provider": provider,
                                 "reason": _bounded_reason(exc)})
                continue
            if not isinstance(result, dict):
                raise ValueError("invalid_provider_result")  # noqa: TRY004 - uniform fail-closed error type
            with self._lock:
                self._consecutive_failures[provider] = 0
                self._circuit_open_until[provider] = 0.0
            # Copy: never mutate the gateway's own result object.
            result = dict(result)
            result["routing"] = {
                "policy": "priority_order_failover",
                "selected_provider": provider,
                "prior_provider_failures": failures,
                "live_execution": False,
            }
            return result
        raise MarketDataUnavailable("all_configured_providers_unavailable")
