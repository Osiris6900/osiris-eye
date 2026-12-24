"""#400 reproducible experiment registry keyed by config hash.

Experiment IDs are the full SHA-256 of the canonical config (v2). The
pre-R3 ID truncated the hash to 16 hex chars (64 bits), where birthday
collisions merge distinct experiments; ``legacy_experiment_id`` (that
prefix) is still returned and accepted for lookup only when unambiguous.

Immutable: re-recording the same config with identical metrics is idempotent,
but different metrics for an existing experiment id raise instead of silently
overwriting the earlier record (the control-plane registry is the durable
store; this primitive must not contradict its immutability contract).

Each record carries ``record_sha256`` sealing config+metrics+timestamp
(like the prod-services registry): ``get`` re-verifies it, so metrics
mutated behind the registry's back are refused instead of served as the
immutable experiment. Unkeyed seal = tamper evidence, not provenance.
"""
import copy
import hashlib
import json
import math
import time
from typing import Dict, Optional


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
    if isinstance(value, int) and not isinstance(value, bool) \
            and value.bit_length() > 1024:
        # A >4300-digit int crashes json.dumps (int_max_str_digits)
        # instead of being rejected as invalid config/metrics.
        raise ValueError("config/metrics integer too large")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("config/metrics must be JSON data")


EXPERIMENT_ID_VERSION = 2
_LEGACY_ID_LEN = 16


def experiment_id_for(cfg: dict) -> str:
    """Full SHA-256 of the canonical config.

    Canonicalize here, not only in ``record``: raw ``json.dumps`` coerces
    int keys to strings and tuples to arrays, so ``{1: "a"}`` collided with
    ``{"1": "a"}`` and ``{"x": (1,)}`` with ``{"x": [1]}`` for any direct
    caller, merging distinct experiments under one immutable ID. IDs for
    already-valid configs are unchanged.
    """
    if not isinstance(cfg, dict) or not cfg:
        # record()/get() already refuse an empty config; minting the
        # well-known hash-of-{} ID here let a direct caller (or the
        # promotion route) present a reproducible experiment identity
        # for a config that can never be recorded.
        raise ValueError("config must be a non-empty dict")
    return hashlib.sha256(
        json.dumps(_canonical(cfg), sort_keys=True).encode()).hexdigest()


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


def _record_seal(eid: str, record: dict) -> str:
    body = {"experiment_id": eid, "config": record["config"],
            "metrics": record["metrics"],
            "recorded_at": record["recorded_at"]}
    return hashlib.sha256(
        json.dumps(_canonical(body), sort_keys=True).encode()).hexdigest()


