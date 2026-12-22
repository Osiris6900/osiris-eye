"""Keyless data pipeline: live public ingest -> local archive -> dashboard.

One bounded read-only fetch per provider/symbol through the same public
adapters the market gateway registers (Coinbase + Kraken by default, the
two providers with seeded BTC-USD/ETH-USD mappings). Bars are appended to a
local hash-chained JSONL archive: each record binds the previous record's
hash, duplicates are skipped, and any tampering breaks verification.

Keyless is NOT licensed: every record and summary carries
``licensed=false``, ``redistribution_authorized=false`` and
``relay_to_peers_authorized=false``. The archive is local-only research
data; nothing here authorizes live trading or peer relay. A provider that
fails is reported honestly (degraded); if every provider fails the ingest
fails closed and nothing is written.

Continuous mode (``run_ingest_loop``) repeats the bounded ingest on an
interval with exponential backoff on failure/degradation, for use under a
scheduler (cron/systemd) or as a long-running loop. Freshness is evaluated
against the latest bar per expected series: missing, stale, future-dated
or unparseable data is fail-closed -- ``signals_allowed`` is false, the
dashboard withholds ``usable_close``, and ``require_fresh_keyless``
refuses signal use. Freshness never upgrades licensing: fresh keyless
data is still ``licensed=false`` and never relayed to peers.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .keyless_archive_rust import rust_verify_keyless_archive
from .keyless_connection import KEYLESS_PROVIDERS, provenance
from .market_gateway import MarketDataGateway, MarketDataUnavailable

SCHEMA = "osiris.keyless-pipeline-record.v1"
SUMMARY_SCHEMA = "osiris.keyless-archive-summary.v1"
ARCHIVE_PATH_ENV = "OSIRIS_KEYLESS_ARCHIVE_PATH"
DEFAULT_PROVIDERS = ("coinbase-public", "kraken-public")
DEFAULT_SYMBOLS = ("BTC-USD", "ETH-USD")
GENESIS_HASH = "0" * 64
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_RECORD_BYTES = 64 * 1024
# Bars are 1-minute; a latest bar older than this is stale for signals.
DEFAULT_MAX_STALE_SECONDS = 300
MAX_FUTURE_SKEW_SECONDS = 60
FRESHNESS_SCHEMA = "osiris.keyless-freshness.v1"
_LABELS = {
    "access": "keyless",
    "licensed": False,
    "vendor_rights_verified": False,
    "redistribution_authorized": False,
    "relay_to_peers_authorized": False,
    "live_trading_authorized": False,
}


def archive_path(environ=None) -> Path:
    env = os.environ if environ is None else environ
    configured = env.get(ARCHIVE_PATH_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "data" / "keyless-archive.jsonl"


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode()


def _record_hash(record: dict) -> str:
    sealed = {key: value for key, value in record.items() if key != "record_hash"}
    return hashlib.sha256(_canonical(sealed)).hexdigest()


def _reject_duplicate_keys(pairs: list) -> dict:
    """``json.loads`` last-wins would let two different byte strings
    hash to the same record; duplicate keys are ambiguous, refuse."""
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError("duplicate_key")
        record[key] = value
    return record


def _reject_constant(_name: str):
    raise ValueError("non_finite_number")


def read_archive(path: Path) -> list[dict]:
    """Read and verify the whole chain; fail closed on any tampering.

    Python parses and checks the chain; when the Rust verifier is
    configured (``keyless_archive_rust``) it must independently agree
    on the raw bytes, and when it is required but unconfigured the
    archive is refused rather than verified Python-only.
    """
    if path.is_symlink():
        raise ValueError("keyless_archive_symlink_refused")
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("invalid_keyless_archive_file")
    raw = path.read_bytes()
    records, previous = [], GENESIS_HASH
    for line in raw.splitlines():
        if not line:
            continue
        if len(line) > MAX_RECORD_BYTES:
            raise ValueError("keyless_archive_record_too_large")
        try:
            record = json.loads(line, object_pairs_hook=_reject_duplicate_keys,
                                parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise ValueError("invalid_keyless_archive_record") from None
        if (not isinstance(record, dict) or record.get("schema") != SCHEMA
                or record.get("prev_hash") != previous
                or record.get("record_hash") != _record_hash(record)
                or record.get("access") != "keyless"
                or any(record.get(key) is not False for key in _LABELS if key != "access")
                or record.get("provider") not in KEYLESS_PROVIDERS
                or not isinstance(record.get("bar"), dict)):
            raise ValueError("keyless_archive_chain_broken")
        records.append(record)
        previous = record["record_hash"]
    ok, reason = rust_verify_keyless_archive(
        raw, providers=tuple(KEYLESS_PROVIDERS),
        expected_records=len(records), expected_head_hash=previous)
    if not ok:
        raise ValueError(reason)
    return records


def _gateway_for(providers) -> MarketDataGateway:
    gateway = MarketDataGateway()
    for provider in providers:
        factory, _symbol, asset_class, reference = KEYLESS_PROVIDERS[provider]
        gateway.register_adapter(
            provider, factory(), supported_asset_classes=[asset_class],
            entitlement_reference=reference,
        )
    return gateway


def ingest_keyless(*, providers=DEFAULT_PROVIDERS, symbols=DEFAULT_SYMBOLS,
                   hours: float = 3, path: Path | None = None,
                   gateway: MarketDataGateway | None = None,
                   clock=lambda: datetime.now(UTC)) -> dict:
    """Fetch real keyless bars and append new ones to the local archive."""
    providers, symbols = tuple(providers), tuple(symbols)
    if not providers or any(p not in KEYLESS_PROVIDERS for p in providers):
        raise ValueError("unsupported_keyless_provider")
    if not symbols or len(symbols) > 8 or not 0 < hours <= 72:
        raise ValueError("invalid_keyless_pipeline_request")
    target = archive_path() if path is None else Path(path)
    existing = read_archive(target)
    seen = {(r["provider"], r["bar"]["symbol"], r["bar"]["event_time"]) for r in existing}
    previous = existing[-1]["record_hash"] if existing else GENESIS_HASH
    gateway = gateway or _gateway_for(providers)
    now = clock()
    start = now - timedelta(hours=hours)
    appended, per_provider, failures = [], {}, {}
    for provider in providers:
        asset_class = KEYLESS_PROVIDERS[provider][2]
        fetched = added = 0
        for symbol in symbols:
            try:
                result = gateway.fetch_bars(
                    provider, symbol, start.isoformat(), now.isoformat(),
                    asset_class=asset_class)
            except (MarketDataUnavailable, ValueError, TypeError, OverflowError):
                failures.setdefault(provider, []).append(symbol)
                continue
            if result.get("provenance", {}).get("licensed") is not False:
                failures.setdefault(provider, []).append(symbol)
                continue
            fetched += result["bars_returned"]
            for bar in result["bars"]:
                key = (provider, bar["symbol"], bar["event_time"])
                if key in seen:
                    continue
                seen.add(key)
                record = {
                    "schema": SCHEMA, "provider": provider,
                    "ingested_at": now.isoformat(), "bar": bar,
                    "provenance": provenance(provider),
                    **_LABELS, "prev_hash": previous,
                }
                record["record_hash"] = _record_hash(record)
                previous = record["record_hash"]
                appended.append(record)
                added += 1
        per_provider[provider] = {"bars_fetched": fetched, "bars_appended": added}
    if len(failures) == len(providers) and all(
            len(failures[p]) == len(symbols) for p in providers):
        raise ValueError("keyless_pipeline_unavailable")
    if appended:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("ab") as handle:
            os.chmod(target, 0o600)
            for record in appended:
                handle.write(_canonical(record) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    return {
        "schema": "osiris.keyless-pipeline-ingest.v1",
        "status": "degraded" if failures else "ok",
        "ingested_at": now.isoformat(),
        "providers": per_provider,
        "failures": failures,
        "bars_appended": len(appended),
        "archive_records": len(existing) + len(appended),
        "archive_head_hash": previous,
        **_LABELS,
        "live_execution": False,
        "broker_order_submitted": False,
    }


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _series_freshness(records, *, now: datetime, max_stale_seconds: float,
                      providers, symbols) -> tuple[list[dict], list[str]]:
    """Per-expected-series freshness; anything doubtful counts as stale."""
    latest: dict[str, dict] = {}
    counts: dict[str, int] = {}
    for record in records:
        bar = record["bar"]
        key = f"{record['provider']}:{bar['symbol']}"
        counts[key] = counts.get(key, 0) + 1
        if key not in latest or str(bar.get("event_time")) > str(
                latest[key]["bar"].get("event_time")):
            latest[key] = record
    series, stale = [], []
    for provider in providers:
        for symbol in symbols:
            key = f"{provider}:{symbol}"
            record = latest.get(key)
            if record is None:
                series.append({
                    "provider": provider, "symbol": symbol, "bars": 0,
                    "latest_event_time": None, "latest_close": None,
                    "usable_close": None, "age_seconds": None,
                    "fresh": False, "stale": True, "reason": "missing_series",
                })
                stale.append(key)
                continue
            bar = record["bar"]
            event_time = _parse_time(bar.get("event_time"))
            if event_time is None:
                age, fresh, reason = None, False, "unparseable_event_time"
            else:
                age = (now - event_time).total_seconds()
                if age < -MAX_FUTURE_SKEW_SECONDS:
                    fresh, reason = False, "future_dated_bar"
                elif age > max_stale_seconds:
                    fresh, reason = False, "stale_bar"
                else:
                    fresh, reason = True, "fresh"
            if not fresh:
                stale.append(key)
            series.append({
                "provider": provider, "symbol": symbol,
                "bars": counts.get(key, 0),
                "latest_event_time": bar.get("event_time"),
                "latest_close": bar.get("close"),
                # Fail-closed: a stale close is shown for diagnosis only,
                # never as a usable price for dashboard/signals.
                "usable_close": bar.get("close") if fresh else None,
                "age_seconds": age,
                "fresh": fresh, "stale": not fresh, "reason": reason,
            })
    return series, stale


def _validate_freshness_request(max_stale_seconds, providers, symbols):
    providers, symbols = tuple(providers), tuple(symbols)
    if (not providers or any(p not in KEYLESS_PROVIDERS for p in providers)
            or not symbols or len(symbols) > 8
            or not 0 < max_stale_seconds <= 86400):
        raise ValueError("invalid_keyless_freshness_request")
    return providers, symbols


def freshness_status(*, path: Path | None = None,
                     max_stale_seconds: float = DEFAULT_MAX_STALE_SECONDS,
                     providers=DEFAULT_PROVIDERS, symbols=DEFAULT_SYMBOLS,
                     clock=lambda: datetime.now(UTC)) -> dict:
    """Freshness of the verified archive; stale/missing fails closed.

    A broken chain raises (``read_archive``); callers that must always
    answer (dashboard/endpoint) convert that to ``signals_allowed=false``.
    """
    providers, symbols = _validate_freshness_request(
        max_stale_seconds, providers, symbols)
    target = archive_path() if path is None else Path(path)
    records = read_archive(target)
    now = clock()
    series, stale = _series_freshness(
        records, now=now, max_stale_seconds=max_stale_seconds,
        providers=providers, symbols=symbols)
    fresh = bool(records) and not stale
    return {
        "schema": FRESHNESS_SCHEMA,
        "status": "fresh" if fresh else ("stale" if records else "unavailable"),
        "fresh": fresh,
        "signals_allowed": fresh,
        "evaluated_at": now.isoformat(),
        "max_stale_seconds": max_stale_seconds,
        "records": len(records),
        "stale_series": stale,
        "series": series,
        **_LABELS,
        "live_execution": False,
    }


def require_fresh_keyless(**kwargs) -> dict:
    """Signal gate: return freshness only if fresh, else refuse (fail-closed)."""
    status = freshness_status(**kwargs)
    if not status["signals_allowed"]:
        raise ValueError(
            "keyless_data_unavailable" if status["status"] == "unavailable"
            else "keyless_data_stale")
    return status


def archive_summary(*, path: Path | None = None,
                    max_stale_seconds: float = DEFAULT_MAX_STALE_SECONDS,
                    providers=DEFAULT_PROVIDERS, symbols=DEFAULT_SYMBOLS,
                    clock=lambda: datetime.now(UTC)) -> dict:
    """Dashboard projection of the verified local archive; never fabricates.

    Includes freshness: when any expected series is missing/stale the
    summary is ``signals_allowed=false`` and each stale series withholds
    ``usable_close`` (``latest_close`` remains, labelled stale, for
    diagnosis only).
    """
    providers, symbols = _validate_freshness_request(
        max_stale_seconds, providers, symbols)
    target = archive_path() if path is None else Path(path)
    records = read_archive(target)
    now = clock()
    series, stale = _series_freshness(
        records, now=now, max_stale_seconds=max_stale_seconds,
        providers=providers, symbols=symbols)
    # Keep any archived series outside the expected set visible (diagnosis),
    # but they never make the archive fresh or signal-usable.
    expected = {f"{s['provider']}:{s['symbol']}" for s in series}
    extra: dict[str, dict] = {}
    for record in records:
        bar = record["bar"]
        key = f"{record['provider']}:{bar['symbol']}"
        if key in expected:
            continue
        entry = extra.setdefault(key, {
            "provider": record["provider"], "symbol": bar["symbol"], "bars": 0,
            "latest_event_time": None, "latest_close": None,
            "usable_close": None, "age_seconds": None,
            "fresh": False, "stale": True, "reason": "unexpected_series",
        })
        entry["bars"] += 1
        if entry["latest_event_time"] is None or str(
                bar.get("event_time")) > str(entry["latest_event_time"]):
            entry["latest_event_time"] = bar.get("event_time")
            entry["latest_close"] = bar.get("close")
    fresh = bool(records) and not stale
    return {
        "schema": SUMMARY_SCHEMA,
        "available": bool(records),
        "chain_verified": True,
        "records": len(records),
        "archive_head_hash": records[-1]["record_hash"] if records else None,
        "series": series + [extra[key] for key in sorted(extra)],
        "freshness_status": "fresh" if fresh else (
            "stale" if records else "unavailable"),
        "fresh": fresh,
        "signals_allowed": fresh,
        "stale_series": stale,
        "evaluated_at": now.isoformat(),
        "max_stale_seconds": max_stale_seconds,
        **_LABELS,
        "live_execution": False,
    }


def run_ingest_loop(*, interval_seconds: float = 60,
                    max_backoff_seconds: float = 900,
                    max_iterations: int | None = None,
                    hours: float = 1, path: Path | None = None,
                    providers=DEFAULT_PROVIDERS, symbols=DEFAULT_SYMBOLS,
                    ingest_fn=None, sleep_fn=time.sleep,
                    should_stop=None) -> dict:
    """Scheduled/continuous ingest: repeat bounded ingest with backoff.

    Delay after a clean ingest is ``interval_seconds``; after a degraded
    or failed ingest it doubles per consecutive failure, capped at
    ``max_backoff_seconds``, and resets on the next clean ingest. A total
    provider outage (``keyless_pipeline_unavailable``) is counted and
    backed off, never written or faked. ``max_iterations=None`` runs
    until ``should_stop()`` or KeyboardInterrupt (scheduler/service mode);
    a bounded count is for cron-style/test runs. Paper-only throughout.
    """
    if not 0 < interval_seconds <= 3600:
        raise ValueError("invalid_keyless_loop_request")
    if not interval_seconds <= max_backoff_seconds <= 86400:
        raise ValueError("invalid_keyless_loop_request")
    if max_iterations is not None and not 1 <= max_iterations <= 100000:
        raise ValueError("invalid_keyless_loop_request")
    if ingest_fn is None:
        def ingest_fn():
            return ingest_keyless(providers=providers, symbols=symbols,
                                  hours=hours, path=path)
    attempts = successes = degraded = failures = bars_appended = 0
    consecutive_failures = 0
    delays: deque = deque(maxlen=100)
    last_status, last_error = None, None
    while max_iterations is None or attempts < max_iterations:
        if should_stop is not None and should_stop():
            break
        attempts += 1
        try:
            result = ingest_fn()
        except ValueError as error:
            failures += 1
            consecutive_failures += 1
            last_status, last_error = "unavailable", str(error)
        else:
            bars_appended += int(result.get("bars_appended") or 0)
            last_error = None
            if result.get("status") == "degraded":
                degraded += 1
                consecutive_failures += 1
                last_status = "degraded"
            else:
                successes += 1
                consecutive_failures = 0
                last_status = "ok"
        if max_iterations is not None and attempts >= max_iterations:
            break
        if should_stop is not None and should_stop():
            break
        delay = min(max_backoff_seconds,
                    interval_seconds * (2 ** consecutive_failures))
        delays.append(delay)
        sleep_fn(delay)
    return {
        "schema": "osiris.keyless-pipeline-loop.v1",
        "status": last_status or "stopped",
        "attempts": attempts, "successes": successes,
        "degraded": degraded, "failures": failures,
        "bars_appended": bars_appended,
        "interval_seconds": interval_seconds,
        "max_backoff_seconds": max_backoff_seconds,
        "delays_seconds": list(delays),
        "last_error": last_error,
        **_LABELS,
        "live_execution": False,
        "broker_order_submitted": False,
    }
