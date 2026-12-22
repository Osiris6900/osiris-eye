"""System 38: dedicated bitemporal point-in-time (PIT) data store.

Append-only store keyed by (dataset, entity, event_time) with three
distinct clocks per record:

* ``event_time``   -- when the fact is about;
* ``available_at`` -- when the source says the fact became available;
* ``ingested_at``  -- when this store actually learned it.

An as-of query at knowledge time ``known_at`` only returns a revision
whose ``available_at`` *and* ``ingested_at`` are both <= ``known_at``,
so a backfilled record can never leak into a historical view that
predates its ingestion (the classic lookahead-via-backfill bug).
Restatements are new revisions; nothing is ever updated or deleted.
Every record is hash-chained to its predecessor so tampering with a
stored payload, clock, or revision is detectable via ``verify_chain``.

Backfill detection flags, per record: ``late_ingestion`` (ingested
long after availability), ``behind_watermark`` (available before the
dataset watermark already established by earlier records), and
``restatement`` (a later revision of an existing event).  Flags are
reported, never silently dropped: the caller decides policy.

Storage is SQLite (a file path, or in-memory by default).  This store
fetches nothing, verifies no vendor licence, and authorizes no live
trading: ``live_trading_authorized`` is always False.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 38
DEFAULT_LATE_INGESTION = timedelta(days=1)
_MAX_RECORDS_PER_EVAL = 1000


class PitRejected(ValueError):
    """Record or query cannot be admitted to the PIT store."""


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, allow_nan=False, sort_keys=True,
                          separators=(",", ":")).encode()
    except (TypeError, ValueError) as exc:
        raise PitRejected("payload_not_canonical") from exc


def _label(value: object, field: str, *, limit: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > limit or "\n" in value or "\r" in value:
        raise PitRejected(f"invalid_{field}")
    return value.strip()


def _instant(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PitRejected(f"invalid_{field}") from exc
    else:
        raise PitRejected(f"invalid_{field}")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PitRejected(f"invalid_{field}")
    return parsed.astimezone(timezone.utc)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS pit_records (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset TEXT NOT NULL,
    entity TEXT NOT NULL,
    source TEXT NOT NULL,
    event_time TEXT NOT NULL,
    available_at TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    backfill_flags TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    UNIQUE(dataset, entity, event_time, revision)
);
CREATE INDEX IF NOT EXISTS pit_lookup
    ON pit_records(dataset, entity, event_time, revision);
"""


