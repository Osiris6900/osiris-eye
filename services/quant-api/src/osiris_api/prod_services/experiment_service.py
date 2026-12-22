"""#400 Experiment registry with JSON persistence.

Immutable like the control-plane registry: same config + same metrics is
idempotent, different metrics raise. Writes are atomic (tmp + fsync +
replace + directory fsync) and a corrupt or tampered store fails closed
instead of being silently overwritten or trusted.

Experiment IDs are the full SHA-256 of the canonical config (v2). The
pre-R3 ID truncated the hash to 16 hex chars (64 bits), where birthday
collisions merge distinct experiments. Stores keyed by truncated IDs are
migrated on re-record of the same config; a truncated key whose config
differs is a collision and is never merged into. ``legacy_experiment_id``
(the old prefix) is still returned and accepted for lookup only when
unambiguous.

Tamper evidence: every record written by this version carries
``record_sha256``, a SHA-256 seal over the experiment ID, config, metrics,
operator and timestamp. Loading re-validates every record structurally,
recomputes the config hash for full-length keys and verifies any seal, so
editing metrics/operator/timestamp (or swapping a config) in the store
file is refused on the next load/read instead of being served as history.
Pre-seal legacy records are still accepted for compatibility (their
contents cannot be retroactively authenticated); they are sealed when
migrated or re-recorded, which binds their contents from that point on.
This is tamper evidence against edits that do not recompute the seal, not
a signature: anyone who can rewrite the whole file can reseal it, so it
is not independent provenance or model approval.

Concurrency: the router constructs a fresh registry per request, so
``record`` reloads the store from disk under an inter-process file lock
(where ``fcntl`` is available) before mutating; two concurrent writers no
longer silently lose each other's records. A failed persist rolls the
in-memory store back so memory never claims a record disk does not have.
"""
import copy
import hashlib
import json
import math
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # non-POSIX: thread lock only, see _locked
    fcntl = None

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()

