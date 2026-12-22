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
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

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


def read_archive(path: Path) -> list[dict]:
    """Read and verify the whole chain; fail closed on any tampering."""
    if path.is_symlink():
        raise ValueError("keyless_archive_symlink_refused")
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("invalid_keyless_archive_file")
    records, previous = [], GENESIS_HASH
    for line in path.read_bytes().splitlines():
        if not line:
            continue
        if len(line) > MAX_RECORD_BYTES:
            raise ValueError("keyless_archive_record_too_large")
        try:
            record = json.loads(line)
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


def archive_summary(*, path: Path | None = None) -> dict:
    """Dashboard projection of the verified local archive; never fabricates."""
    target = archive_path() if path is None else Path(path)
    records = read_archive(target)
    series: dict[str, dict] = {}
    for record in records:
        bar = record["bar"]
        key = f"{record['provider']}:{bar['symbol']}"
        entry = series.setdefault(key, {
            "provider": record["provider"], "symbol": bar["symbol"], "bars": 0,
            "latest_event_time": None, "latest_close": None,
        })
        entry["bars"] += 1
        if entry["latest_event_time"] is None or bar["event_time"] > entry["latest_event_time"]:
            entry["latest_event_time"] = bar["event_time"]
            entry["latest_close"] = bar["close"]
    return {
        "schema": SUMMARY_SCHEMA,
        "available": bool(records),
        "chain_verified": True,
        "records": len(records),
        "archive_head_hash": records[-1]["record_hash"] if records else None,
        "series": [series[key] for key in sorted(series)],
        **_LABELS,
        "live_execution": False,
    }
