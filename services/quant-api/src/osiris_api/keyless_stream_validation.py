"""Keyless streaming validation against the canonical instrument master.

Keyless public access is not a licence. ``StreamSymbolNormalizer`` admits a
vendor print only under an operator policy claiming redistribution rights;
keyless data carries no such rights, so forcing it through that path would
require a false ``permitted`` claim. This module is the honest alternative:
a print is validated for *local paper/research use only* when its provider
symbol maps, at the event time, to exactly one canonical instrument whose
asset class, base and quote currency agree with the provider symbol. Quote
currencies are never conflated (``BTCUSDT`` is not ``BTC-USD``), a daily
provider is not a stream, and freshness/gaps/ordering are enforced by
``StreamingFeedGate`` per provider stream. Nothing here opens a socket,
relays data to peers, or authorizes live trading: ``licensed``,
``redistribution_authorized``, ``relay_to_peers_authorized`` and
``live_trading_authorized`` stay false on every result.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .feed_admission import FeedAdmissionRejection, admit_untrusted_feed_print
from .instrument_master import InstrumentMasterStore
from .keyless_connection import KEYLESS_PROVIDERS, provenance
from .public_market_data import KrakenPublicMarketDataAdapter
from .streaming_feed_gate import FeedRejected, StreamingFeedGate

# Explicit USD spot mappings whose canonical instruments exist in the
# checked-in fixture. Seeding is opt-in and effective-dated by the caller;
# it asserts the mapping from that instant, not a vendor licence.
SEEDABLE_KEYLESS_MAPPINGS = (
    ("coinbase-public", "BTC-USD", "crypto:PAPER:BTC-USD"),
    ("coinbase-public", "ETH-USD", "crypto:PAPER:ETH-USD"),
    ("kraken-public", "BTC-USD", "crypto:PAPER:BTC-USD"),
    ("kraken-public", "ETH-USD", "crypto:PAPER:ETH-USD"),
)
_SEED_SOURCE = "keyless-usd-spot-mapping-v1"
# Probe symbols audited for every keyless provider, mapped or not.
_AUDIT_SYMBOLS = (
    ("coinbase-public", "BTC-USD"),
    ("coinbase-public", "ETH-USD"),
    ("kraken-public", "BTC-USD"),
    ("kraken-public", "ETH-USD"),
    ("binance-public", "BTCUSDT"),
    ("stooq-daily", "SPY.US"),
    ("bitstamp-public", "BTC-USD"),
    ("gemini-public", "BTC-USD"),
    ("bybit-public", "BTCUSDT"),
    ("okx-public", "BTC-USDT"),
    ("frankfurter-ecb", "EUR-USD"),
    ("kucoin-public", "BTC-USDT"),
    ("gate-public", "BTC-USDT"),
    ("htx-public", "BTCUSDT"),
    ("bitfinex-public", "BTC-USD"),
    ("mexc-public", "BTCUSDT"),
    ("bitget-public", "BTCUSDT"),
    ("cryptocom-public", "BTC-USDT"),
    ("poloniex-public", "BTC-USDT"),
    ("bingx-public", "BTC-USDT"),
    ("upbit-public", "BTC-KRW"),
)
# Binance/Bybit concatenate base+quote; longest quote first so USDT wins
# over USD and a USDT pair is never read as a USD pair.
_BINANCE_QUOTES = ("USDT", "USDC", "FDUSD", "BUSD", "USD", "BTC", "ETH", "BNB")
_PAIR_PROVIDERS = frozenset({
    "coinbase-public", "bitstamp-public", "gemini-public", "okx-public",
    "frankfurter-ecb", "kucoin-public", "gate-public", "bitfinex-public",
    "cryptocom-public", "poloniex-public", "bingx-public", "upbit-public",
})
# Daily reference/daily-bar providers are not streams.
_DAILY_PROVIDERS = frozenset({"stooq-daily", "frankfurter-ecb"})
_PAIR = re.compile(r"([A-Z0-9]{2,15})-([A-Z0-9]{2,15})")
_STOOQ = re.compile(r"([A-Z0-9.^_-]{1,20})\.([A-Z]{2})")


@dataclass(frozen=True)
class ParsedKeylessSymbol:
    provider: str
    provider_symbol: str
    asset_class: str
    base: str
    quote: str | None  # None when the symbol alone cannot prove currency


def parse_keyless_symbol(provider: str, provider_symbol: str) -> ParsedKeylessSymbol:
    """Parse a provider symbol strictly; no case/whitespace normalization.

    A lowercase or padded symbol is a different mapping key and a different
    stream cursor, so it is refused instead of silently canonicalized.
    """
    if provider not in KEYLESS_PROVIDERS:
        raise ValueError("unsupported_keyless_provider")
    if not isinstance(provider_symbol, str) or provider_symbol != provider_symbol.strip():
        raise ValueError("invalid_provider_symbol")
    asset_class = KEYLESS_PROVIDERS[provider][2]
    if provider in _PAIR_PROVIDERS:
        match = _PAIR.fullmatch(provider_symbol)
        if match is None:
            raise ValueError("invalid_provider_symbol")
        base, quote = match.groups()
    elif provider == "kraken-public":
        if provider_symbol not in KrakenPublicMarketDataAdapter.PRODUCTS:
            raise ValueError("unsupported_kraken_usd_product")
        base, quote = provider_symbol.split("-", 1)
    elif provider in ("binance-public", "bybit-public", "htx-public", "mexc-public",
                      "bitget-public"):
        base = quote = None
        for candidate in _BINANCE_QUOTES:
            if provider_symbol.endswith(candidate) and len(provider_symbol) > len(candidate):
                base, quote = provider_symbol[: -len(candidate)], candidate
                break
        if base is None or not re.fullmatch(r"[A-Z0-9]{2,15}", base):
            raise ValueError("invalid_provider_symbol")
    else:  # stooq-daily: suffix is a country code, not a proven currency
        match = _STOOQ.fullmatch(provider_symbol)
        if match is None:
            raise ValueError("invalid_provider_symbol")
        base, quote = match.group(1), None
    return ParsedKeylessSymbol(provider, provider_symbol, asset_class, base, quote)


def _labels(provider: str) -> dict[str, Any]:
    return {
        **provenance(provider),
        "use_scope": "local_paper_research_only",
        "live_orders_enabled": False,
        "synthesized_by_validator": False,
    }


def _mapping_digest(mapping: dict[str, Any]) -> str:
    body = {
        key: mapping[key]
        for key in ("provider", "provider_symbol", "instrument_id",
                    "effective_at", "source")
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _resolve(store: InstrumentMasterStore, parsed: ParsedKeylessSymbol,
             as_of: datetime) -> dict[str, Any]:
    try:
        mapping = store.resolve_unique(
            parsed.provider, parsed.provider_symbol, as_of=as_of.isoformat(),
        )
    except ValueError as exc:
        if str(exc) == "ambiguous_provider_symbol":
            raise FeedRejected("ambiguous_provider_symbol") from exc
        raise FeedRejected("invalid_provider_mapping") from exc
    if mapping is None:
        raise FeedRejected("unmapped_provider_symbol")
    return mapping


def _consistent_instrument(store: InstrumentMasterStore, parsed: ParsedKeylessSymbol,
                           instrument_id: str, as_of: datetime) -> dict[str, Any]:
    """Canonical record must agree on asset class, base and quote currency."""
    record = store.get(instrument_id, as_of=as_of.isoformat())
    if record is None:
        raise FeedRejected("instrument_not_in_master")
    meta = record["instrument"]
    if meta.get("asset_class") != parsed.asset_class:
        raise FeedRejected("asset_class_mismatch")
    if parsed.quote is not None and meta.get("quote_currency") != parsed.quote:
        raise FeedRejected("quote_currency_mismatch")
    symbol = meta.get("symbol")
    base_currency = meta.get("base_currency")
    if base_currency is not None and base_currency != parsed.base:
        raise FeedRejected("base_currency_mismatch")
    accepted_symbols = {parsed.base}
    if parsed.quote is not None:
        accepted_symbols.add(f"{parsed.base}-{parsed.quote}")
    if symbol not in accepted_symbols:
        raise FeedRejected("base_currency_mismatch")
    return meta


def _tradable(store: InstrumentMasterStore, instrument_id: str, symbol: str,
              price: str | None, as_of: datetime) -> dict[str, Any]:
    decision = store.assess(symbol, price=price, as_of=as_of.isoformat())
    if not decision.get("ok") or decision.get("instrument_id") != instrument_id:
        reason = decision.get("reason") or "unknown_instrument"
        if decision.get("instrument_id") not in {None, instrument_id}:
            reason = "ambiguous_instrument"
        raise FeedRejected(str(reason))
    return decision


def seed_keyless_mappings(store: InstrumentMasterStore, *, effective_at: str) -> dict[str, Any]:
    """Seed the explicit USD spot mappings; never overwrite a conflict.

    Binance ``BTCUSDT`` is deliberately not seeded onto the USD canonical
    instrument (USDT is not USD) and Stooq ``SPY.US`` is not seeded because
    the daily symbol proves neither venue nor currency. Both stay unmapped
    and fail closed until an operator maps them to a truthful canonical
    instrument.
    """
    seeded, already_present, skipped = [], [], []
    for provider, provider_symbol, instrument_id in SEEDABLE_KEYLESS_MAPPINGS:
        row = {"provider": provider, "provider_symbol": provider_symbol,
               "instrument_id": instrument_id}
        if store.get(instrument_id, as_of=effective_at) is None:
            skipped.append({**row, "reason": "canonical_instrument_missing"})
            continue
        try:
            existing = store.resolve_unique(
                provider, provider_symbol, as_of=effective_at,
            )
        except ValueError:
            skipped.append({**row, "reason": "ambiguous_provider_symbol"})
            continue
        if existing is not None:
            if existing["instrument_id"] == instrument_id:
                already_present.append(row)
            else:
                skipped.append({**row, "reason": "conflicting_mapping_not_overwritten"})
            continue
        store.put_mapping(
            provider=provider, provider_symbol=provider_symbol,
            instrument_id=instrument_id, source=_SEED_SOURCE,
            effective_at=effective_at,
        )
        seeded.append(row)
    return {
        "schema": "osiris.keyless-mapping-seed.v1",
        "effective_at": effective_at,
        "seeded": seeded,
        "already_present": already_present,
        "skipped": skipped,
        "not_seeded": [
            {"provider": "binance-public", "provider_symbol": "BTCUSDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "stooq-daily", "provider_symbol": "SPY.US",
             "reason": "daily_symbol_proves_neither_venue_nor_currency"},
            {"provider": "bitstamp-public", "provider_symbol": "BTC-USD",
             "reason": "no_seeded_canonical_mapping_for_provider"},
            {"provider": "gemini-public", "provider_symbol": "BTC-USD",
             "reason": "no_seeded_canonical_mapping_for_provider"},
            {"provider": "bybit-public", "provider_symbol": "BTCUSDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "okx-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "frankfurter-ecb", "provider_symbol": "EUR-USD",
             "reason": "daily_reference_rate_not_streaming"},
            {"provider": "kucoin-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "gate-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "htx-public", "provider_symbol": "BTCUSDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "bitfinex-public", "provider_symbol": "BTC-USD",
             "reason": "no_seeded_canonical_mapping_for_provider"},
            {"provider": "mexc-public", "provider_symbol": "BTCUSDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "bitget-public", "provider_symbol": "BTCUSDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "cryptocom-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "poloniex-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "bingx-public", "provider_symbol": "BTC-USDT",
             "reason": "usdt_quote_is_not_usd_no_canonical_instrument"},
            {"provider": "upbit-public", "provider_symbol": "BTC-KRW",
             "reason": "krw_quote_is_not_usd_no_canonical_instrument"},
        ],
        "licensed": False,
        "redistribution_authorized": False,
        "relay_to_peers_authorized": False,
        "live_trading_authorized": False,
    }


def audit_keyless_mappings(store: InstrumentMasterStore, *, as_of: datetime) -> dict[str, Any]:
    """Report mapping state per keyless probe symbol without side effects."""
    instant = _aware(as_of, "as_of")
    rows = []
    for provider, provider_symbol in _AUDIT_SYMBOLS:
        parsed = parse_keyless_symbol(provider, provider_symbol)
        row: dict[str, Any] = {
            "provider": provider, "provider_symbol": provider_symbol,
            "asset_class": parsed.asset_class, "base": parsed.base,
            "quote": parsed.quote, "instrument_id": None,
            "status": "unmapped", "reason": "unmapped_provider_symbol",
            "tradable_at_as_of": False,
        }
        try:
            mapping = _resolve(store, parsed, instant)
            meta = _consistent_instrument(
                store, parsed, mapping["instrument_id"], instant,
            )
        except FeedRejected as exc:
            reason = str(exc)
            row["status"] = (
                "ambiguous" if reason == "ambiguous_provider_symbol"
                else "unmapped" if reason == "unmapped_provider_symbol"
                else "inconsistent"
            )
            row["reason"] = reason
            rows.append(row)
            continue
        row.update({
            "instrument_id": mapping["instrument_id"],
            "status": "mapped_consistent",
            "reason": None,
            "mapping_effective_at": mapping["effective_at"],
            "mapping_source": mapping["source"],
            "mapping_sha256": _mapping_digest(mapping),
        })
        try:
            _tradable(store, mapping["instrument_id"], meta["symbol"], None, instant)
            row["tradable_at_as_of"] = True
        except FeedRejected:
            row["tradable_at_as_of"] = False
        rows.append(row)
    return {
        "schema": "osiris.keyless-mapping-audit.v1",
        "as_of": instant.isoformat(),
        "mappings": rows,
        "mapped_consistent": sum(r["status"] == "mapped_consistent" for r in rows),
        "unmapped": sum(r["status"] == "unmapped" for r in rows),
        "inconsistent_or_ambiguous": sum(
            r["status"] in {"inconsistent", "ambiguous"} for r in rows
        ),
        "catalog_version": store.catalog_version(),
        "licensed": False,
        "vendor_rights_verified": False,
        "redistribution_authorized": False,
        "relay_to_peers_authorized": False,
        "live_trading_authorized": False,
    }


class KeylessStreamValidator:
    """Admit keyless prints for local paper/research use only.

    One ``StreamingFeedGate`` per (provider, canonical instrument) stream, so
    Coinbase and Kraken prints on the same canonical pair keep independent
    sequence cursors. The gate entitlement set is built only after mapping
    and consistency checks pass; it is a cursor key, not a licence.
    Instances are single-threaded, matching the gate.
    """

    def __init__(self, store: InstrumentMasterStore, *,
                 max_age: timedelta = timedelta(seconds=10),
                 max_future_skew: timedelta = timedelta(seconds=2)) -> None:
        if not isinstance(store, InstrumentMasterStore):
            raise TypeError("instrument_master_required")
        self._store = store
        self._max_age = max_age
        self._max_future_skew = max_future_skew
        self._gates: dict[tuple[str, str], StreamingFeedGate] = {}

    def _gate(self, provider: str, instrument_id: str) -> StreamingFeedGate:
        key = (provider, instrument_id)
        gate = self._gates.get(key)
        if gate is None:
            gate = StreamingFeedGate(
                {provider: {instrument_id}},
                max_age=self._max_age, max_future_skew=self._max_future_skew,
            )
            self._gates[key] = gate
        return gate

    def _checked_mapping(self, provider: str, provider_symbol: str,
                         as_of: datetime, price: str | None,
                         ) -> tuple[ParsedKeylessSymbol, dict[str, Any],
                                    dict[str, Any], dict[str, Any]]:
        if provider not in KEYLESS_PROVIDERS:
            raise FeedRejected("unsupported_keyless_provider")
        if provider in _DAILY_PROVIDERS:
            raise FeedRejected("daily_provider_not_streaming")
        try:
            parsed = parse_keyless_symbol(provider, provider_symbol)
        except ValueError as exc:
            raise FeedRejected(str(exc)) from exc
        mapping = _resolve(self._store, parsed, as_of)
        meta = _consistent_instrument(
            self._store, parsed, mapping["instrument_id"], as_of,
        )
        decision = _tradable(
            self._store, mapping["instrument_id"], meta["symbol"], price, as_of,
        )
        return parsed, mapping, meta, decision

    def ingest(self, *, provider: str, provider_symbol: str, price: str,
               event_time: datetime, available_at: datetime, sequence: int,
               now: datetime, raw_payload: bytes | None = None,
               declared_adjustment: str = "raw_unadjusted") -> dict[str, Any]:
        if declared_adjustment != "raw_unadjusted":
            raise FeedRejected("price_adjustment_not_applied")
        _positive_price(price)
        event = _aware(event_time, "event_time")
        parsed, mapping, meta, decision = self._checked_mapping(
            provider, provider_symbol, event, price,
        )
        digest = _raw_digest(raw_payload)
        # Rust trust-boundary vote on the raw print (strict bounds,
        # freshness, keyless licensed=false) before the sequence
        # cursor is consumed; disagreement/unavailable-required
        # rejects without advancing the gate.
        try:
            admit_untrusted_feed_print(
                provider=provider, instrument=mapping["instrument_id"],
                price=float(Decimal(price)),
                event_us=_epoch_us(event), available_us=_epoch_us(
                    _aware(available_at, "available_at")),
                sequence=sequence, now_us=_epoch_us(_aware(now, "now")),
                max_age_us=int(self._max_age.total_seconds() * 1_000_000),
                provenance="keyless", licensed_claim=False,
                redistribution_claim=False,
            )
        except FeedAdmissionRejection as exc:
            # Preserve the gate's established reason vocabulary for
            # the freshness failures it used to report itself.
            detail = str(exc)
            if detail.startswith("feed_print_stale"):
                detail = "stale observation: " + detail
            elif detail.startswith(("feed_event_future_dated",
                                    "feed_available_future_dated")):
                detail = "future observation: " + detail
            raise FeedRejected(detail) from exc
        tick = self._gate(provider, mapping["instrument_id"]).ingest(
            provider=provider, instrument_id=mapping["instrument_id"],
            price=price, event_time=event_time, available_at=available_at,
            sequence=sequence, now=now,
        )
        return {
            "schema": "osiris.keyless-stream-tick.v1",
            "provider": provider,
            "provider_symbol": parsed.provider_symbol,
            "instrument_id": tick.instrument_id,
            "symbol": meta["symbol"],
            "asset_class": meta["asset_class"],
            "base_currency": parsed.base,
            "quote_currency": meta["quote_currency"],
            "price": format(tick.price, "f"),
            "price_adjustment": "raw_unadjusted",
            "event_time": tick.event_time.isoformat(),
            "available_at": tick.available_at.isoformat(),
            "sequence": tick.sequence,
            "mapping_effective_at": mapping["effective_at"],
            "mapping_source": mapping["source"],
            "mapping_sha256": _mapping_digest(mapping),
            "catalog_version": decision["catalog_version"],
            "raw_sha256": digest,
            **_labels(provider),
        }

    def read(self, *, provider: str, provider_symbol: str,
             now: datetime) -> dict[str, Any]:
        """Fresh price only; stale, gapped, unmapped or remapped withholds it."""
        clock = _aware(now, "now")
        if provider not in KEYLESS_PROVIDERS:
            raise FeedRejected("unsupported_keyless_provider")
        base = {
            "schema": "osiris.keyless-stream-read.v1",
            "provider": provider, "provider_symbol": provider_symbol,
            "instrument_id": None, "usable": False, "price": None,
            "sequence": None, "state": "refused", "transport_alive": False,
            **_labels(provider),
        }
        try:
            parsed, mapping, meta, _decision = self._checked_mapping(
                provider, provider_symbol, clock, None,
            )
        except FeedRejected as exc:
            return {**base, "reason": str(exc)}
        base["instrument_id"] = mapping["instrument_id"]
        base["symbol"] = meta["symbol"]
        gate = self._gates.get((provider, mapping["instrument_id"]))
        if gate is None:
            return {**base, "state": "unknown", "reason": "feed_unknown"}
        status = gate.status(provider, mapping["instrument_id"], clock)
        fresh = status.state == "fresh" and status.usable and status.price is not None
        return {
            **base,
            "state": status.state,
            "reason": None if fresh else f"feed_{status.state}",
            "usable": fresh,
            "price": format(status.price, "f") if fresh else None,
            "sequence": status.sequence if fresh else None,
            "transport_alive": status.transport_alive,
            "mapping_sha256": _mapping_digest(mapping),
        }


def _epoch_us(value: datetime) -> int:
    return (value - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(microseconds=1)


def _aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise FeedRejected(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _positive_price(price: str) -> None:
    if isinstance(price, bool) or not isinstance(price, str) or price != price.strip():
        raise FeedRejected("invalid price")
    try:
        parsed = Decimal(price)
    except (InvalidOperation, ValueError, TypeError):
        raise FeedRejected("invalid price") from None
    if not parsed.is_finite() or parsed <= 0:
        raise FeedRejected("price must be finite and positive")


def _raw_digest(payload: bytes | None) -> str | None:
    if payload is None:
        return None
    if not isinstance(payload, (bytes, bytearray)) or len(payload) > 1_048_576:
        raise FeedRejected("invalid_raw_payload")
    return hashlib.sha256(bytes(payload)).hexdigest()
