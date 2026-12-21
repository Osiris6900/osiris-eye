"""#392 deterministic feature lineage via content hash."""
import hashlib
import json


def feature_hash(name: str, inputs: dict, transform: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name required")
    if not isinstance(transform, str) or not transform.strip():
        raise ValueError("transform required")
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a dict")
    blob = json.dumps({"name": name, "inputs": inputs, "transform": transform},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()
