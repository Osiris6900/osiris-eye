"""System 28: Feature Store & Lineage -- online store (dedicated module).

Bitemporal, point-in-time-safe feature store:
- every value carries ``event_time_ms`` (when it was true) and
  ``ingestion_time_ms`` (when the store learned it); a point-in-time
  read at ``as_of_ms`` only sees rows with both timestamps <= as_of,
  so late-arriving / backfilled data cannot leak into a historical
  training row;
- feature definitions (entity type, TTL / max staleness, owner,
  source) are registered before writes; unknown features fail closed;
- online read returns the latest materialized value per entity with
  staleness honestly reported; missing/stale can fail closed;
- event-time as-of joins for training sets;
- optional SQLite durability (single-node; not a distributed online
  serving claim) and per-row lineage (source, version, content hash).
  Definitions persist alongside rows and every stored row's content
  hash is re-verified on load, so a tampered database fails closed at
  open instead of serving edited values under the original hash. A
  conflicting re-write of the same (entity, feature, event_time,
  ingestion_time) instant is refused; an identical one is idempotent.

Paper/research only.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from typing import Any

from ._systems_a_common import PAPER_ONLY, finite, integer, name


MAX_ROWS = 1_000_000
_ROW_KEYS = ("entity", "feature", "value", "event_time_ms",
             "ingestion_time_ms", "source", "version")


def _row_hash(row: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(
        {k: row[k] for k in _ROW_KEYS}, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


class OnlineFeatureStore:
    def __init__(self, db_path: str | None = None) -> None:
        self._lock = threading.Lock()
        self._definitions: dict[str, dict[str, Any]] = {}
        self._rows: list[dict[str, Any]] = []
        self._index: dict[tuple, dict[str, Any]] = {}
        self._db_path = db_path
        if db_path:
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS feature_rows ("
                    "entity TEXT, feature TEXT, value REAL, event_time_ms INTEGER,"
                    " ingestion_time_ms INTEGER, source TEXT, version INTEGER,"
                    " content_hash TEXT)")
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS feature_definitions ("
                    "feature TEXT PRIMARY KEY, definition_json TEXT)")
                for feature, blob in conn.execute(
                        "SELECT feature, definition_json"
                        " FROM feature_definitions"):
                    try:
                        definition = json.loads(blob)
                    except (TypeError, ValueError) as exc:
                        raise ValueError(
                            f"stored definition for {feature!r} is corrupt") from exc
                    if not isinstance(definition, dict) \
                            or definition.get("feature") != feature:
                        raise ValueError(
                            f"stored definition for {feature!r} is corrupt")
                    # Re-validate through the same rules as registration.
                    self._definitions[feature] = {
                        "feature": name(definition.get("feature"), "feature"),
                        "entity_type": name(definition.get("entity_type"),
                                            "entity_type"),
                        "max_staleness_ms": None
                        if definition.get("max_staleness_ms") is None else
                        integer(definition["max_staleness_ms"],
                                "max_staleness_ms", minimum=0),
                        "source": name(definition.get("source"), "source"),
                        "version": integer(definition.get("version"),
                                           "version", minimum=1),
                    }
                seen: dict[tuple, dict[str, Any]] = {}
                for raw in conn.execute(
                        "SELECT entity, feature, value, event_time_ms,"
                        " ingestion_time_ms, source, version, content_hash"
                        " FROM feature_rows"):
                    row = dict(zip(_ROW_KEYS + ("content_hash",), raw))
                    row["entity"] = name(row["entity"], "entity")
                    row["feature"] = name(row["feature"], "feature")
                    row["value"] = finite(row["value"], "value")
                    row["event_time_ms"] = integer(
                        row["event_time_ms"], "event_time_ms", minimum=0)
                    row["ingestion_time_ms"] = integer(
                        row["ingestion_time_ms"], "ingestion_time_ms",
                        minimum=0)
                    if row["ingestion_time_ms"] < row["event_time_ms"]:
                        raise ValueError("stored row ingestion precedes event")
                    row["source"] = name(row["source"], "source")
                    row["version"] = integer(row["version"], "version",
                                             minimum=1)
                    if row["content_hash"] != _row_hash(row):
                        raise ValueError(
                            "stored feature row failed content-hash "
                            "verification (tampered database fails closed)")
                    key = (row["entity"], row["feature"],
                           row["event_time_ms"], row["ingestion_time_ms"])
                    prior = seen.get(key)
                    if prior is not None:
                        if prior != row:
                            raise ValueError(
                                "stored feature rows conflict at the same "
                                "event/ingestion instant")
                        continue
                    seen[key] = row
                    self._rows.append(row)
                    self._index[key] = row
                if len(self._rows) > MAX_ROWS:
                    raise ValueError(f"feature store exceeds {MAX_ROWS} rows")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)  # type: ignore[arg-type]

    def register_feature(self, feature: Any, *, entity_type: Any = "instrument",
                         max_staleness_ms: Any = None, source: Any = "caller",
                         version: Any = 1) -> dict[str, Any]:
        fname = name(feature, "feature")
        definition = {
            "feature": fname,
            "entity_type": name(entity_type, "entity_type"),
            "max_staleness_ms": None if max_staleness_ms is None else
            integer(max_staleness_ms, "max_staleness_ms", minimum=0),
            "source": name(source, "source"),
            "version": integer(version, "version", minimum=1),
        }
        with self._lock:
            existing = self._definitions.get(fname)
            if existing and existing != definition:
                raise ValueError(
                    f"feature {fname!r} already registered differently")
            if existing is None and self._db_path:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT INTO feature_definitions VALUES (?,?)",
                        (fname, json.dumps(definition, sort_keys=True)))
            self._definitions[fname] = definition
        return dict(definition)

    def put(self, entity: Any, feature: Any, value: Any, *,
            event_time_ms: Any, ingestion_time_ms: Any,
            source: Any = None) -> dict[str, Any]:
        fname = name(feature, "feature")
        if fname not in self._definitions:
            raise ValueError(f"unregistered feature {fname!r}; register it first")
        definition = self._definitions[fname]
        event_ms = integer(event_time_ms, "event_time_ms", minimum=0)
        ingest_ms = integer(ingestion_time_ms, "ingestion_time_ms", minimum=0)
        if ingest_ms < event_ms:
            raise ValueError("ingestion_time_ms must be >= event_time_ms")
        row = {
            "entity": name(entity, "entity"), "feature": fname,
            "value": finite(value, "value"),
            "event_time_ms": event_ms, "ingestion_time_ms": ingest_ms,
            "source": name(source, "source") if source is not None else definition["source"],
            "version": definition["version"],
        }
        row["content_hash"] = _row_hash(row)
        with self._lock:
            key = (row["entity"], row["feature"], row["event_time_ms"],
                   row["ingestion_time_ms"])
            prior = self._index.get(key)
            if prior is not None:
                if prior == row:
                    return dict(prior)  # identical rewrite: idempotent
                raise ValueError(
                    "conflicting feature value at the same "
                    "event/ingestion instant (immutable rows)")
            if len(self._rows) >= MAX_ROWS:
                raise ValueError(f"feature store exceeds {MAX_ROWS} rows")
            # Persist before the in-memory append: a failed write must
            # not leave a row that vanishes on reopen.
            if self._db_path:
                with self._connect() as conn:
                    conn.execute(
                        "INSERT INTO feature_rows VALUES (?,?,?,?,?,?,?,?)",
                        (row["entity"], row["feature"], row["value"],
                         row["event_time_ms"], row["ingestion_time_ms"],
                         row["source"], row["version"], row["content_hash"]))
            self._rows.append(row)
            self._index[key] = row
        return dict(row)

    def get_point_in_time(self, entity: Any, features: Any, *, as_of_ms: Any,
                          fail_on_missing: bool = False) -> dict[str, Any]:
        ent = name(entity, "entity")
        as_of = integer(as_of_ms, "as_of_ms", minimum=0)
        if not isinstance(features, (list, tuple)) or not features:
            raise ValueError("features must be a non-empty list")
        if not isinstance(fail_on_missing, bool):
            raise ValueError("fail_on_missing must be a boolean")
        wanted = [name(f, "feature") for f in features]
        if len(set(wanted)) != len(wanted):
            raise ValueError("features must not contain duplicates")
        with self._lock:
            definitions = {k: dict(v) for k, v in self._definitions.items()}
            rows_snapshot = list(self._rows)
        unknown = [f for f in wanted if f not in definitions]
        if unknown:
            raise ValueError(f"unregistered features: {unknown}")
        values: dict[str, Any] = {}
        for fname in wanted:
            candidates = [
                r for r in rows_snapshot
                if r["entity"] == ent and r["feature"] == fname
                and r["event_time_ms"] <= as_of and r["ingestion_time_ms"] <= as_of
            ]
            if not candidates:
                if fail_on_missing:
                    raise ValueError(f"no point-in-time value for {ent}/{fname}")
                values[fname] = {"value": None, "missing": True, "stale": None,
                                 "event_time_ms": None, "age_ms": None}
                continue
            latest = max(candidates,
                         key=lambda r: (r["event_time_ms"], r["ingestion_time_ms"]))
            age = as_of - latest["event_time_ms"]
            ttl = definitions[fname]["max_staleness_ms"]
            stale = None if ttl is None else age > ttl
            if fail_on_missing and stale:
                raise ValueError(f"stale point-in-time value for {ent}/{fname}")
            values[fname] = {
                "value": latest["value"], "missing": False, "stale": stale,
                "event_time_ms": latest["event_time_ms"],
                "ingestion_time_ms": latest["ingestion_time_ms"],
                "age_ms": age, "source": latest["source"],
                "version": latest["version"],
                "content_hash": latest["content_hash"],
            }
        return {"system": 28, **PAPER_ONLY, "entity": ent, "as_of_ms": as_of,
                "values": values, "point_in_time_safe": True,
                "leakage_guard": "event_time_and_ingestion_time_both_lte_as_of"}

    def online_latest(self, entity: Any, features: Any, *,
                      now_ms: Any,
                      fail_on_missing: bool = False) -> dict[str, Any]:
        """Online serving read = point-in-time read at ``now_ms``.

        ``fail_on_missing`` must reach the point-in-time read: previously
        the online path silently dropped it, so a caller asking to fail
        closed on missing/stale values got a missing value instead.
        """
        result = self.get_point_in_time(
            entity, features, as_of_ms=now_ms,
            fail_on_missing=fail_on_missing)
        result["serving_mode"] = "online_latest_single_node"
        return result

    def event_time_join(self, events: Any, features: Any, *,
                        fail_on_missing: bool = False) -> dict[str, Any]:
        if not isinstance(events, (list, tuple)) or not events:
            raise ValueError("events must be a non-empty list")
        if len(events) > 10_000:
            raise ValueError("at most 10000 events per join")
        joined = []
        for i, event in enumerate(events):
            if not isinstance(event, dict):
                raise ValueError(f"events[{i}] must be an object")
            extra = set(event) - {"entity", "event_time_ms", "label"}
            if extra:
                raise ValueError(f"events[{i}] unknown fields: {sorted(extra)}")
            row = self.get_point_in_time(
                event.get("entity"), features,
                as_of_ms=event.get("event_time_ms"),
                fail_on_missing=fail_on_missing)
            joined.append({"entity": row["entity"], "event_time_ms": row["as_of_ms"],
                           "label": event.get("label"), "values": row["values"]})
        return {"system": 28, **PAPER_ONLY, "rows": joined,
                "point_in_time_safe": True, "join": "event_time_as_of"}


def evaluate_feature_store(payload: Any) -> dict[str, Any]:
    """Stateless HTTP evaluation: definitions + rows + join in one call."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {"definitions", "rows", "features", "events",
                              "entity", "as_of_ms", "fail_on_missing"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    if "fail_on_missing" in payload \
            and not isinstance(payload["fail_on_missing"], bool):
        raise ValueError("fail_on_missing must be a boolean")
    store = OnlineFeatureStore()
    definitions = payload.get("definitions")
    if not isinstance(definitions, (list, tuple)) or not definitions \
            or len(definitions) > 1000:
        raise ValueError("definitions must be a list of 1..1000 objects")
    for definition in definitions:
        if not isinstance(definition, dict):
            raise ValueError("each definition must be an object")
        extra = set(definition) - {"feature", "entity_type",
                                   "max_staleness_ms", "source", "version"}
        if extra:
            raise ValueError(f"unknown definition fields: {sorted(extra)}")
        store.register_feature(
            definition.get("feature"),
            entity_type=definition.get("entity_type", "instrument"),
            max_staleness_ms=definition.get("max_staleness_ms"),
            source=definition.get("source", "caller"),
            version=definition.get("version", 1))
    rows = payload.get("rows")
    if rows is None:
        rows = []
    if not isinstance(rows, (list, tuple)) or len(rows) > 10_000:
        raise ValueError("rows must be a list of at most 10000 objects")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("each row must be an object")
        extra = set(row) - {"entity", "feature", "value", "event_time_ms",
                            "ingestion_time_ms", "source"}
        if extra:
            raise ValueError(f"unknown row fields: {sorted(extra)}")
        store.put(row.get("entity"), row.get("feature"), row.get("value"),
                  event_time_ms=row.get("event_time_ms"),
                  ingestion_time_ms=row.get("ingestion_time_ms"),
                  source=row.get("source"))
    features = payload.get("features")
    if payload.get("events") is not None:
        return store.event_time_join(
            payload["events"], features,
            fail_on_missing=payload.get("fail_on_missing", False))
    return store.online_latest(
        payload.get("entity"), features, now_ms=payload.get("as_of_ms"),
        fail_on_missing=payload.get("fail_on_missing", False))
