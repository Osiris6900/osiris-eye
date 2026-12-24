"""Fail-closed gaps: paper writer lease/authority, feed revocation, data store.

Paper-only. Each test pins a previously fail-open path: a NaN clock passed
fencing and allowed restore under a live writer, an infinite clock minted
a never-expiring lease, an empty DB path opened a private ephemeral lease
database, corrupt fencing/epoch rows were truncated or moved backwards,
a whitespace revocation name left the real adapter admitted, and the
research store silently dropped colliding payload keys / fell back to a
default database on an empty path.
"""
from __future__ import annotations

import math
import sqlite3

import pytest

from osiris_api import feed_revocation_store
from osiris_api.data_store import ResearchStore
from osiris_api.paper_authority import (
    authority_view,
    ensure_authority_table,
    hold_paper_authority,
    paper_writer,
)
from osiris_api.paper_ledger_writer_lease import (
    WriterLease,
    acquire_writer_lease,
    assert_fencing_token,
    assert_no_live_writer_for_restore,
    release_writer_lease,
    renew_writer_lease,
)

NAN = float("nan")
INF = float("inf")


def _lease_db(tmp_path):
    db = str(tmp_path / "lease.db")
    lease = acquire_writer_lease(db, owner_id="writer-a", now=1000.0,
                                 ttl_seconds=30)
    return db, lease


# --- writer lease clock / ttl / path -------------------------------------

@pytest.mark.parametrize("bad_now", [NAN, INF, -INF, -1.0, True, "1000"])
def test_writer_lease_rejects_bad_clock(tmp_path, bad_now):
    db, lease = _lease_db(tmp_path)
    with pytest.raises(ValueError, match="invalid_writer_lease_clock"):
        acquire_writer_lease(str(tmp_path / "other.db"), now=bad_now)
    conn = sqlite3.connect(db)
    with pytest.raises(ValueError, match="invalid_writer_lease_clock"):
        assert_fencing_token(conn, lease, now=bad_now)
    with pytest.raises(ValueError, match="invalid_writer_lease_clock"):
        assert_no_live_writer_for_restore(db, now=bad_now)
    with pytest.raises(ValueError, match="invalid_writer_lease_clock"):
        renew_writer_lease(db, lease, now=bad_now)


@pytest.mark.parametrize("bad_ttl", [NAN, INF, True, "30", 0, -5, 3601])
def test_writer_lease_rejects_bad_ttl(tmp_path, bad_ttl):
    with pytest.raises(ValueError, match="invalid_writer_lease_ttl"):
        acquire_writer_lease(str(tmp_path / "l.db"), now=1000.0,
                             ttl_seconds=bad_ttl)


def test_writer_lease_env_ttl_underscore_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_LEASE_TTL_SECONDS", "1_0")
    with pytest.raises(ValueError, match="invalid_writer_lease_ttl"):
        acquire_writer_lease(str(tmp_path / "l.db"), now=1000.0)


@pytest.mark.parametrize("bad_path", ["", "   ", ":memory:", None, 123])
def test_writer_lease_rejects_non_durable_path(bad_path):
    with pytest.raises(ValueError, match="requires_durable_file"):
        acquire_writer_lease(bad_path, now=1000.0)


def test_writer_lease_owner_canonicalised(tmp_path):
    db = str(tmp_path / "l.db")
    lease = acquire_writer_lease(db, owner_id=" writer-a ", now=1000.0)
    assert lease.owner_id == "writer-a"
    with pytest.raises(ValueError, match="invalid_writer_owner_id"):
        acquire_writer_lease(db, owner_id="bad\x00owner", now=1000.0)
    with pytest.raises(ValueError, match="invalid_writer_owner_id"):
        acquire_writer_lease(db, owner_id="", now=1000.0)


def test_writer_lease_corrupt_row_never_aliases_token(tmp_path):
    db, lease = _lease_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE paper_ledger_writer_lease SET fencing_token=1.9")
    conn.commit()
    with pytest.raises(ValueError, match="lease_corrupt"):
        assert_fencing_token(conn, lease, now=1001.0)
    with pytest.raises(ValueError, match="lease_corrupt"):
        acquire_writer_lease(db, owner_id="writer-b", now=2000.0)
    with pytest.raises(ValueError, match="lease_corrupt"):
        assert_no_live_writer_for_restore(db, now=2000.0)


def test_writer_lease_corrupt_expiry_refuses_restore(tmp_path):
    db, _lease = _lease_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE paper_ledger_writer_lease SET expires_at=9e999")
    conn.commit()
    with pytest.raises(ValueError, match="lease_corrupt"):
        assert_no_live_writer_for_restore(db, now=2000.0)


def test_writer_lease_forged_lease_object_rejected(tmp_path):
    db, _lease = _lease_db(tmp_path)
    forged = WriterLease(owner_id="writer-a", fencing_token=True,
                         expires_at=1030.0)
    conn = sqlite3.connect(db)
    with pytest.raises(ValueError, match="stale_writer_fenced"):
        assert_fencing_token(conn, forged, now=1001.0)
    with pytest.raises(ValueError, match="stale_writer_fenced"):
        release_writer_lease(db, forged)


def test_writer_lease_happy_path_unchanged(tmp_path):
    db, lease = _lease_db(tmp_path)
    conn = sqlite3.connect(db)
    assert_fencing_token(conn, lease, now=1001.0)
    renewed = renew_writer_lease(db, lease, now=1001.0, ttl_seconds=30)
    assert renewed.expires_at == 1031.0
    assert release_writer_lease(db, renewed) is True
    assert_no_live_writer_for_restore(db, now=1002.0)


# --- paper authority corrupt rows -----------------------------------------

