"""Small durable SQLite store for normalized, point-in-time research observations.

Raw vendor payloads should be retained separately in immutable object storage in a
production deployment. This store is a local integration baseline, not a data lake.
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


# One observation is a normalized research record, not a blob store:
# raw vendor payloads belong in immutable object storage (module
# docstring).  Cap the encoded payload so a single write cannot bloat
# the immutable table without bound.
MAX_PAYLOAD_BYTES = 256 * 1024


def _utc_timestamp(value: str) -> str:
    if not isinstance(value, str) or not value.strip() \
            or value != value.strip() or any(
                ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("timestamp must be ISO-8601 with timezone")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("timestamp must include timezone")
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError) as exc:
        raise ValueError("timestamp must be ISO-8601 with timezone") from exc


def _identity(value: object, field: str, limit: int) -> str:
    """Canonical store identity: writes strip, so reads must strip too,
    and control characters are provenance/log injection, not identity."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be non-empty strings")
    canonical = value.strip()
    if not canonical or len(canonical) > limit or any(
            ord(c) < 32 or ord(c) == 127 for c in canonical):
        raise ValueError(f"{field} must be non-empty strings")
    return canonical


def _limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 1 <= value <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    return value


def _validate_payload(value: object, depth: int = 0) -> None:
    """Strict JSON object: non-string keys silently collide in
    json.dumps ({1: 'a', True: 'b'} loses a field), and non-JSON values
    must be a clean ValueError, not a TypeError leak."""
    if depth > 64:
        raise ValueError("payload nesting too deep")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("payload keys must be strings")
            _validate_payload(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_payload(item, depth + 1)
    elif value is None or isinstance(value, (str, bool, int)):
        return
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("payload numbers must be finite")
    else:
        raise ValueError("payload must contain only JSON values")


class ResearchStore:
    def __init__(self, database_path: str | None = None):
        if database_path is None:
            database_path = os.getenv(
                "OSIRIS_DB_PATH", "data/osiris_research.sqlite3")
        if isinstance(database_path, os.PathLike):
            database_path = os.fspath(database_path)
        # An explicitly empty path (or empty OSIRIS_DB_PATH) must not
        # silently fall back to a default/ephemeral database the caller
        # never chose; immutable observations would land elsewhere.
        if not isinstance(database_path, str) or not database_path.strip() \
                or "\x00" in database_path:
            raise ValueError("database_path must be a non-empty path")
        self.database_path = database_path
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Own one write transaction, including rollback and connection cleanup.

        Callers may insert related records using this connection before the
        context commits. Helpers receiving the connection must not commit it.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dataset TEXT NOT NULL,
                    record_key TEXT NOT NULL,
                    source TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    available_at TEXT NOT NULL,
                    ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    payload_json TEXT NOT NULL,
                    UNIQUE(dataset, source, record_key)
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_observations_dataset_time
                ON observations(dataset, available_at, event_time)
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS observations_no_update
                BEFORE UPDATE ON observations
                BEGIN
                    SELECT RAISE(ABORT, 'observations are immutable; append a new record_key for corrections');
                END
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS observations_no_delete
                BEFORE DELETE ON observations
                BEGIN
                    SELECT RAISE(ABORT, 'observations are immutable; deletion is disabled');
                END
            """)

    def put(self, *, dataset: str, record_key: str, source: str,
            event_time: str, available_at: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.transaction() as connection:
            return self._put_in_transaction(
                connection, dataset=dataset, record_key=record_key, source=source,
                event_time=event_time, available_at=available_at, payload=payload,
            )

    def _put_in_transaction(
        self, connection: sqlite3.Connection, *, dataset: str, record_key: str,
        source: str, event_time: str, available_at: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate and insert using a caller-owned transaction without committing."""
        dataset = _identity(dataset, "dataset", 100)
        record_key = _identity(record_key, "record_key", 200)
        source = _identity(source, "source", 200)
        event_time = _utc_timestamp(event_time)
        available_at = _utc_timestamp(available_at)
        if datetime.fromisoformat(available_at) < datetime.fromisoformat(event_time):
            raise ValueError("available_at cannot precede event_time")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        _validate_payload(payload)
        try:
            encoded = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("payload must be a JSON object") from exc
        if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("payload exceeds size limit")
        try:
            connection.execute("""
                INSERT INTO observations
                    (dataset, record_key, source, event_time, available_at, payload_json)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (dataset, record_key, source, event_time, available_at, encoded))
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                "duplicate observation key; records are immutable, use a new record_key for a correction"
            ) from exc
        row = connection.execute("""
            SELECT id, dataset, record_key, source, event_time, available_at,
                   ingested_at, payload_json
            FROM observations WHERE dataset=? AND source=? AND record_key=?
        """, (dataset, source, record_key)).fetchone()
        return self._serialize(row)

    @staticmethod
    def _serialize(row: sqlite3.Row) -> dict[str, Any]:
        stored = row["payload_json"]
        # A corrupt/foreign row must not make reads parse an unbounded
        # blob: writes cap payloads, so anything larger is corrupt.
        if not isinstance(stored, str) \
                or len(stored.encode("utf-8")) > MAX_PAYLOAD_BYTES:
            raise ValueError("stored observation payload is corrupt")
        try:
            payload = json.loads(stored)
        except (TypeError, ValueError) as exc:
            raise ValueError("stored observation payload is corrupt") from exc
        if not isinstance(payload, dict):
            raise ValueError("stored observation payload is corrupt")
        _validate_payload(payload)
        return {
            "id": row["id"], "dataset": row["dataset"], "record_key": row["record_key"],
            "source": row["source"], "event_time": row["event_time"],
            "available_at": row["available_at"], "ingested_at": row["ingested_at"],
            "payload": payload,
        }

    def list(self, dataset: str, limit: int = 100) -> list[dict[str, Any]]:
        dataset = _identity(dataset, "dataset", 100)
        limit = _limit(limit)
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT id, dataset, record_key, source, event_time, available_at,
                       ingested_at, payload_json
                FROM observations WHERE dataset=?
                ORDER BY available_at DESC, id DESC LIMIT ?
            """, (dataset, limit)).fetchall()
        return [self._serialize(row) for row in rows]

    def get(self, dataset: str, source: str, record_key: str) -> dict[str, Any] | None:
        """Return one exact immutable record without scanning the dataset."""
        dataset = _identity(dataset, "dataset", 100)
        source = _identity(source, "source", 200)
        record_key = _identity(record_key, "record_key", 200)
        with self._connect() as connection:
            row = connection.execute("""
                SELECT id, dataset, record_key, source, event_time, available_at,
                       ingested_at, payload_json
                FROM observations WHERE dataset=? AND source=? AND record_key=?
            """, (dataset, source, record_key)).fetchone()
        return None if row is None else self._serialize(row)

    def list_as_of(self, dataset: str, as_of: str, limit: int = 100) -> list[dict[str, Any]]:
        dataset = _identity(dataset, "dataset", 100)
        limit = _limit(limit)
        cutoff = _utc_timestamp(as_of)
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT id, dataset, record_key, source, event_time, available_at,
                       ingested_at, payload_json
                FROM observations
                WHERE dataset=? AND event_time<=? AND available_at<=?
                ORDER BY event_time DESC, available_at DESC, id DESC LIMIT ?
            """, (dataset, cutoff, cutoff, limit)).fetchall()
        return [self._serialize(row) for row in rows]

    def probe(self) -> bool:
        """True only if the database answers and the schema is present.

        Read-only: never creates the file or tables as a side effect of a
        health check (a missing file is a failed probe, not a fresh store).
        """
        if self.database_path != ":memory:" and not Path(
                self.database_path).is_file():
            return False
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='observations'"
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False
