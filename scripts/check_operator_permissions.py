"""Minimal fail-closed operator authorization contract for control-centre design.

Offline validation only; production authentication must verify identity and
roles server-side. A frontend check alone is not authorization.

The RBAC tables are canonical in ``osiris_api.admin_centre`` (issue #180) and
re-exported here so this offline contract and the live admin API can never
drift apart.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "services" / "quant-api" / "src"))

from osiris_api.admin_centre import DANGEROUS, PERMISSIONS, authorize  # noqa: E402,F401

MAX_EVIDENCE_BYTES = 1_048_576


def _unique_object(pairs):
    # Duplicate JSON keys must not launder a failing field into a passing
    # one (json.loads silently keeps the last value).
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _load_evidence(path):
    # Bounded read: never materialise an unbounded evidence file.
    with open(path, "rb") as handle:
        raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence file too large")
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)

MAX_REQUESTS = 10_000


def check_requests(requests):
    if not isinstance(requests, list) or not requests:
        return {"passed": False,
                "errors": ["requests must be a non-empty array"]}
    if len(requests) > MAX_REQUESTS:
        return {"passed": False,
                "errors": ["requests exceeds maximum count"]}
    decisions = []
    for item in requests:
        if not isinstance(item, dict):
            decisions.append(False); continue
        decisions.append(authorize(item.get("role"), item.get("action"), item.get("authenticated")))
    return {"passed": True, "allowed": decisions, "denied_count": decisions.count(False)}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("requests", type=Path)
    a = p.parse_args(argv)
    try:
        result = check_requests(_load_evidence(a.requests))
    except (OSError, ValueError) as exc:
        # Malformed/missing evidence is a failed check with a JSON
        # verdict, never a traceback a CI gate might misread.
        result = {"passed": False, "errors": [str(exc)],
                  "allowed": [], "denied_count": 0}
    print(json.dumps(result))
    # A checker that always exits 0 cannot gate anything in CI.
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
