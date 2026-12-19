"""#397 Production reconciliation with audit trail."""
import hashlib, json, time
def reconcile(a: dict, b: dict, operator: str) -> dict:
    keys = set(a) | set(b)
    diff = {"only_a": sorted(k for k in keys if k not in b),
            "only_b": sorted(k for k in keys if k not in a),
            "conflict": sorted(k for k in keys if k in a and k in b and a[k] != b[k])}
    audit = {"reconciled_at": time.time(), "operator": operator,
             "hash": hashlib.sha256(json.dumps(diff, sort_keys=True).encode()).hexdigest()}
    return {**diff, "audit": audit, "live_execution": False}
