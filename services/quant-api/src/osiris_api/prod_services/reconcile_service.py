"""#397 State reconciliation with an audit hash over both states.

The audit hash covers the canonicalised states, the diff and the operator,
so two different state pairs that happen to share a diff (or the same pair
attributed to a different operator) do not share an audit hash. Non-finite
numbers and non-string keys are rejected by the diff before hashing, so the
hash is never taken over invalid-JSON tokens (``NaN``/``Infinity``) or over
key-coerced states (``{1: x}`` vs ``{"1": x}``).
"""
import hashlib
import json
import time

from ..research_lab.reconcile import diff as _diff


def reconcile(a: dict, b: dict, operator: str) -> dict:
    if (not isinstance(operator, str) or not operator.strip()
            or operator != operator.strip() or len(operator) > 128
            or any(ord(ch) < 32 for ch in operator)):
        raise ValueError("operator required")
    result = _diff(a, b)
    try:
        canonical = json.dumps(
            {"a": a, "b": b, "diff": result, "operator": operator},
            sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("states must be JSON-serialisable for audit hashing") from exc
    audit = {"reconciled_at": time.time(), "operator": operator,
             "hash": hashlib.sha256(canonical.encode()).hexdigest()}
    return {**result, "audit": audit, "live_execution": False,
            "live_trading_authorized": False}
