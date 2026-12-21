"""#397 State reconciliation with an audit hash over both states.

The audit hash covers the canonicalised states as well as the diff, so two
different state pairs that happen to share a diff do not share an audit hash.
"""
import hashlib
import json
import time

from ..research_lab.reconcile import diff as _diff


def reconcile(a: dict, b: dict, operator: str) -> dict:
    if not isinstance(operator, str) or not operator.strip():
        raise ValueError("operator required")
    result = _diff(a, b)
    try:
        canonical = json.dumps({"a": a, "b": b, "diff": result}, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError("states must be JSON-serialisable for audit hashing") from exc
    audit = {"reconciled_at": time.time(), "operator": operator,
             "hash": hashlib.sha256(canonical.encode()).hexdigest()}
    return {**result, "audit": audit, "live_execution": False,
            "live_trading_authorized": False}