def _canonical(value, _depth=0):
    """Strict JSON canonical form: string keys only, finite numbers.

    Plain json.dumps coerces int keys to strings ({1:..} == {"1":..}) and
    emits NaN/Infinity, so distinct configs collided and invalid JSON was
    persisted. Reject anything that is not exact JSON data.
    """
    if _depth > 32:
        raise ValueError("config/metrics nesting too deep")
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("config/metrics keys must be strings")
        return {k: _canonical(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v, _depth + 1) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("config/metrics numbers must be finite")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("config/metrics must be JSON data")


EXPERIMENT_ID_VERSION = 2
_LEGACY_ID_LEN = 16
_RECORD_FIELDS = {"config", "metrics", "operator", "recorded_at"}
_HEX = set("0123456789abcdef")


MAX_RECORD_JSON_BYTES = 262144


def _bounded_record_part(value: dict, name: str) -> dict:
    """Canonical config/metrics, size-bounded.

    An unbounded config (multi-megabyte strings/lists) is persisted and
    re-read on every registry operation; a registry record is metadata,
    not a dataset. Reject oversized parts before hashing/persisting.
    """
    canonical = _canonical(value)
    if len(json.dumps(canonical, sort_keys=True).encode()) > MAX_RECORD_JSON_BYTES:
        raise ValueError(f"{name} exceeds {MAX_RECORD_JSON_BYTES} bytes")
    return canonical


def experiment_id_for(cfg: dict) -> str:
    """Full SHA-256 of the canonical config.

    Canonicalize here, not only in ``record``: raw ``json.dumps`` coerces
    int keys to strings and tuples to arrays, so ``{1: "a"}`` collided with
    ``{"1": "a"}`` and ``{"x": (1,)}`` with ``{"x": [1]}`` for any direct
    caller, merging distinct experiments under one immutable ID. IDs for
    already-valid configs are unchanged.
    """
    if not isinstance(cfg, dict):
        raise ValueError("config must be a dict")
    return hashlib.sha256(
        json.dumps(_canonical(cfg), sort_keys=True).encode()).hexdigest()


def _record_seal(eid: str, record: dict) -> str:
    body = {"experiment_id": eid,
            **{field: record[field] for field in sorted(_RECORD_FIELDS)}}
    return hashlib.sha256(
        json.dumps(_canonical(body), sort_keys=True).encode()).hexdigest()


def _validate_store(loaded) -> dict:
    """Fail closed on any structurally invalid or tampered record."""
    if not isinstance(loaded, dict):
        raise ValueError("experiment store must contain a JSON object")
    for key, record in loaded.items():
        if (not isinstance(key, str) or len(key) not in (_LEGACY_ID_LEN, 64)
                or any(c not in _HEX for c in key)
                or not isinstance(record, dict)
                or set(record) - _RECORD_FIELDS - {"record_sha256"}
                or not _RECORD_FIELDS <= set(record)):
            raise ValueError("experiment_store_tampered")
        config, metrics = record["config"], record["metrics"]
        if (not isinstance(config, dict) or not config
                or not isinstance(metrics, dict) or not metrics
                or not isinstance(record["operator"], str)
                or not record["operator"].strip()
                or len(record["operator"]) > 128
                or any(ord(c) < 32 or ord(c) == 127
                       for c in record["operator"])
                or isinstance(record["recorded_at"], bool)
                or not isinstance(record["recorded_at"], (int, float))
                or not math.isfinite(record["recorded_at"])
                or record["recorded_at"] < 0):
            raise ValueError("experiment_store_tampered")
        try:
            _bounded_record_part(config, "config")
            _bounded_record_part(metrics, "metrics")
        except ValueError:
            raise ValueError("experiment_store_tampered") from None
        # A full-length key must be the hash of its config; a legacy
        # truncated key may legitimately hold a colliding config, so it
        # is only checked structurally (and by seal when present).
        if len(key) == 64 and experiment_id_for(config) != key:
            raise ValueError("experiment_store_tampered")
        seal = record.get("record_sha256")
        if seal is not None and seal != _record_seal(key, record):
            raise ValueError("experiment_store_tampered")
    return loaded


def _resolve_key(store: dict, eid):
    """Exact key wins; a legacy 16-hex prefix resolves only if unambiguous."""
    if not isinstance(eid, str):
        return None
    if eid in store:
        return eid
    if len(eid) == _LEGACY_ID_LEN and all(c in "0123456789abcdef" for c in eid):
        matches = [k for k in store
                   if len(k) == 64 and k.startswith(eid)]
        if len(matches) > 1:
            raise ValueError("ambiguous_legacy_experiment_id")
        if matches:
            return matches[0]
    return None


class ProductionExperimentRegistry:

    def __init__(self, path: str = None):
        self.path = Path(path or os.getenv("OSIRIS_EXPERIMENT_DB", "./experiments.json"))
        self.store = self._load()
        self._existed = self.path.exists()

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        def _no_duplicate_keys(pairs):
            # json.loads silently keeps the last duplicate key, so a
            # store file could carry two configs/metrics for one record
            # and different readers would see different history.
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate key in experiment store")
                obj[key] = value
            return obj

        try:
            loaded = json.loads(self.path.read_text(),
                                object_pairs_hook=_no_duplicate_keys)
        except (OSError, ValueError) as exc:
            # No filesystem path in the message: it reaches HTTP clients
            # through the router's 422 detail.
            raise ValueError("experiment store unreadable/corrupt") from exc
        return _validate_store(loaded)

    def _reload(self) -> None:
        if not self.path.exists():
            if self._existed or self.store:
                raise ValueError("experiment store disappeared")
            return
        self.store = self._load()
        self._existed = True

    @contextmanager
    def _locked(self):
        """Serialize read-modify-write across threads and processes.

        Per-path RLock (the router builds a fresh registry per request,
        so a per-instance lock cannot serialize concurrent records and
        the second persist would silently drop the first), plus an
        flock for cross-process writers.
        """
        key = str(self.path.resolve())
        with _PATH_LOCKS_GUARD:
            lock = _PATH_LOCKS.setdefault(key, threading.RLock())
        with lock:
            handle = None
            try:
                if fcntl is not None:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    handle = open(self.path.with_suffix(
                        self.path.suffix + ".lock"), "a+")
                    fcntl.flock(handle, fcntl.LOCK_EX)
                yield
            finally:
                if handle is not None:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                    handle.close()

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(
            self.path.suffix + f".{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(self.store, indent=2, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
        try:
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass  # directory fsync is best-effort on some filesystems
        self._existed = True

    def record(self, cfg: dict, metrics: dict, operator: str) -> dict:
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("config must be a non-empty dict")
        if not isinstance(metrics, dict) or not metrics:
            # "Reproducible" with no metrics recorded is an empty claim.
            raise ValueError("metrics must be a non-empty dict")
        if not isinstance(operator, str) or not operator.strip() \
                or len(operator) > 128 \
                or any(ord(c) < 32 or ord(c) == 127 for c in operator):
            raise ValueError("operator required")
        cfg = _bounded_record_part(cfg, "config")
        metrics = _bounded_record_part(metrics, "metrics")
        eid = experiment_id_for(cfg)
        legacy_id = eid[:_LEGACY_ID_LEN]
        with self._locked():
            # Another instance/process may have written since construction
            # (the router builds one registry per request); never mutate a
            # stale snapshot over newer records.
            self._reload()
            snapshot = copy.deepcopy(self.store)
            try:
                return self._record_locked(cfg, metrics, operator, eid, legacy_id)
            except Exception:
                self.store = snapshot
                raise

    def _record_locked(self, cfg, metrics, operator, eid, legacy_id) -> dict:
        existing = self.store.get(eid)
        migrated = False
        if existing is None and legacy_id in self.store:
            legacy = self.store[legacy_id]
            if json.dumps(legacy.get("config"), sort_keys=True) == \
                    json.dumps(cfg, sort_keys=True):
                # Same experiment recorded under a truncated ID: migrate.
                existing = self.store[eid] = self.store.pop(legacy_id)
                migrated = True
            # else: truncated-ID collision with a different config; the
            # legacy record is left untouched and this experiment gets its
            # own full-hash key instead of being merged into it.
        if existing is not None:
            if json.dumps(existing.get("config"), sort_keys=True) != \
                    json.dumps(cfg, sort_keys=True):
                raise ValueError("experiment_id_collision")
            if json.dumps(existing.get("metrics"), sort_keys=True) != \
                    json.dumps(metrics, sort_keys=True):
                raise ValueError(
                    "experiment already recorded with different metrics (immutable)")
            if migrated or "record_sha256" not in existing:
                # Seal on migration / first re-record of a pre-seal record;
                # this binds current contents, it does not authenticate
                # whatever happened before the seal existed.
                existing["record_sha256"] = _record_seal(eid, existing)
                self._persist()
            return {"experiment_id": eid,
                    "experiment_id_version": EXPERIMENT_ID_VERSION,
                    "legacy_experiment_id": legacy_id,
                    "reproducible": True, "persisted": True,
                    "already_recorded": True,
                    "live_trading_authorized": False}
        record = {"config": copy.deepcopy(cfg),
                  "metrics": copy.deepcopy(metrics),
                  "operator": operator, "recorded_at": time.time()}
        record["record_sha256"] = _record_seal(eid, record)
        self.store[eid] = record
        self._persist()
        return {"experiment_id": eid,
                "experiment_id_version": EXPERIMENT_ID_VERSION,
                "legacy_experiment_id": legacy_id,
                "reproducible": True, "persisted": True,
                "already_recorded": False, "live_trading_authorized": False}

    def get(self, eid: str):
        with self._locked():
            self._reload()
            key = _resolve_key(self.store, eid)
            record = self.store.get(key) if key is not None else None
            return copy.deepcopy(record) if record is not None else None

    def list(self):
        with self._locked():
            self._reload()
            return sorted(self.store.keys())