class PitStore:
    """Append-only bitemporal store with backfill detection."""

    def __init__(self, db_path: str | None = None, *,
                 late_ingestion_threshold: timedelta = DEFAULT_LATE_INGESTION):
        if not isinstance(late_ingestion_threshold, timedelta) \
                or late_ingestion_threshold < timedelta(0):
            raise PitRejected("invalid_late_ingestion_threshold")
        self._threshold = late_ingestion_threshold
        self._lock = threading.Lock()
        self._db = sqlite3.connect(db_path or ":memory:",
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._db.commit()

    # -- writes ---------------------------------------------------------
    def append(self, record: Mapping[str, Any], *,
               ingested_at: datetime | str) -> dict[str, Any]:
        """Append one record; reject whole on any invalid field.

        ``record``: {dataset, entity, source, event_time, available_at,
        payload(dict)}.  Clocks must satisfy
        event_time <= available_at <= ingested_at.
        """
        if not isinstance(record, Mapping) or set(record) != {
                "dataset", "entity", "source", "event_time",
                "available_at", "payload"}:
            raise PitRejected("invalid_record_shape")
        dataset = _label(record["dataset"], "dataset")
        entity = _label(record["entity"], "entity")
        source = _label(record["source"], "source")
        event = _instant(record["event_time"], "event_time")
        available = _instant(record["available_at"], "available_at")
        ingested = _instant(ingested_at, "ingested_at")
        if event > available or available > ingested:
            raise PitRejected("point_in_time_order_violated")
        payload = record["payload"]
        if not isinstance(payload, dict) or not payload:
            raise PitRejected("invalid_payload")
        payload_json = _canonical(payload).decode()
        payload_sha = hashlib.sha256(payload_json.encode()).hexdigest()

        with self._lock:
            revision = self._db.execute(
                "SELECT COUNT(*) FROM pit_records WHERE dataset=? AND "
                "entity=? AND event_time=?",
                (dataset, entity, event.isoformat())).fetchone()[0] + 1
            watermark_row = self._db.execute(
                "SELECT MAX(available_at) FROM pit_records WHERE dataset=?",
                (dataset,)).fetchone()[0]
            flags: list[str] = []
            if ingested - available > self._threshold:
                flags.append("late_ingestion")
            if watermark_row is not None and \
                    available < _instant(watermark_row, "watermark"):
                flags.append("behind_watermark")
            if revision > 1:
                flags.append("restatement")
            prev = self._db.execute(
                "SELECT record_hash FROM pit_records ORDER BY seq DESC "
                "LIMIT 1").fetchone()
            prev_hash = prev[0] if prev else "0" * 64
            body = {
                "dataset": dataset, "entity": entity, "source": source,
                "event_time": event.isoformat(),
                "available_at": available.isoformat(),
                "ingested_at": ingested.isoformat(),
                "revision": revision, "payload_sha256": payload_sha,
                "backfill_flags": flags, "prev_hash": prev_hash,
            }
            record_hash = hashlib.sha256(_canonical(body)).hexdigest()
            cursor = self._db.execute(
                "INSERT INTO pit_records (dataset, entity, source, "
                "event_time, available_at, ingested_at, revision, "
                "payload_json, payload_sha256, backfill_flags, prev_hash, "
                "record_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (dataset, entity, source, event.isoformat(),
                 available.isoformat(), ingested.isoformat(), revision,
                 payload_json, payload_sha, json.dumps(flags), prev_hash,
                 record_hash))
            self._db.commit()
            seq = cursor.lastrowid
        return {**body, "seq": seq, "payload": json.loads(payload_json),
                "is_backfill": bool(flags), "record_hash": record_hash,
                "system": SYSTEM_ID, "paper_only": True,
                "live_trading_authorized": False}

    # -- reads ----------------------------------------------------------
    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        flags = json.loads(row["backfill_flags"])
        return {
            "seq": row["seq"], "dataset": row["dataset"],
            "entity": row["entity"], "source": row["source"],
            "event_time": row["event_time"],
            "available_at": row["available_at"],
            "ingested_at": row["ingested_at"],
            "revision": row["revision"],
            "payload": json.loads(row["payload_json"]),
            "payload_sha256": row["payload_sha256"],
            "backfill_flags": flags, "is_backfill": bool(flags),
            "prev_hash": row["prev_hash"],
            "record_hash": row["record_hash"],
        }

    def as_of(self, dataset: str, entity: str, *,
              known_at: datetime | str,
              event_time: datetime | str | None = None
              ) -> dict[str, Any] | None:
        """Latest revision knowable at ``known_at`` (both clocks), or None.

        With ``event_time`` omitted, returns the record with the greatest
        event_time knowable at ``known_at`` (ties: highest revision).
        """
        dataset = _label(dataset, "dataset")
        entity = _label(entity, "entity")
        known = _instant(known_at, "known_at").isoformat()
        sql = ("SELECT * FROM pit_records WHERE dataset=? AND entity=? "
               "AND available_at<=? AND ingested_at<=?")
        params: list[Any] = [dataset, entity, known, known]
        if event_time is not None:
            sql += " AND event_time=?"
            params.append(_instant(event_time, "event_time").isoformat())
        sql += " ORDER BY event_time DESC, revision DESC LIMIT 1"
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
        return self._row(row) if row else None

    def history(self, dataset: str, entity: str, *,
                event_time: datetime | str) -> list[dict[str, Any]]:
        """All revisions of one event, oldest first (audit view)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM pit_records WHERE dataset=? AND entity=? "
                "AND event_time=? ORDER BY revision",
                (_label(dataset, "dataset"), _label(entity, "entity"),
                 _instant(event_time, "event_time").isoformat())).fetchall()
        return [self._row(r) for r in rows]

    def watermark(self, dataset: str) -> str | None:
        """Greatest available_at ingested for the dataset, or None."""
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(available_at) FROM pit_records WHERE dataset=?",
                (_label(dataset, "dataset"),)).fetchone()
        return row[0]

    def backfill_report(self, dataset: str | None = None) -> dict[str, Any]:
        """Count and list flagged records; backfills are surfaced, not hidden."""
        sql = "SELECT * FROM pit_records"
        params: list[Any] = []
        if dataset is not None:
            sql += " WHERE dataset=?"
            params.append(_label(dataset, "dataset"))
        sql += " ORDER BY seq"
        with self._lock:
            rows = [self._row(r) for r in self._db.execute(sql, params)]
        flagged = [r for r in rows if r["is_backfill"]]
        by_flag: dict[str, int] = {}
        for row in flagged:
            for flag in row["backfill_flags"]:
                by_flag[flag] = by_flag.get(flag, 0) + 1
        return {"system": SYSTEM_ID, "records": len(rows),
                "backfilled_records": len(flagged), "by_flag": by_flag,
                "flagged": flagged, "paper_only": True,
                "live_trading_authorized": False}

    def verify_chain(self) -> dict[str, Any]:
        """Recompute every record hash and chain link; fail on first break."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM pit_records ORDER BY seq").fetchall()
        prev_hash = "0" * 64
        for row in rows:
            payload_sha = hashlib.sha256(
                row["payload_json"].encode()).hexdigest()
            body = {
                "dataset": row["dataset"], "entity": row["entity"],
                "source": row["source"], "event_time": row["event_time"],
                "available_at": row["available_at"],
                "ingested_at": row["ingested_at"],
                "revision": row["revision"], "payload_sha256": payload_sha,
                "backfill_flags": json.loads(row["backfill_flags"]),
                "prev_hash": row["prev_hash"],
            }
            expected = hashlib.sha256(_canonical(body)).hexdigest()
            if row["prev_hash"] != prev_hash \
                    or payload_sha != row["payload_sha256"] \
                    or expected != row["record_hash"]:
                return {"system": SYSTEM_ID, "pass": False,
                        "broken_at_seq": row["seq"],
                        "records_checked": len(rows), "paper_only": True,
                        "live_trading_authorized": False}
            prev_hash = row["record_hash"]
        return {"system": SYSTEM_ID, "pass": True, "broken_at_seq": None,
                "records_checked": len(rows), "head_hash": prev_hash,
                "paper_only": True, "live_trading_authorized": False}


