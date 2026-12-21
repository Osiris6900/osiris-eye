"""#400 Experiment registry with JSON persistence.

Immutable like the control-plane registry: same config + same metrics is
idempotent, different metrics raise. Writes are atomic (tmp + replace) and a
corrupt store fails closed instead of being silently overwritten.

Experiment IDs are the full SHA-256 of the canonical config (v2). The
pre-R3 ID truncated the hash to 16 hex chars (64 bits), where birthday
collisions merge distinct experiments. Stores keyed by truncated IDs are
migrated on re-record of the same config; a truncated key whose config
differs is a collision and is never merged into. ``legacy_experiment_id``
(the old prefix) is still returned and accepted for lookup only when
unambiguous.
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


def experiment_id_for(cfg: dict) -> str:
    return hashlib.sha256(
        json.dumps(cfg, sort_keys=True).encode()).hexdigest()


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

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            loaded = json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            # No filesystem path in the message: it reaches HTTP clients
            # through the router's 422 detail.
            raise ValueError("experiment store unreadable/corrupt") from exc
        if not isinstance(loaded, dict):
            raise ValueError("experiment store must contain a JSON object")
        return loaded

    @contextmanager
    def _locked(self):
        """Serialize read-modify-write across threads and processes.

        The router builds a fresh registry per request, so without this
        two concurrent records each loaded the old store, and the second
        persist silently dropped the first (or overwrote an immutable
        record with different metrics). The fixed tmp name also let
        writers clobber each other's staging file.
        """
        key = str(self.path.resolve())
        with _PATH_LOCKS_GUARD:
            lock = _PATH_LOCKS.setdefault(key, threading.RLock())
        with lock:
            handle = None
            if fcntl is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                handle = open(self.path.with_suffix(
                    self.path.suffix + ".lock"), "a+")
                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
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

    def record(self, cfg: dict, metrics: dict, operator: str) -> dict:
        with self._locked():
            # Re-read under the lock: another writer may have recorded
            # since this instance was constructed.
            self.store = self._load()
            return self._record_locked(cfg, metrics, operator)

    def _record_locked(self, cfg: dict, metrics: dict, operator: str) -> dict:
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("config must be a non-empty dict")
        if not isinstance(metrics, dict):
            raise ValueError("metrics must be a dict")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("operator required")
        cfg, metrics = _canonical(cfg), _canonical(metrics)
        eid = experiment_id_for(cfg)
        legacy_id = eid[:_LEGACY_ID_LEN]
        existing = self.store.get(eid)
        migrated = False
        if existing is None and legacy_id in self.store:
            legacy = self.store[legacy_id]
            if isinstance(legacy, dict) and \
                    json.dumps(legacy.get("config"), sort_keys=True) == \
                    json.dumps(cfg, sort_keys=True):
                # Same experiment recorded under a truncated ID: migrate.
                existing = self.store[eid] = self.store.pop(legacy_id)
                migrated = True
            # else: truncated-ID collision with a different config; the
            # legacy record is left untouched and this experiment gets its
            # own full-hash key instead of being merged into it.
        if existing is not None:
            if not isinstance(existing, dict) or \
                    json.dumps(existing.get("config"), sort_keys=True) != \
                    json.dumps(cfg, sort_keys=True):
                raise ValueError("experiment_id_collision")
            if json.dumps(existing.get("metrics"), sort_keys=True) != \
                    json.dumps(metrics, sort_keys=True):
                raise ValueError(
                    "experiment already recorded with different metrics (immutable)")
            if migrated:
                self._persist()
            return {"experiment_id": eid,
                    "experiment_id_version": EXPERIMENT_ID_VERSION,
                    "legacy_experiment_id": legacy_id,
                    "reproducible": True, "persisted": True,
                    "already_recorded": True,
                    "live_trading_authorized": False}
        self.store[eid] = {"config": copy.deepcopy(cfg),
                           "metrics": copy.deepcopy(metrics),
                           "operator": operator, "recorded_at": time.time()}
        self._persist()
        return {"experiment_id": eid,
                "experiment_id_version": EXPERIMENT_ID_VERSION,
                "legacy_experiment_id": legacy_id,
                "reproducible": True, "persisted": True,
                "already_recorded": False, "live_trading_authorized": False}

    def get(self, eid: str):
        key = _resolve_key(self.store, eid)
        record = self.store.get(key) if key is not None else None
        return copy.deepcopy(record) if record is not None else None

    def list(self):
        return sorted(self.store.keys())
