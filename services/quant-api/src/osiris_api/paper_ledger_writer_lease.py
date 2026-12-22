"""Single-writer authority for the paper ledger: lease + fencing token.

The legacy paper ledger relied on a process-local ``threading.Lock`` plus
SQLite ``BEGIN IMMEDIATE``: two *processes* could interleave writes, and a
crashed/restarted writer had no way to know it had been superseded. This
module adds the missing authority row in the ledger database itself:

- Exactly one live writer: ``acquire`` runs in ``BEGIN IMMEDIATE``; while a
  lease is unexpired every other acquirer is refused
  (``paper_ledger_writer_lease_held``), so concurrent writers have exactly
  one winner.
- Fencing token: every takeover increments a monotonic token. A writer
  must present its token inside its write transaction
  (:func:`assert_fencing_token`); a stale writer whose lease expired and
  was taken over is rejected (``paper_ledger_stale_writer_fenced``) even
  if it still believes it owns the ledger.
- Crash recovery: a dead writer never releases; its lease expires after
  the TTL and the next acquirer takes over with a higher token. No manual
  lock-file deletion, no silent dual-writer window.
- Restore interlock: :func:`assert_no_live_writer_for_restore` refuses a
  restore while a writer lease is live. It complements, and does not
  replace, the duplicate/stale restore guards in
  ``scripts/encrypted_backup.py``.

Paper-only: this guards synthetic accounting, never live trading.
"""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TTL_SECONDS = 30.0
_TABLE = "paper_ledger_writer_lease"


@dataclass(frozen=True)
class WriterLease:
    owner_id: str
    fencing_token: int
    expires_at: float


def _ttl(ttl_seconds: float | None) -> float:
    if ttl_seconds is None:
        raw = os.getenv("OSIRIS_PAPER_LEDGER_LEASE_TTL_SECONDS", "").strip()
        ttl_seconds = float(raw) if raw else DEFAULT_TTL_SECONDS
    if not 0.05 <= ttl_seconds <= 3600:
        raise ValueError("invalid_writer_lease_ttl")
    return ttl_seconds


def _connect(db_path: str) -> sqlite3.Connection:
    if db_path == ":memory:":
        raise ValueError("paper_ledger_writer_lease_requires_durable_file")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS {_TABLE} (
            id INTEGER PRIMARY KEY CHECK(id=1),
            owner_id TEXT NOT NULL,
            fencing_token INTEGER NOT NULL,
            expires_at REAL NOT NULL)"""
    )
    return conn


def acquire_writer_lease(
    db_path: str,
    *,
    owner_id: str | None = None,
    ttl_seconds: float | None = None,
    now: float | None = None,
) -> WriterLease:
    """Take the single-writer lease or raise; exactly one winner."""
    owner = owner_id or f"{os.getpid()}-{uuid.uuid4().hex}"
    if not isinstance(owner, str) or not 1 <= len(owner.strip()) <= 128:
        raise ValueError("invalid_writer_owner_id")
    ttl = _ttl(ttl_seconds)
    now = time.time() if now is None else now
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT * FROM {_TABLE} WHERE id=1").fetchone()
        if row is not None and row["expires_at"] > now and row["owner_id"] != owner:
            conn.execute("ROLLBACK")
            raise ValueError("paper_ledger_writer_lease_held")
        # New lease, renewal by same owner, or takeover of an expired
        # (crashed) writer: token only ever moves forward.
        token = 1 if row is None else int(row["fencing_token"]) + (
            0 if row["owner_id"] == owner and row["expires_at"] > now else 1
        )
        expires = now + ttl
        conn.execute(
            f"""INSERT INTO {_TABLE}(id, owner_id, fencing_token, expires_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET owner_id=excluded.owner_id,
                    fencing_token=excluded.fencing_token,
                    expires_at=excluded.expires_at""",
            (owner, token, expires),
        )
        conn.execute("COMMIT")
        return WriterLease(owner_id=owner, fencing_token=token, expires_at=expires)
    finally:
        conn.close()


def renew_writer_lease(
    db_path: str, lease: WriterLease, *, ttl_seconds: float | None = None,
    now: float | None = None,
) -> WriterLease:
    now = time.time() if now is None else now
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(f"SELECT * FROM {_TABLE} WHERE id=1").fetchone()
        if (
            row is None
            or row["owner_id"] != lease.owner_id
            or int(row["fencing_token"]) != lease.fencing_token
            or row["expires_at"] <= now
        ):
            conn.execute("ROLLBACK")
            raise ValueError("paper_ledger_stale_writer_fenced")
        expires = now + _ttl(ttl_seconds)
        conn.execute(
            f"UPDATE {_TABLE} SET expires_at=? WHERE id=1", (expires,))
        conn.execute("COMMIT")
        return WriterLease(lease.owner_id, lease.fencing_token, expires)
    finally:
        conn.close()


def release_writer_lease(db_path: str, lease: WriterLease) -> bool:
    """Release only our own lease; a stale owner cannot evict the winner."""
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            f"DELETE FROM {_TABLE} WHERE id=1 AND owner_id=? AND fencing_token=?",
            (lease.owner_id, lease.fencing_token),
        )
        conn.execute("COMMIT")
        return cur.rowcount == 1
    finally:
        conn.close()


def assert_fencing_token(conn: sqlite3.Connection, lease: WriterLease,
                         *, now: float | None = None) -> None:
    """Check, inside the caller's write transaction, that we still own it.

    Reading through the write connection means the check and the writes it
    guards commit or roll back together; a takeover after expiry changes
    the token and this stale writer is fenced out.
    """
    now = time.time() if now is None else now
    try:
        row = conn.execute(
            f"SELECT owner_id, fencing_token, expires_at FROM {_TABLE} WHERE id=1"
        ).fetchone()
    except sqlite3.OperationalError:
        raise ValueError("paper_ledger_stale_writer_fenced") from None
    if row is None:
        raise ValueError("paper_ledger_stale_writer_fenced")
    owner, token, expires = row[0], int(row[1]), float(row[2])
    if owner != lease.owner_id or token != lease.fencing_token or expires <= now:
        raise ValueError("paper_ledger_stale_writer_fenced")


def assert_no_live_writer_for_restore(db_path: str, *, now: float | None = None) -> None:
    """Refuse restore under a live writer (duplicate/stale guards stay in
    ``scripts/encrypted_backup.py`` and are not weakened by this check)."""
    now = time.time() if now is None else now
    if not Path(db_path).exists():
        return
    conn = _connect(db_path)
    try:
        row = conn.execute(f"SELECT expires_at FROM {_TABLE} WHERE id=1").fetchone()
    finally:
        conn.close()
    if row is not None and float(row["expires_at"]) > now:
        raise ValueError("paper_ledger_restore_refused_live_writer")