def _authority_conn(epoch, expires=0, observed=0, owner="other"):
    conn = sqlite3.connect(":memory:")
    ensure_authority_table(conn)
    conn.execute(
        "INSERT INTO paper_exec_authority VALUES (1, ?, ?, ?, ?, '')",
        (owner, epoch, expires, observed))
    return conn


@pytest.mark.parametrize("epoch", [-5, 0, 1.9, "x"])
def test_authority_corrupt_epoch_fails_closed(epoch):
    conn = _authority_conn(epoch)
    with paper_writer("me", clock=lambda: 1000.0):
        with pytest.raises(ValueError, match="authority_row_corrupt"):
            hold_paper_authority(conn)
    view = authority_view(conn)
    assert view["established"] is False
    assert view["corrupt"] is True
    assert view["live_execution"] is False


def test_authority_infinite_expiry_fails_closed():
    conn = _authority_conn(3, expires=INF, observed=0)
    with paper_writer("me", clock=lambda: 1000.0):
        with pytest.raises(ValueError, match="authority_row_corrupt"):
            hold_paper_authority(conn)


def test_authority_happy_path_unchanged():
    conn = _authority_conn(3, expires=0, observed=0)
    with paper_writer("me", clock=lambda: 1000.0):
        assert hold_paper_authority(conn) == 4
    assert authority_view(conn)["epoch"] == 4


# --- feed revocation identity ---------------------------------------------

def test_revocation_whitespace_variant_revokes_real_adapter(
        tmp_path, monkeypatch):
    monkeypatch.setenv(feed_revocation_store.ENV,
                       str(tmp_path / "revocations.db"))
    feed_revocation_store.set_suspended(" coinbase-public ", True)
    assert "coinbase-public" in feed_revocation_store.suspended()
    feed_revocation_store.set_suspended("coinbase-public", False)
    assert feed_revocation_store.suspended() == frozenset()


@pytest.mark.parametrize("bad", ["", "  ", "a b", "a\x00b", "x" * 129, 123])
def test_revocation_rejects_bad_adapter_name(tmp_path, monkeypatch, bad):
    monkeypatch.setenv(feed_revocation_store.ENV,
                       str(tmp_path / "revocations.db"))
    with pytest.raises(feed_revocation_store.RevocationStoreError):
        feed_revocation_store.set_suspended(bad, True)


def test_revocation_corrupt_stored_name_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "revocations.db"
    monkeypatch.setenv(feed_revocation_store.ENV, str(path))
    feed_revocation_store.set_suspended("coinbase-public", True)
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE feed_revocations SET adapter_name=' coinbase-public '")
    conn.commit()
    conn.close()
    with pytest.raises(feed_revocation_store.RevocationStoreError):
        feed_revocation_store.suspended()


# --- research data store ---------------------------------------------------

def _store(tmp_path):
    return ResearchStore(str(tmp_path / "research.db"))


def _put(store, **overrides):
    kwargs = dict(dataset="d", record_key="k", source="s",
                  event_time="2026-01-01T00:00:00Z",
                  available_at="2026-01-01T00:00:00Z",
                  payload={"a": 1})
    kwargs.update(overrides)
    return store.put(**kwargs)


def test_store_empty_path_does_not_fall_back(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="non-empty path"):
        ResearchStore("")
    monkeypatch.setenv("OSIRIS_DB_PATH", "")
    with pytest.raises(ValueError, match="non-empty path"):
        ResearchStore()


@pytest.mark.parametrize("bad_limit", [True, 1.5, "10", 0, 1001, NAN])
def test_store_limit_must_be_exact_int(tmp_path, bad_limit):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="limit"):
        store.list("d", limit=bad_limit)
    with pytest.raises(ValueError, match="limit"):
        store.list_as_of("d", "2026-01-01T00:00:00Z", limit=bad_limit)


def test_store_identity_canonical_on_read_and_write(tmp_path):
    store = _store(tmp_path)
    _put(store, dataset=" d ")
    assert store.get(" d ", " s ", " k ")["dataset"] == "d"
    assert store.list(" d ")[0]["record_key"] == "k"
    assert store.list_as_of(" d ", "2026-01-02T00:00:00Z")


@pytest.mark.parametrize("bad", [123, "", "d\x00x", None])
def test_store_rejects_bad_identity(tmp_path, bad):
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        _put(store, dataset=bad)
    with pytest.raises(ValueError):
        store.list(bad)


def test_store_payload_non_string_keys_do_not_collide(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="keys must be strings"):
        _put(store, payload={1: "a", True: "b"})
    with pytest.raises(ValueError, match="JSON values"):
        _put(store, record_key="k2", payload={"a": {1, 2}})
    with pytest.raises(ValueError, match="finite"):
        _put(store, record_key="k3", payload={"a": math.inf})


@pytest.mark.parametrize("bad_ts", [123, None, "", "2026-01-01", "xZ"])
def test_store_rejects_bad_timestamp(tmp_path, bad_ts):
    store = _store(tmp_path)
    with pytest.raises(ValueError, match="ISO-8601|timezone"):
        _put(store, event_time=bad_ts)


def test_store_corrupt_stored_payload_fails_closed(tmp_path):
    store = _store(tmp_path)
    _put(store)
    conn = sqlite3.connect(store.database_path)
    conn.execute("DROP TRIGGER observations_no_update")
    conn.execute("UPDATE observations SET payload_json='[1,2]'")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="corrupt"):
        store.get("d", "s", "k")


def test_store_happy_path_unchanged(tmp_path):
    store = _store(tmp_path)
    row = _put(store)
    assert row["payload"] == {"a": 1}
    assert store.probe() is True
