"""#400 Experiment registry with JSON persistence.

Immutable like the control-plane registry: same config + same metrics is
idempotent, different metrics raise. Writes are atomic (tmp + replace) and a
corrupt store fails closed instead of being silently overwritten.
"""
import copy
import hashlib
import json
import math
import os
import time
from pathlib import Path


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


class ProductionExperimentRegistry:
    def __init__(self, path: str = None):
        self.path = Path(path or os.getenv("OSIRIS_EXPERIMENT_DB", "./experiments.json"))
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text())
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"experiment store unreadable/corrupt: {self.path}") from exc
            if not isinstance(loaded, dict):
                raise ValueError("experiment store must contain a JSON object")
            self.store = loaded
        else:
            self.store = {}

    def _persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.store, indent=2, sort_keys=True))
        os.replace(tmp, self.path)

    def record(self, cfg: dict, metrics: dict, operator: str) -> dict:
        if not isinstance(cfg, dict) or not cfg:
            raise ValueError("config must be a non-empty dict")
        if not isinstance(metrics, dict):
            raise ValueError("metrics must be a dict")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("operator required")
        cfg, metrics = _canonical(cfg), _canonical(metrics)
        eid = hashlib.sha256(
            json.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
        existing = self.store.get(eid)
        if existing is not None:
            if json.dumps(existing.get("metrics"), sort_keys=True) != \
                    json.dumps(metrics, sort_keys=True):
                raise ValueError(
                    "experiment already recorded with different metrics (immutable)")
            return {"experiment_id": eid, "reproducible": True, "persisted": True,
                    "already_recorded": True,
                    "live_trading_authorized": False}
        self.store[eid] = {"config": copy.deepcopy(cfg),
                           "metrics": copy.deepcopy(metrics),
                           "operator": operator, "recorded_at": time.time()}
        self._persist()
        return {"experiment_id": eid, "reproducible": True, "persisted": True,
                "already_recorded": False, "live_trading_authorized": False}

    def get(self, eid: str):
        record = self.store.get(eid)
        return copy.deepcopy(record) if record is not None else None

    def list(self):
        return sorted(self.store.keys())
