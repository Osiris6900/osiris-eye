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

import math
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TTL_SECONDS = 30.0
_TABLE = "paper_ledger_writer_lease"
_MAX_CLOCK = 253402300799.0
_MAX_TOKEN = 2**63 - 1


@dataclass(frozen=True)
class WriterLease:
    owner_id: str
    fencing_token: int
    expires_at: float


def _ttl(ttl_seconds: float | None) -> float:
    if ttl_seconds is None:
        raw = os.getenv("OSIRIS_PAPER_LEDGER_LEASE_TTL_SECONDS", "").strip()
        if not raw:
            return DEFAULT_TTL_SECONDS
        # float() accepts "1_0"/"nan"/"inf" spellings an operator config
        # must not smuggle past the bounds check below.
        if "_" in raw:
            raise ValueError("invalid_writer_lease_ttl")
        try:
            ttl_seconds = float(raw)
        except ValueError:
            raise ValueError("invalid_writer_lease_ttl") from None
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) \
            or not math.isfinite(ttl_seconds) \
            or not 0.05 <= ttl_seconds <= 3600:
        raise ValueError("invalid_writer_lease_ttl")
    return float(ttl_seconds)


def _now(now: float | None) -> float:
    value = time.time() if now is None else now
    # A NaN clock makes every expiry comparison False: fencing would pass
    # and a restore would be allowed under a live writer. An infinite
    # clock mints a lease that never expires. Both fail closed here.
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not 0 <= value <= _MAX_CLOCK:
        raise ValueError("invalid_writer_lease_clock")
    return float(value)


def _owner_id(owner: object) -> str:
    if not isinstance(owner, str):
        raise ValueError("invalid_writer_owner_id")
    canonical = owner.strip()
    if not 1 <= len(canonical) <= 128 or any(
            ord(c) < 32 or ord(c) == 127 for c in canonical):
        raise ValueError("invalid_writer_owner_id")
    return canonical


def _validate_lease(lease: WriterLease) -> WriterLease:
    if not isinstance(lease, WriterLease):
        raise ValueError("paper_ledger_stale_writer_fenced")
    owner = _owner_id(lease.owner_id)
    if owner != lease.owner_id or isinstance(lease.fencing_token, bool) \
            or not isinstance(lease.fencing_token, int) \
            or not 1 <= lease.fencing_token <= _MAX_TOKEN \
            or isinstance(lease.expires_at, bool) \
            or not isinstance(lease.expires_at, (int, float)) \
            or not math.isfinite(lease.expires_at) \
            or not 0 < lease.expires_at <= _MAX_CLOCK + 3600:
        raise ValueError("paper_ledger_stale_writer_fenced")
    return lease


def _row_lease(row) -> tuple[str, int, float]:
    """Validate a stored lease row; corruption is never a takeover cue.

    SQLite type affinity happily stores 1.9 or 'x' in an INTEGER column;
    int() truncation would let a corrupt token alias a real fencing
    token, and an infinite expiry would fence every future writer.
    """
    try:
        owner, token, expires = row[0], row[1], row[2]
    except (TypeError, IndexError, KeyError):
        raise ValueError("paper_ledger_writer_lease_corrupt") from None
    try:
        canonical = _owner_id(owner)
    except ValueError:
        raise ValueError("paper_ledger_writer_lease_corrupt") from None
    if canonical != owner or isinstance(token, bool) \
            or not isinstance(token, int) or not 1 <= token <= _MAX_TOKEN \
            or isinstance(expires, bool) \
            or not isinstance(expires, (int, float)) \
            or not math.isfinite(expires) \
            or not 0 < expires <= _MAX_CLOCK + 3600:
        raise ValueError("paper_ledger_writer_lease_corrupt")
    return owner, token, float(expires)


def _connect(db_path: str) -> sqlite3.Connection:
    if isinstance(db_path, os.PathLike):
        db_path = os.fspath(db_path)
    # "" makes sqlite3 open a private ephemeral database: every caller
    # would believe it holds the single-writer lease. Fail closed.
    if not isinstance(db_path, str) or not db_path.strip() \
            or "\x00" in db_path:
        raise ValueError("paper_ledger_writer_lease_requires_durable_file")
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
    owner = _owner_id(
        f"{os.getpid()}-{uuid.uuid4().hex}" if owner_id is None else owner_id)
    ttl = _ttl(ttl_seconds)
    now = _now(now)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT owner_id, fencing_token, expires_at FROM {_TABLE} WHERE id=1"
        ).fetchone()
        stored = None if row is None else _row_lease(row)
        if stored is not None and stored[2] > now and stored[0] != owner:
            conn.execute("ROLLBACK")
            raise ValueError("paper_ledger_writer_lease_held")
        # New lease, renewal by same owner, or takeover of an expired
        # (crashed) writer: token only ever moves forward.
        if stored is None:
            token = 1
        elif stored[0] == owner and stored[2] > now:
            token = stored[1]
        else:
            token = stored[1] + 1
            if token > _MAX_TOKEN:
                conn.execute("ROLLBACK")
                raise ValueError("paper_ledger_writer_lease_token_exhausted")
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
    lease = _validate_lease(lease)
    now = _now(now)
    ttl = _ttl(ttl_seconds)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"SELECT owner_id, fencing_token, expires_at FROM {_TABLE} WHERE id=1"
        ).fetchone()
        stored = None if row is None else _row_lease(row)
        if (
            stored is None
            or stored[0] != lease.owner_id
            or stored[1] != lease.fencing_token
            or stored[2] <= now
        ):
            conn.execute("ROLLBACK")
            raise ValueError("paper_ledger_stale_writer_fenced")
        expires = now + ttl
        conn.execute(
            f"UPDATE {_TABLE} SET expires_at=? WHERE id=1", (expires,))
        conn.execute("COMMIT")
        return WriterLease(lease.owner_id, lease.fencing_token, expires)
    finally:
        conn.close()


def release_writer_lease(db_path: str, lease: WriterLease) -> bool:
    """Release only our own lease; a stale owner cannot evict the winner."""
    lease = _validate_lease(lease)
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
    lease = _validate_lease(lease)
    now = _now(now)
    try:
        row = conn.execute(
            f"SELECT owner_id, fencing_token, expires_at FROM {_TABLE} WHERE id=1"
        ).fetchone()
    except sqlite3.OperationalError:
        raise ValueError("paper_ledger_stale_writer_fenced") from None
    if row is None:
        raise ValueError("paper_ledger_stale_writer_fenced")
    owner, token, expires = _row_lease(row)
    if owner != lease.owner_id or token != lease.fencing_token or expires <= now:
        raise ValueError("paper_ledger_stale_writer_fenced")


def assert_no_live_writer_for_restore(db_path: str, *, now: float | None = None) -> None:
    """Refuse restore under a live writer (duplicate/stale guards stay in
    ``scripts/encrypted_backup.py`` and are not weakened by this check)."""
    now = _now(now)
    if isinstance(db_path, os.PathLike):
        db_path = os.fspath(db_path)
    if not isinstance(db_path, str) or not db_path.strip() or "\x00" in db_path:
        raise ValueError("paper_ledger_writer_lease_requires_durable_file")
    if not Path(db_path).exists():
        return
    conn = _connect(db_path)
    try:
        row = conn.execute(
            f"SELECT owner_id, fencing_token, expires_at FROM {_TABLE} WHERE id=1"
        ).fetchone()
    finally:
        conn.close()
    # A corrupt row cannot prove no writer is live, so restore refuses.
    if row is not None and _row_lease(row)[2] > now:
        raise ValueError("paper_ledger_restore_refused_live_writer")
