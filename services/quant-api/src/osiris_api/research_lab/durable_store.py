"""Durable storage for the research-lab stateful primitives.

Audit finding (2026-12-22): the production HTTP surface kept the
#400 experiment registry, the #397 replay guard, the #391 signal
conflict ledger and the strategy registry in process memory, so a
restart silently lost experiment records, re-admitted replayed
message ids, and reset the hash-chained audit ledgers to genesis.
Stateless computations (#388 stress, #389 TCA, #392 lineage,
#393 drift, #394 shadow, #395 attribution, #396 liquidity,
#399 command snapshot) likewise left no durable run record.
#386 already has its own durable SQLite calendar store and the
prod-services #400 registry already persists to JSON; this module
closes the remaining gap without changing either contract.

Design: one append-only, hash-chained SQLite event log
(``OSIRIS_RESEARCH_LAB_DB_PATH``). Every entry binds
``prev_hash + namespace + record_key + canonical payload`` into
``entry_hash``; loading re-verifies the whole chain and fails
closed on any tamper, gap or reorder. Appends run under
``BEGIN IMMEDIATE`` with WAL + ``synchronous=FULL`` so concurrent
writers serialize and a committed entry survives a crash.
Unique-key namespaces are idempotent for an identical payload and
refuse a conflicting payload for the same key instead of
overwriting history. This is tamper evidence, not a signature:
anyone who can rewrite the whole file can re-chain it, so it is
not independent provenance, reviewer approval or a licence.
Paper-only throughout: ``live_trading_authorized`` stays False.
"""
import copy
import hashlib
import json
import math
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

DB_PATH_ENV = "OSIRIS_RESEARCH_LAB_DB_PATH"
_GENESIS = "0" * 64
_MAX_PAYLOAD_BYTES = 1_048_576


