"""#400 reproducible experiment registry keyed by config hash.

Immutable: re-recording the same config with identical metrics is idempotent,
but different metrics for an existing experiment id raise instead of silently
overwriting the earlier record (the control-plane registry is the durable
store; this primitive must not contradict its immutability contract).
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
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("config/metrics must be JSON data")


class ExperimentRegistry:
    def __init__(self) -> None:
        self.store: Dict[str, dict] = {}

    @staticmethod
    def _id(cfg: dict) -> str:
        return hashlib.sha256(
            json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]

    def record(self, cfg: dict, metrics: dict) -> dict:
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("config must be a non-empty dict")
        if not isinstance(metrics, dict):
            raise ValueError("metrics must be a dict")
        cfg, metrics = _canonical(cfg), _canonical(metrics)
        eid = self._id(cfg)
        existing = self.store.get(eid)
        if existing is not None:
            # Canonical comparison: {"m": True} is not {"m": 1}.
            if json.dumps(existing["metrics"], sort_keys=True) != \
                    json.dumps(metrics, sort_keys=True):
                raise ValueError(
                    "experiment already recorded with different metrics (immutable)")
            return {"experiment_id": eid, "reproducible": True,
                    "already_recorded": True,
                    "recorded_at": existing["recorded_at"],
                    "live_trading_authorized": False}
        recorded_at = time.time()
        self.store[eid] = {"config": copy.deepcopy(cfg),
                           "metrics": copy.deepcopy(metrics),
                           "recorded_at": recorded_at}
        return {"experiment_id": eid, "reproducible": True,
                "already_recorded": False, "recorded_at": recorded_at,
                "live_trading_authorized": False}

    def get(self, eid: str) -> Optional[dict]:
        record = self.store.get(eid)
        return copy.deepcopy(record) if record is not None else None
