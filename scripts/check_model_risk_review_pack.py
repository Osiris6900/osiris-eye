#!/usr/bin/env python3
"""Fail-closed check of a model-risk review pack.

A valid pack is still not an independent review. ``independent_review_verified``
and every gate-acceptance flag in the result stay false.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))

from osiris_api.model_risk_review_pack import check_review_pack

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack", type=Path)
    args = parser.parse_args(argv)
    try:
        result = check_review_pack(_load_evidence(args.pack))
    except (OSError, ValueError) as exc:
        result = {
            "pack_valid": False, "failures": [str(exc)],
            "independent_review_verified": False, "gates_accepted": False,
            "t11_accepted": False, "t12_accepted": False, "t13_accepted": False,
            "live_trading_authorized": False,
        }
    print(json.dumps(result, sort_keys=True))
    return 0 if result["pack_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
