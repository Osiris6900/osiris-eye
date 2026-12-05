"""Point-in-time stream normalization through the instrument master.

A vendor tick is admitted only when its provider symbol maps to exactly one
canonical instrument at the event time, that instrument is tradable then, and
the caller supplied an operator entitlement attestation for it. Freshness,
gaps and ordering are the existing ``StreamingFeedGate``. This module does
not open a socket, synthesize a price, adjust a corporate action, or submit
an order. An attestation is not a vendor licence: ``vendor_rights_verified``
and ``t09_accepted`` stay false.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from .corporate_action_adjustment import adjust_historical_print
from .instrument_master import InstrumentMasterStore
from .streaming_feed_gate import FeedRejected, FeedStatus, StreamingFeedGate


@dataclass(frozen=True)
class NormalizedStreamTick:
    """One admitted vendor print, still raw and unadjusted."""

    provider: str
    provider_symbol: str
    instrument_id: str
    symbol: str
    price: str
    event_time: datetime
    available_at: datetime
    sequence: int
    mapping_effective_at: str
    mapping_source: str
    catalog_version: str
    entitlement_reference: str
    raw_sha256: str | None
    price_adjustment: str = "raw_unadjusted"
    corporate_actions_applied_to_price: bool = False
    paper_position_adjusted: bool = False
    vendor_rights_verified: bool = False
    t09_accepted: bool = False
    synthesized_by_normalizer: bool = False
    live_orders_enabled: bool = False

    def __post_init__(self) -> None:
        if self.price_adjustment != "raw_unadjusted":
            raise RuntimeError("price_adjustment_not_applied")
        if (
            self.corporate_actions_applied_to_price
            or self.paper_position_adjusted
            or self.vendor_rights_verified
            or self.t09_accepted
            or self.synthesized_by_normalizer
            or self.live_orders_enabled
        ):
            raise RuntimeError("stream_normalizer_boundary")


def _entitlement_refusal(policy: Any, instrument_id: str) -> str | None:
    """Return a refusal reason. A missing attestation is not a licence grant."""
    if not isinstance(policy, Mapping):
        return "feed_provider_policy_missing"
    if policy.get("redistribution_rights") != "permitted":
        return "feed_redistribution_not_permitted"
    reference = policy.get("entitlement_reference")
    if not isinstance(reference, str) or not reference.strip() or len(reference.strip()) > 200:
        return "feed_entitlement_reference_missing"
    instruments = policy.get("instruments")
    if (
        not isinstance(instruments, (set, frozenset, list, tuple))
        or instrument_id not in instruments
        or any(not isinstance(item, str) or not item.strip() for item in instruments)
    ):
        return "feed_instrument_not_authorized"
    return None


def _gate_entitlements(policies: Mapping[str, Any]) -> dict[str, set[str]]:
    entitled: dict[str, set[str]] = {}
    for provider, policy in policies.items():
        if not isinstance(provider, str) or not provider.strip() or len(provider.strip()) > 200:
            raise ValueError("invalid_provider_policy")
        allowed: set[str] = set()
        if isinstance(policy, Mapping):
            instruments = policy.get("instruments")
            reference = policy.get("entitlement_reference")
            if (
                policy.get("redistribution_rights") == "permitted"
                and isinstance(reference, str)
                and reference.strip()
                and isinstance(instruments, (set, frozenset, list, tuple))
            ):
                allowed = {
                    item.strip()
                    for item in instruments
                    if isinstance(item, str) and item.strip()
                }
        entitled[provider.strip()] = allowed
    return entitled


class StreamSymbolNormalizer:
    """Resolve a vendor symbol, then admit the tick on the canonical instrument.

    Instances are single-threaded, matching ``StreamingFeedGate``. The gate's
    cursor moves only after the master and the entitlement checks succeed.
    """

    def __init__(
        self,
        store: InstrumentMasterStore,
        policies: Mapping[str, Any],
        *,
        max_age: timedelta = timedelta(seconds=10),
        max_future_skew: timedelta = timedelta(seconds=2),
    ) -> None:
        if not isinstance(store, InstrumentMasterStore):
            raise TypeError("instrument_master_required")
        if not isinstance(policies, Mapping):
            raise TypeError("feed_policy_required")
        self._store = store
        self._policies = dict(policies)
        self._gate = StreamingFeedGate(
            _gate_entitlements(self._policies),
            max_age=max_age,
            max_future_skew=max_future_skew,
        )

    def ingest(
        self,
        *,
        provider: str,
        provider_symbol: str,
        price: str,
        event_time: datetime,
        available_at: datetime,
        sequence: int,
        now: datetime,
        raw_payload: bytes | None = None,
        declared_adjustment: str = "raw_unadjusted",
    ) -> NormalizedStreamTick:
        if declared_adjustment != "raw_unadjusted":
            raise FeedRejected("price_adjustment_not_applied")
        if not isinstance(provider, str) or not provider.strip():
            raise FeedRejected("provider and instrument_id are required")
        _positive_price(price)
        provider_key = provider.strip()
        mapping = self._mapping(provider_key, provider_symbol, event_time)
        decision = self._tradable(mapping["instrument_id"], price, event_time)
        refusal = _entitlement_refusal(
            self._policies.get(provider_key), mapping["instrument_id"],
        )
        if refusal is not None:
            raise FeedRejected(refusal)
        policy = self._policies[provider_key]
        digest = _raw_digest(raw_payload)
        tick = self._gate.ingest(
            provider=provider_key,
            instrument_id=mapping["instrument_id"],
            price=price,
            event_time=event_time,
            available_at=available_at,
            sequence=sequence,
            now=now,
        )
        return NormalizedStreamTick(
            provider=tick.provider,
            provider_symbol=mapping["provider_symbol"],
            instrument_id=tick.instrument_id,
            symbol=decision["symbol"],
            price=format(tick.price, "f"),
            event_time=tick.event_time,
            available_at=tick.available_at,
            sequence=tick.sequence,
            mapping_effective_at=mapping["effective_at"],
            mapping_source=mapping["source"],
            catalog_version=decision["catalog_version"],
            entitlement_reference=str(policy["entitlement_reference"]).strip(),
            raw_sha256=digest,
        )

    def read(
        self,
        *,
        provider: str,
        provider_symbol: str,
        now: datetime,
    ) -> dict[str, Any]:
        """Re-check the cursor. A stale, gapped or unmapped stream has no price."""
        if not isinstance(provider, str) or not provider.strip():
            raise FeedRejected("provider and instrument_id are required")
        provider_key = provider.strip()
        clock = _aware(now, "now")
        try:
            mapping = self._mapping(provider_key, provider_symbol, clock)
        except FeedRejected as exc:
            if str(exc) not in {"unmapped_provider_symbol", "ambiguous_provider_symbol"}:
                raise
            return _withheld(str(exc), provider_key, None)
        status = self._gate.status(provider_key, mapping["instrument_id"], clock)
        refusal = _entitlement_refusal(
            self._policies.get(provider_key), mapping["instrument_id"],
        )
        tradable = True
        reason = None
        try:
            self._tradable(mapping["instrument_id"], None, clock)
        except FeedRejected as exc:
            tradable = False
            reason = str(exc)
        fresh = (
            status.state == "fresh"
            and status.usable
            and status.price is not None
            and refusal is None
            and tradable
        )
        return {
            "state": status.state if refusal is None and tradable else "refused",
            "reason": None if fresh else (refusal or reason or f"feed_{status.state}"),
            "usable": fresh,
            "price": format(status.price, "f") if fresh else None,
            "provider": provider_key,
            "provider_symbol": mapping["provider_symbol"],
            "instrument_id": mapping["instrument_id"],
            "sequence": status.sequence if fresh else None,
            "price_adjustment": "raw_unadjusted",
            "corporate_actions_applied_to_price": False,
            "paper_position_adjusted": False,
            "vendor_rights_verified": False,
            "t09_accepted": False,
            "synthesized_by_normalizer": False,
            "live_orders_enabled": False,
            "transport_alive": status.transport_alive,
        }

    def replay(
        self,
        *,
        provider: str,
        provider_symbol: str,
        price: str,
        event_time: datetime,
        available_at: datetime,
        as_of: datetime,
        total_return: bool = False,
    ) -> dict[str, Any]:
        """Replay one print on the instrument it mapped to at the event time.

        Splits strictly after that print and at or before ``as_of`` divide the
        price. The live cursor does not move, and no paper position is written.
        """
        if total_return is not False:
            raise FeedRejected("total_return_adjustment_not_applied")
        if not isinstance(provider, str) or not provider.strip():
            raise FeedRejected("provider and instrument_id are required")
        _positive_price(price)
        provider_key = provider.strip()
        event = _aware(event_time, "event_time")
        available = _aware(available_at, "available_at")
        query = _aware(as_of, "as_of")
        if event > available:
            raise FeedRejected("observation available before event")
        if query < available:
            raise FeedRejected("replay_before_availability")
        mapping = self._mapping(provider_key, provider_symbol, event)
        decision = self._tradable(mapping["instrument_id"], price, event)
        refusal = _entitlement_refusal(
            self._policies.get(provider_key), mapping["instrument_id"],
        )
        if refusal is not None:
            raise FeedRejected(refusal)
        try:
            adjusted = adjust_historical_print(
                self._store,
                instrument_id=mapping["instrument_id"],
                price=price,
                event_time=event.isoformat(),
                as_of=query.isoformat(),
            )
        except ValueError as exc:
            raise FeedRejected(str(exc)) from exc
        return {
            "provider": provider_key,
            "provider_symbol": mapping["provider_symbol"],
            "instrument_id": mapping["instrument_id"],
            "symbol": decision["symbol"],
            "mapping_effective_at": mapping["effective_at"],
            "mapping_as_of": event.isoformat(),
            "event_time": adjusted["event_time"],
            "available_at": available.isoformat(),
            "as_of": adjusted["as_of"],
            "raw_price": adjusted["raw_price"],
            "adjusted_price": adjusted["adjusted_price"],
            "split_factor": adjusted["split_factor"],
            "price_basis": adjusted["price_basis"],
            "splits_applied": adjusted["splits_applied"],
            "not_applied_to_price": adjusted["not_applied_to_price"],
            "catalog_version": decision["catalog_version"],
            "entitlement_reference": str(
                self._policies[provider_key]["entitlement_reference"]
            ).strip(),
            "corporate_actions_applied_to_price": adjusted["split_factor"] != "1",
            "paper_position_adjusted": False,
            "total_return_applied": False,
            "vendor_rights_verified": False,
            "t09_accepted": False,
            "synthesized_by_normalizer": False,
            "live_orders_enabled": False,
            "live_cursor_moved": False,
        }

    def _mapping(self, provider: str, provider_symbol: str, as_of: datetime) -> dict[str, Any]:
        instant = _aware(as_of, "event_time")
        try:
            mapping = self._store.resolve_unique(
                provider, provider_symbol, as_of=instant.isoformat(),
            )
        except ValueError as exc:
            if str(exc) == "ambiguous_provider_symbol":
                raise FeedRejected("ambiguous_provider_symbol") from exc
            raise FeedRejected("invalid_provider_mapping") from exc
        if mapping is None:
            raise FeedRejected("unmapped_provider_symbol")
        return mapping

    def _tradable(self, instrument_id: str, price: str | None, as_of: datetime) -> dict[str, Any]:
        instant = _aware(as_of, "event_time").isoformat()
        record = self._store.get(instrument_id, as_of=instant)
        if record is None:
            raise FeedRejected("instrument_not_in_master")
        symbol = record["instrument"].get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            raise FeedRejected("instrument_not_in_master")
        decision = self._store.assess(symbol, price=price, as_of=instant)
        if (
            not decision.get("ok")
            or decision.get("instrument_id") != instrument_id
        ):
            reason = decision.get("reason") or "unknown_instrument"
            if decision.get("instrument_id") not in {None, instrument_id}:
                reason = "ambiguous_instrument"
            raise FeedRejected(str(reason))
        return {"symbol": symbol, "catalog_version": decision["catalog_version"]}


def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise FeedRejected(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _positive_price(price: str) -> None:
    try:
        parsed = Decimal(price)
    except (InvalidOperation, ValueError, TypeError):
        raise FeedRejected("invalid price") from None
    if isinstance(price, bool) or not isinstance(price, str):
        raise FeedRejected("invalid price")
    if not parsed.is_finite() or parsed <= 0:
        raise FeedRejected("price must be finite and positive")


def _raw_digest(payload: bytes | None) -> str | None:
    if payload is None:
        return None
    if not isinstance(payload, (bytes, bytearray)) or len(payload) > 1_048_576:
        raise FeedRejected("invalid_raw_payload")
    return hashlib.sha256(bytes(payload)).hexdigest()


def _withheld(reason: str, provider: str, status: FeedStatus | None) -> dict[str, Any]:
    return {
        "state": "refused",
        "reason": reason,
        "usable": False,
        "price": None,
        "provider": provider,
        "provider_symbol": None,
        "instrument_id": None,
        "sequence": None,
        "price_adjustment": "raw_unadjusted",
        "corporate_actions_applied_to_price": False,
        "paper_position_adjusted": False,
        "vendor_rights_verified": False,
        "t09_accepted": False,
        "synthesized_by_normalizer": False,
        "live_orders_enabled": False,
        "transport_alive": False if status is None else status.transport_alive,
    }