class ExperimentRegistry:
    def __init__(self) -> None:
        self.store: Dict[str, dict] = {}

    @staticmethod
    def _id(cfg: dict) -> str:
        return experiment_id_for(cfg)

    def record(self, cfg: dict, metrics: dict) -> dict:
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("config must be a non-empty dict")
        if not isinstance(metrics, dict) or not metrics:
            raise ValueError("metrics must be a non-empty dict")
        cfg, metrics = _canonical(cfg), _canonical(metrics)
        for name, part in (("config", cfg), ("metrics", metrics)):
            if len(json.dumps(part, sort_keys=True).encode()) > 262144:
                raise ValueError(f"{name} exceeds 262144 bytes")
        eid = self._id(cfg)
        legacy_id = eid[:_LEGACY_ID_LEN]
        existing = self.store.get(eid)
        if existing is not None and not isinstance(existing, dict):
            raise ValueError("experiment_record_tampered")
        if existing is None and legacy_id in self.store:
            legacy = self.store[legacy_id]
            if not isinstance(legacy, dict):
                raise ValueError("experiment_record_tampered")
            if json.dumps(legacy.get("config"), sort_keys=True) == \
                    json.dumps(cfg, sort_keys=True):
                # Check immutability BEFORE migrating: a conflicting
                # re-record must leave the store exactly as it was.
                if json.dumps(legacy.get("metrics"), sort_keys=True) != \
                        json.dumps(metrics, sort_keys=True):
                    raise ValueError(
                        "experiment already recorded with different metrics (immutable)")
                # A sealed legacy record must verify under its legacy
                # key before migration; an unsealed one is the pre-seal
                # format and migrates only because the caller just
                # re-supplied identical config+metrics above.
                if isinstance(legacy, dict) \
                        and legacy.get("record_sha256") is not None:
                    try:
                        sealed = legacy["record_sha256"] == \
                            _record_seal(legacy_id, legacy)
                    except (KeyError, ValueError, TypeError):
                        sealed = False
                    if not sealed:
                        raise ValueError("experiment_record_tampered")
                # Same experiment recorded under a truncated ID: migrate.
                # Reseal under the full ID: carrying the legacy-key seal
                # over made every migrated record fail get() as tampered.
                existing = self.store[eid] = self.store.pop(legacy_id)
                existing["record_sha256"] = _record_seal(eid, existing)
            # else: truncated-ID collision with a different config; the
            # legacy record is left untouched and this experiment gets its
            # own full-hash key instead of being merged into it.
        if existing is not None:
            if json.dumps(existing.get("config"), sort_keys=True) != \
                    json.dumps(cfg, sort_keys=True):
                raise ValueError("experiment_id_collision")
            # Canonical comparison: {"m": True} is not {"m": 1}.
            if json.dumps(existing["metrics"], sort_keys=True) != \
                    json.dumps(metrics, sort_keys=True):
                raise ValueError(
                    "experiment already recorded with different metrics (immutable)")
            # Never reseal an existing full-ID record: deleting the
            # seal after mutating metrics, then re-recording the
            # mutated metrics, laundered them into a sealed record.
            try:
                sealed = existing.get("record_sha256") == \
                    _record_seal(eid, existing)
            except (KeyError, ValueError, TypeError, AttributeError):
                sealed = False
            if not sealed:
                raise ValueError("experiment_record_tampered")
            return {"experiment_id": eid,
                    "experiment_id_version": EXPERIMENT_ID_VERSION,
                    "legacy_experiment_id": legacy_id,
                    "reproducible": True,
                    "already_recorded": True,
                    "recorded_at": existing["recorded_at"],
                    "live_trading_authorized": False}
        recorded_at = time.time()
        record = {"config": copy.deepcopy(cfg),
                  "metrics": copy.deepcopy(metrics),
                  "recorded_at": recorded_at}
        record["record_sha256"] = _record_seal(eid, record)
        self.store[eid] = record
        return {"experiment_id": eid,
                "experiment_id_version": EXPERIMENT_ID_VERSION,
                "legacy_experiment_id": legacy_id,
                "reproducible": True,
                "already_recorded": False, "recorded_at": recorded_at,
                "live_trading_authorized": False}

    def get(self, eid: str) -> Optional[dict]:
        key = _resolve_key(self.store, eid)
        record = self.store.get(key) if key is not None else None
        if record is None:
            return None
        # The store is a plain dict; if a record was mutated behind the
        # registry's back its config no longer hashes to its ID and it
        # must not be served as the immutable experiment it claims to be.
        config = record.get("config") if isinstance(record, dict) else None
        if not isinstance(config, dict) or not config:
            raise ValueError("experiment_record_tampered")
        full_id = experiment_id_for(config)
        if full_id != key and full_id[:_LEGACY_ID_LEN] != key:
            raise ValueError("experiment_record_tampered")
        metrics = record.get("metrics")
        recorded_at = record.get("recorded_at")
        if not isinstance(metrics, dict) or not metrics \
                or isinstance(recorded_at, bool) \
                or not isinstance(recorded_at, (int, float)) \
                or (isinstance(recorded_at, float)
                    and not math.isfinite(recorded_at)):
            raise ValueError("experiment_record_tampered")
        seal = record.get("record_sha256")
        if seal is None and len(key) == 64:
            # A v2 (full-ID) record is always sealed at record() time;
            # a missing seal means it was stripped, so mutated metrics
            # must not be served. Pre-seal records exist only under a
            # legacy 16-char key and migrate via record().
            raise ValueError("experiment_record_tampered")
        if seal is not None:
            try:
                valid = seal == _record_seal(key, record)
            except (KeyError, ValueError, TypeError):
                valid = False
            if not valid:
                raise ValueError("experiment_record_tampered")
        return copy.deepcopy(record)
