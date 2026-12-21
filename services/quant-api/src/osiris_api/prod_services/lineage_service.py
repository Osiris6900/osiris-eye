"""#392 Feature lineage hash with versioning (provenance primitive)."""
import hashlib
import json


def feature_lineage(name: str, inputs: dict, transform: str, version: int = 1) -> dict:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name required")
    if not isinstance(transform, str) or not transform.strip():
        raise ValueError("transform required")
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a dict")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("version must be an integer >= 1")
    blob = json.dumps({"name": name, "inputs": inputs,
                       "transform": transform, "version": version}, sort_keys=True)
    return {"hash": hashlib.sha256(blob.encode()).hexdigest(),
            "version": version, "name": name, "live_trading_authorized": False}
