"""#392 deterministic feature lineage via content hash."""
import hashlib
import json
import math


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


def feature_hash(name: str, inputs: dict, transform: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name required")
    if not isinstance(transform, str) or not transform.strip():
        raise ValueError("transform required")
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a dict")
    inputs = _canonical(inputs)
    blob = json.dumps({"name": name, "inputs": inputs, "transform": transform},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()
