"""#392 deterministic feature lineage via content hash."""
import hashlib, json
def feature_hash(name: str, inputs: dict, transform: str) -> str:
    if not name or not transform: raise ValueError("name/transform required")
    blob = json.dumps({"name": name, "inputs": inputs, "transform": transform}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()
