#!/usr/bin/env python3
"""Validate a process-local peer-trust evidence file.

The file must say the measurement is process-local, that multi-host
measurement is blocked, and that live trading is not authorized. This script
does not run peers and does not accept a multi-host claim.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA = "osiris.peer_trust_evidence.v1"
BLOCKER = "multi-host admission, revocation, and key-rotation measurement"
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


def validate(payload: object) -> list[str]:
    errors = []
    if not isinstance(payload, dict):
        return ["evidence_not_object"]
    required = {
        "schema", "scope", "multi_host_measured", "live_trading_authorized",
        "automatic_routing_enabled", "tests", "blocked",
    }
    if set(payload) != required:
        errors.append("evidence_fields")
    if payload.get("schema") != SCHEMA:
        errors.append("schema")
    if payload.get("scope") != "process-local":
        errors.append("scope")
    if payload.get("multi_host_measured") is not False:
        errors.append("multi_host_measured")
    if payload.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized")
    if payload.get("automatic_routing_enabled") is not False:
        errors.append("automatic_routing_enabled")
    tests = payload.get("tests")
    if not isinstance(tests, list) or not tests or any(not isinstance(item, str) or not item for item in tests):
        errors.append("tests")
    blocked = payload.get("blocked")
    if not isinstance(blocked, list) or not blocked:
        errors.append("blocked")
    else:
        found = False
        for item in blocked:
            if not isinstance(item, dict):
                errors.append("blocked_item")
                continue
            if item.get("item") != BLOCKER:
                continue
            found = True
            if item.get("status") != "BLOCKED" or item.get("owner") != "external/human":
                errors.append("blocked_status")
            unblock = item.get("unblock")
            if not isinstance(unblock, list) or len(unblock) < 4 or any(not isinstance(step, str) or not step for step in unblock):
                errors.append("unblock")
        if not found:
            errors.append("multi_host_blocker_missing")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args(argv)
    try:
        payload = _load_evidence(args.evidence)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        print(json.dumps({"ok": False, "errors": ["unreadable:" + type(exc).__name__]}))
        return 1
    errors = validate(payload)
    print(json.dumps({"ok": not errors, "errors": errors, "live_trading_authorized": False}))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