def _canonical(value, _depth=0):
    if _depth > 32:
        raise ValueError("payload nesting too deep")
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("payload keys must be strings")
        return {k: _canonical(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v, _depth + 1) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("payload numbers must be finite")
    if isinstance(value, int) and not isinstance(value, bool) \
            and value.bit_length() > 1024:
        # >4300-digit ints crash json.dumps instead of being rejected.
        raise ValueError("payload integer too large")
    # Tuples are not JSON: silently converting (1,) to [1] merged two
    # distinct payloads under one unique key / run hash.
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("payload must be JSON data")


def _payload_json(payload) -> str:
    text = json.dumps(_canonical(payload), sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    if len(text.encode()) > _MAX_PAYLOAD_BYTES:
        raise ValueError("durable_payload_too_large")
    return text


def _unique_object(pairs):
    # Duplicate JSON keys must not launder one stored payload into
    # another (json.loads silently keeps the last value).
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _valid_namespace_key(namespace, record_key) -> bool:
    if not isinstance(namespace, str) or not namespace.strip() \
            or namespace != namespace.strip() or len(namespace) > 128 \
            or not isinstance(record_key, str) \
            or not record_key.strip() \
            or record_key != record_key.strip() \
            or len(record_key) > 512 \
            or any(ord(c) < 32 or ord(c) == 127
                   for c in namespace + record_key):
        return False
    try:
        # Lone surrogates cannot be encoded into the entry-hash body.
        (namespace + record_key).encode()
    except UnicodeEncodeError:
        return False
    return True


def _stored_payload_is_canonical(payload_json) -> bool:
    """True only for the exact text append() would have stored.

    A hash-consistent row is still tamper when its payload_json is not
    canonical (duplicate keys, reordered/spaced keys, NaN, oversize):
    two stored texts must never load as one payload, and verify() must
    not bless a payload append() would have refused.
    """
    if not isinstance(payload_json, str):
        return False
    try:
        if len(payload_json.encode()) > _MAX_PAYLOAD_BYTES:
            return False
        parsed = json.loads(payload_json,
                            object_pairs_hook=_unique_object,
                            parse_constant=_reject_constant)
        return _payload_json(parsed) == payload_json
    except (ValueError, RecursionError):
        return False


def _entry_hash(prev_hash: str, namespace: str, record_key: str,
                payload_json: str) -> str:
    body = "\x00".join((prev_hash, namespace, record_key, payload_json))
    return hashlib.sha256(body.encode()).hexdigest()


class DurableResearchStore:
    """Append-only hash-chained SQLite log; see module docstring."""

    def __init__(self, database_path: str | None = None) -> None:
        path = database_path if database_path is not None \
            else os.getenv(DB_PATH_ENV, "")
        if not isinstance(path, str) or not path.strip() \
                or path != path.strip():
            raise ValueError("durable_storage_not_configured")
        self.database_path = path
        self._lock = threading.Lock()
        self._memory_anchor = None
        self._connection_path = path
        if path == ":memory:":
            self._connection_path = (
                f"file:osiris-research-lab-{uuid.uuid4().hex}"
                "?mode=memory&cache=shared")
            self._memory_anchor = sqlite3.connect(
                self._connection_path, uri=True)
        else:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                """CREATE TABLE IF NOT EXISTS research_lab_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL,
                    record_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_research_lab_ns_key "
                "ON research_lab_events(namespace, record_key, seq)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self._connection_path, timeout=10,
                             isolation_level=None,
                             uri=self.database_path == ":memory:")
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def _rows(self, db, namespace=None):
        if namespace is None:
            return db.execute(
                "SELECT * FROM research_lab_events ORDER BY seq").fetchall()
        return db.execute(
            "SELECT * FROM research_lab_events WHERE namespace=? "
            "ORDER BY seq", (namespace,)).fetchall()

    @staticmethod
    def _verify_rows(rows) -> str:
        prev = _GENESIS
        for expected_seq, row in enumerate(rows, start=1):
            if row["seq"] != expected_seq or row["prev_hash"] != prev \
                    or not _valid_namespace_key(row["namespace"],
                                                 row["record_key"]) \
                    or not _stored_payload_is_canonical(
                        row["payload_json"]):
                raise ValueError("durable_store_tampered")
            digest = _entry_hash(prev, row["namespace"],
                                 row["record_key"], row["payload_json"])
            if digest != row["entry_hash"]:
                raise ValueError("durable_store_tampered")
            prev = digest
        return prev

    def append(self, namespace: str, record_key: str, payload,
               *, unique_key: bool = False) -> dict:
        """Append one entry; unique keys are idempotent/conflict-safe."""
        if not _valid_namespace_key(namespace, record_key):
            # Non-strings crashed the hash join; control chars (NUL is
            # the hash-body separator) let ("a\x00b","c") and
            # ("a","b\x00c") collide in the entry hash.
            raise ValueError("durable_namespace_and_key_required")
        payload_json = _payload_json(payload)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = self._rows(db)
                prev = self._verify_rows(rows)
                if unique_key:
                    for row in rows:
                        if row["namespace"] == namespace \
                                and row["record_key"] == record_key:
                            if row["payload_json"] != payload_json:
                                raise ValueError(
                                    "durable_record_key_conflict")
                            db.execute("COMMIT")
                            return {"seq": row["seq"],
                                    "entry_hash": row["entry_hash"],
                                    "already_recorded": True,
                                    "durable": True,
                                    "live_trading_authorized": False}
                digest = _entry_hash(prev, namespace, record_key,
                                     payload_json)
                cursor = db.execute(
                    "INSERT INTO research_lab_events "
                    "(namespace, record_key, payload_json, prev_hash, "
                    "entry_hash) VALUES (?, ?, ?, ?, ?)",
                    (namespace, record_key, payload_json, prev, digest))
                db.execute("COMMIT")
                return {"seq": cursor.lastrowid, "entry_hash": digest,
                        "already_recorded": False, "durable": True,
                        "live_trading_authorized": False}
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def load(self, namespace: str) -> list:
        """Payloads for one namespace, whole chain verified first."""
        with self._lock, self._connect() as db:
            self._verify_rows(self._rows(db))
            rows = self._rows(db, namespace)
        payloads = []
        for row in rows:
            try:
                payloads.append(json.loads(row["payload_json"]))
            except ValueError as exc:
                raise ValueError("durable_store_tampered") from exc
        return payloads

    def count(self, namespace: str) -> int:
        return len(self.load(namespace))

    def verify(self) -> dict:
        with self._lock, self._connect() as db:
            rows = self._rows(db)
            head = self._verify_rows(rows)
            namespaces: dict[str, int] = {}
            for row in rows:
                namespaces[row["namespace"]] = \
                    namespaces.get(row["namespace"], 0) + 1
        return {"valid": True, "entries": len(rows), "head_hash": head,
                "namespaces": namespaces, "durable": True,
                "storage": "sqlite_append_only_hash_chain",
                "live_trading_authorized": False}

    def record_run(self, namespace: str, inputs, result) -> dict:
        """Idempotently persist one stateless computation run."""
        payload = {"inputs": _canonical(inputs),
                   "result": _canonical(result),
                   "live_trading_authorized": False}
        key = hashlib.sha256(
            _payload_json(payload).encode()).hexdigest()
        return self.append(namespace, key, payload, unique_key=True)


class DurableReplayGuard:
    """#397 replay guard whose admitted ids survive restart."""

    def __init__(self, store: DurableResearchStore,
                 capacity: int = 100_000) -> None:
        if type(capacity) is not int or capacity < 1:
            raise ValueError("invalid replay guard capacity")
        self.store = store
        self.capacity = capacity
        seen = set()
        for payload in store.load("replay_guard"):
            msg_id = payload.get("msg_id") \
                if isinstance(payload, dict) else None
            if not isinstance(msg_id, str) or not msg_id \
                    or msg_id != msg_id.strip() or len(msg_id) > 128:
                raise ValueError("durable_replay_guard_tampered")
            seen.add(msg_id)
        self._seen = seen
        self._lock = threading.Lock()

    @property
    def seen(self) -> set:
        with self._lock:
            return set(self._seen)

    def admit(self, msg_id: str) -> bool:
        if (not isinstance(msg_id, str) or not msg_id
                or msg_id != msg_id.strip() or len(msg_id) > 128):
            raise ValueError("invalid message id")
        with self._lock:
            if msg_id in self._seen:
                return False
            if len(self._seen) >= self.capacity:
                raise ValueError("replay_guard_full")
            # Persist before admitting in memory: a crash between the
            # two must not re-admit the id after restart.
            self.store.append("replay_guard", msg_id,
                              {"msg_id": msg_id,
                               "live_trading_authorized": False},
                              unique_key=True)
            self._seen.add(msg_id)
            return True


class DurableExperimentRegistry:
    """#400 experiment registry rebuilt from, and persisted to, disk."""

    def __init__(self, store: DurableResearchStore) -> None:
        from .registry import ExperimentRegistry
        self.store = store
        self._inner = ExperimentRegistry()
        for payload in store.load("experiments"):
            if not isinstance(payload, dict) \
                    or not isinstance(payload.get("experiment_id"), str) \
                    or not isinstance(payload.get("record"), dict):
                raise ValueError("durable_experiment_registry_tampered")
            self._inner.store[payload["experiment_id"]] = \
                copy.deepcopy(payload["record"])
        # A migrated legacy record leaves its old payload in the
        # append-only log; on reload the full-ID record wins instead
        # of resurrecting the truncated-ID copy alongside it.
        for key in list(self._inner.store):
            if len(key) == 16 and any(
                    len(other) == 64 and other.startswith(key)
                    for other in self._inner.store):
                del self._inner.store[key]
        # Re-verify every restored record's seal/id before serving it.
        for eid in list(self._inner.store):
            self._inner.get(eid)

    @property
    def store_dict(self) -> dict:
        return self._inner.store

    def record(self, cfg: dict, metrics: dict) -> dict:
        before = set(self._inner.store)
        result = self._inner.record(cfg, metrics)
        eid = result["experiment_id"]
        if eid not in before:
            try:
                self.store.append(
                    "experiments", eid,
                    {"experiment_id": eid,
                     "record": copy.deepcopy(self._inner.store[eid]),
                     "live_trading_authorized": False},
                    unique_key=True)
            except BaseException:
                # Memory must never claim a record disk does not have.
                self._inner.store.pop(eid, None)
                raise
        return {**result, "durable": True}

    def get(self, eid: str):
        return self._inner.get(eid)


class DurableSignalLedger:
    """#391 signal-conflict ledger; audit chain survives restart."""

    def __init__(self, store: DurableResearchStore,
                 max_records: int = 1024) -> None:
        from ..signal_conflict_resolver import (
            SignalConflictLedger, verify_audit_chain)
        self.store = store
        self._max_records = max_records
        self._inner = SignalConflictLedger(max_records=max_records)
        envelopes = store.load("signal_conflict")
        if envelopes:
            verdict = verify_audit_chain(envelopes)
            if not verdict.get("valid"):
                raise ValueError("durable_signal_ledger_tampered")
            self._inner._envelopes = copy.deepcopy(envelopes)
            for envelope in envelopes:
                decision_id = envelope.get("decision_id")
                # Only the first envelope per decision_id is the stored
                # idempotent record (even a fail-closed refusal with no
                # resolution); later ones are chained conflict refusals.
                if decision_id and \
                        decision_id not in self._inner._by_decision_id:
                    self._inner._by_decision_id[decision_id] = \
                        copy.deepcopy(envelope)
        self._lock = threading.Lock()

    def resolve(self, request) -> dict:
        with self._lock:
            before = len(self._inner.records())
            result = self._inner.resolve(request)
            new = self._inner.records()[before:]
            try:
                for envelope in new:
                    self.store.append(
                        "signal_conflict",
                        str(envelope["audit_sequence"]), envelope,
                        unique_key=True)
            except BaseException:
                # Roll memory back to exactly what disk holds.
                self.__init__(self.store, self._max_records)
                raise
            return result

    def records(self) -> list:
        return self._inner.records()

    def verify(self) -> dict:
        return {**self._inner.verify(), "durable": True}


class DurableStrategyRegistry:
    """Strategy registry with append-only state snapshots on disk."""

    def __init__(self, store: DurableResearchStore) -> None:
        from .strategy_registry import StrategyRegistry
        self.store = store
        self._inner = StrategyRegistry()
        snapshots = store.load("strategy_registry")
        if snapshots:
            latest = snapshots[-1]
            if not isinstance(latest, dict) \
                    or not isinstance(latest.get("audit"), list) \
                    or not isinstance(latest.get("records"), list) \
                    or any(not isinstance(r, dict)
                           or not isinstance(r.get("strategy_id"), str)
                           or not isinstance(r.get("version"), str)
                           for r in latest["records"]):
                raise ValueError("durable_strategy_registry_tampered")
            verdict = StrategyRegistry.verify_audit(
                latest["audit"], latest.get("audit_head_hash"))
            if not verdict.get("valid"):
                raise ValueError("durable_strategy_registry_tampered")
            self._inner._records = {
                (r["strategy_id"], r["version"]): copy.deepcopy(r)
                for r in latest["records"]}
            self._inner._audit = copy.deepcopy(latest["audit"])
            if latest.get("last_at"):
                from datetime import datetime
                self._inner._last_at = datetime.fromisoformat(
                    latest["last_at"])
        self._lock = threading.Lock()

    def _persist_if_changed(self, before: int) -> None:
        audit = self._inner.audit_log()
        if len(audit) == before:
            return
        records = [copy.deepcopy(r)
                   for r in self._inner._records.values()]
        records.sort(key=lambda r: (r["strategy_id"], r["version"]))
        try:
            self.store.append(
                "strategy_registry", str(len(audit)),
                {"records": records, "audit": audit,
                 "audit_head_hash": audit[-1]["entry_hash"],
                 "last_at": self._inner._last_at.isoformat()
                 if self._inner._last_at else None,
                 "live_trading_authorized": False},
                unique_key=True)
        except BaseException:
            self.__init__(self.store)
            raise

    def _call(self, method: str, *args, **kwargs):
        with self._lock:
            before = len(self._inner.audit_log())
            try:
                return getattr(self._inner, method)(*args, **kwargs)
            finally:
                # Denied attempts are audited too; persist either way.
                self._persist_if_changed(before)

    def register(self, *args, **kwargs) -> dict:
        return self._call("register", *args, **kwargs)

    def transition(self, *args, **kwargs) -> dict:
        return self._call("transition", *args, **kwargs)

    def rollback(self, *args, **kwargs) -> dict:
        return self._call("rollback", *args, **kwargs)

    def get(self, strategy_id, version):
        return self._inner.get(strategy_id, version)

    def audit_log(self) -> list:
        return self._inner.audit_log()