def evaluate_pit_store(records: Any, queries: Any = None) -> dict[str, Any]:
    """Stateless endpoint evaluation over an ephemeral in-memory store.

    ``records``: [{record fields..., ingested_at}]; ``queries``:
    [{dataset, entity, known_at, event_time?}].  Any invalid record
    rejects the whole evaluation (fail closed, no partial admission).
    """
    if not isinstance(records, list) or not records:
        raise PitRejected("records_required")
    if len(records) > _MAX_RECORDS_PER_EVAL:
        raise PitRejected("too_many_records")
    if queries is None:
        queries = []
    if not isinstance(queries, list) or len(queries) > _MAX_RECORDS_PER_EVAL:
        raise PitRejected("invalid_queries")
    store = PitStore()
    admitted = []
    for entry in records:
        if not isinstance(entry, Mapping) or "ingested_at" not in entry:
            raise PitRejected("invalid_record_shape")
        admitted.append(store.append(
            {k: v for k, v in entry.items() if k != "ingested_at"},
            ingested_at=entry["ingested_at"]))
    answers = []
    for query in queries:
        if not isinstance(query, Mapping) or not {
                "dataset", "entity", "known_at"} <= set(query) \
                or set(query) - {"dataset", "entity", "known_at",
                                 "event_time"}:
            raise PitRejected("invalid_query_shape")
        answers.append(store.as_of(
            query["dataset"], query["entity"], known_at=query["known_at"],
            event_time=query.get("event_time")))
    report = store.backfill_report()
    return {"system": SYSTEM_ID, "primitive": "pit_store",
            "admitted": len(admitted), "records": admitted,
            "as_of_answers": answers,
            "backfilled_records": report["backfilled_records"],
            "by_flag": report["by_flag"],
            "chain": store.verify_chain(),
            "vendor_rights_verified": False,
            "mode": "paper_only", "execution_enabled": False,
            "live_trading_authorized": False}
