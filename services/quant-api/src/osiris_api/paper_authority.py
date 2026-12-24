"""Single-writer fence for the canonical paper database.

SQLite serializes one file. This fence is for a second writer that must not
commit: another process or host presenting a different writer token, or the
same token with a different incarnation. When ``OSIRIS_PAPER_WRITER_TOKEN``
is unset, every process shares ``shared-file`` and the file remains the
authority. An empty ``OSIRIS_PAPER_WRITER_INCARNATION`` matches every other
empty incarnation, which is how a restart of one file keeps writing.

A non-empty incarnation is part of the lease. The same owner with a different
incarnation is ``split_brain_rejected`` until the lease expires, then it takes
the next epoch and the previous incarnation cannot commit.

The lease commits only with the mutation that holds it. A crash rolls the
renewal back with the order. This is not Raft, a quorum, or proof about a
copied file. Two copies that reuse the same token and incarnation do not see
each other's lease.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_OWNER_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
SHARED_OWNER = "shared-file"
AUTHORITY_TTL = 30
_MAX_EPOCH = 2**63 - 1
_MAX_CLOCK = 253402300799
_READ_ENV = object()

_writer_override: ContextVar[str | None] = ContextVar("paper_writer_owner", default=None)
_clock_override: ContextVar[Callable[[], float] | None] = ContextVar(
    "paper_writer_clock", default=None,
)
_incarnation_override: ContextVar[Any] = ContextVar(
    "paper_writer_incarnation", default=_READ_ENV,
)


def _owner() -> str:
    override = _writer_override.get()
    if override is not None:
        owner = override
    else:
        configured = os.getenv("OSIRIS_PAPER_WRITER_TOKEN")
        owner = configured if configured else SHARED_OWNER
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None:
        raise ValueError("invalid_writer_token")
    return owner


def _incarnation() -> str:
    override = _incarnation_override.get()
    if override is _READ_ENV:
        configured = os.getenv("OSIRIS_PAPER_WRITER_INCARNATION")
        value = configured if configured else ""
    else:
        value = override
    if value == "":
        return ""
    if not isinstance(value, str) or _OWNER_RE.fullmatch(value) is None:
        raise ValueError("invalid_writer_incarnation")
    return value


def _now() -> float:
    clock = _clock_override.get()
    now = time.time() if clock is None else clock()
    if type(now) not in (int, float) or not math.isfinite(now) or not 0 <= now <= _MAX_CLOCK:
        raise ValueError("invalid_authority_clock")
    return float(now)


def _stored_row(row, *, has_incarnation: bool = True):
    """Validate a stored authority row before trusting any field.

    SQLite affinity stores 1.9/'x' in INTEGER columns and Inf in REAL
    columns. int() truncation of a corrupt epoch would re-mint a fencing
    epoch a previous writer may already hold, and a negative epoch
    takeover would move the fence backwards. Corruption fails closed.
    """
    try:
        owner, epoch, expires, observed = row[0], row[1], row[2], row[3]
        incarnation = row[4] if has_incarnation else ""
    except (TypeError, IndexError, KeyError):
        raise ValueError("authority_row_corrupt") from None
    if incarnation is None:
        incarnation = ""
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None \
            or isinstance(epoch, bool) or not isinstance(epoch, int) \
            or not 1 <= epoch <= _MAX_EPOCH \
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v)
                   or not 0 <= v <= _MAX_CLOCK + AUTHORITY_TTL
                   for v in (expires, observed)) \
            or not isinstance(incarnation, str) \
            or (incarnation != ""
                and _OWNER_RE.fullmatch(incarnation) is None):
        raise ValueError("authority_row_corrupt")
    return owner, epoch, float(expires), float(observed), incarnation


@contextmanager
def paper_writer(
    owner: str,
    *,
    clock: Callable[[], float] | None = None,
    incarnation: str | None = None,
) -> Iterator[None]:
    """Test and operator hook for one fenced writer. Not an HTTP field.

    ``incarnation`` None reads ``OSIRIS_PAPER_WRITER_INCARNATION``. An empty
    string is the legacy writer and matches only another empty incarnation.
    """
    if not isinstance(owner, str) or _OWNER_RE.fullmatch(owner) is None:
        raise ValueError("invalid_writer_token")
    if incarnation is not None and incarnation != "" and (
        not isinstance(incarnation, str) or _OWNER_RE.fullmatch(incarnation) is None
    ):
        raise ValueError("invalid_writer_incarnation")
    owner_token = _writer_override.set(owner)
    clock_token = _clock_override.set(clock) if clock is not None else None
    incarnation_token = (
        _incarnation_override.set(incarnation) if incarnation is not None else None
    )
    try:
        yield
    finally:
        _writer_override.reset(owner_token)
        if clock_token is not None:
            _clock_override.reset(clock_token)
        if incarnation_token is not None:
            _incarnation_override.reset(incarnation_token)


def ensure_authority_table(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_exec_authority (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        owner TEXT NOT NULL,
        epoch INTEGER NOT NULL,
        expires_at REAL NOT NULL,
        observed_at REAL NOT NULL,
        incarnation TEXT NOT NULL DEFAULT '')""")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(paper_exec_authority)")}
    if "incarnation" not in columns:
        conn.execute(
            "ALTER TABLE paper_exec_authority "
            "ADD COLUMN incarnation TEXT NOT NULL DEFAULT ''"
        )


