"""#392 Production feature lineage with versioning."""
import hashlib, json
def feature_lineage(name: str, inputs: dict, transform: str, version: int = 1) -> dict:
    blob = json.dumps({"name": name, "inputs": inputs, "transform": transform, "version": version}, sort_keys=True)
    return {"hash": hashlib.sha256(blob.encode()).hexdigest(), "version": version, "name": name}