def hold_paper_authority(conn: sqlite3.Connection) -> int:
    """Renew this writer's lease or take an expired one. Fail closed otherwise.

    Call inside the mutation's immediate transaction. A rollback drops the
    renewal. A foreign unexpired owner, or the same owner with a different
    incarnation, raises ``split_brain_rejected`` before any authority row
    changes. An empty incarnation matches only an empty stored incarnation.
    """
    ensure_authority_table(conn)
    now = _now()
    owner = _owner()
    incarnation = _incarnation()
    row = conn.execute(
        """SELECT owner, epoch, expires_at, observed_at, incarnation
           FROM paper_exec_authority WHERE id=1"""
    ).fetchone()
    stored = None if row is None else _stored_row(row)
    if stored is not None and now < stored[3]:
        raise ValueError("authority_clock_rollback")
    stored_incarnation = "" if stored is None else stored[4]
    same_writer = (
        stored is not None
        and stored[0] == owner
        and stored_incarnation == incarnation
        and stored[2] > now
    )
    if stored is not None and stored[2] > now and not same_writer:
        raise ValueError("split_brain_rejected")
    if stored is None:
        epoch = 1
    elif same_writer:
        epoch = stored[1]
    else:
        epoch = stored[1] + 1
        if epoch > _MAX_EPOCH:
            raise ValueError("authority_epoch_exhausted")
    conn.execute(
        """INSERT INTO paper_exec_authority(
             id, owner, epoch, expires_at, observed_at, incarnation)
           VALUES (1, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             owner=excluded.owner, epoch=excluded.epoch,
             expires_at=excluded.expires_at, observed_at=excluded.observed_at,
             incarnation=excluded.incarnation""",
        (owner, epoch, now + AUTHORITY_TTL, now, incarnation),
    )
    return epoch


def assert_paper_authority(conn: sqlite3.Connection) -> bool:
    """Check-only fence for replay/no-op paths; never writes or renews.

    Returns True when this writer holds the live lease. A live foreign
    lease (different owner, or same owner with a different incarnation)
    raises ``split_brain_rejected`` exactly like :func:`hold_paper_authority`.
    No lease row, or an expired one, returns False: nothing is mutated by
    the check, and a caller that is about to write must hold (take over)
    instead. This keeps idempotent replays byte-identical -- renewing the
    lease would change the authority row a replay promises not to touch.
    """
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_exec_authority'"
    ).fetchone()
    if present is None:
        return False
    columns = {row[1] for row in conn.execute("PRAGMA table_info(paper_exec_authority)")}
    selected = "owner, epoch, expires_at, observed_at"
    if "incarnation" in columns:
        selected += ", incarnation"
    row = conn.execute(
        f"SELECT {selected} FROM paper_exec_authority WHERE id=1"
    ).fetchone()
    if row is None:
        return False
    stored = _stored_row(row, has_incarnation="incarnation" in columns)
    now = _now()
    if now < stored[3]:
        raise ValueError("authority_clock_rollback")
    if stored[2] <= now:
        return False
    if stored[0] != _owner() or stored[4] != _incarnation():
        raise ValueError("split_brain_rejected")
    return True


def authority_view(conn: sqlite3.Connection) -> dict[str, Any]:
    """Durable lease only. Reading does not renew it or require the writer."""
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_exec_authority'"
    ).fetchone()
    blank = {"established": False, "live_execution": False}
    if present is None:
        return blank
    columns = {row[1] for row in conn.execute("PRAGMA table_info(paper_exec_authority)")}
    selected = "owner, epoch, expires_at, observed_at"
    if "incarnation" in columns:
        selected += ", incarnation"
    row = conn.execute(
        f"SELECT {selected} FROM paper_exec_authority WHERE id=1"
    ).fetchone()
    if row is None:
        return blank
    try:
        stored = _stored_row(row, has_incarnation="incarnation" in columns)
    except ValueError:
        # A corrupt lease is not an established authority; report it
        # honestly instead of crashing status or inventing an epoch.
        return {"established": False, "corrupt": True,
                "live_execution": False}
    incarnation = stored[4]
    view = {
        "established": True,
        "epoch": stored[1],
        "expires_at": stored[2],
        "observed_at": stored[3],
        "owner_fingerprint": hashlib.sha256(stored[0].encode()).hexdigest()[:16],
        "incarnation_fenced": incarnation != "",
        "live_execution": False,
    }
    if incarnation:
        view["incarnation_fingerprint"] = hashlib.sha256(incarnation.encode()).hexdigest()[:16]
    return view
