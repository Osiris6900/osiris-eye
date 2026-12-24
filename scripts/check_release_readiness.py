"""Fail-closed release evidence gate for P2P, security and paper execution."""
from __future__ import annotations
import json
import re
import sys
from pathlib import Path

REQUIRED = ("p2p_multi_host_soak", "p2p_outage_recovery", "ci_action_pinning", "dependency_audit", "paper_ledger_reconciliation")


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real commit SHA or artifact SHA-256; it must not pass this gate."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _is_digest(value, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value)) \
        and not _is_filler_hex(value)


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def loads(text):
    """JSON with duplicate keys rejected instead of last-value-wins."""
    return json.loads(text, object_pairs_hook=_unique_object)

def assess(evidence: dict) -> dict:
    if not isinstance(evidence, dict) or evidence.get("schema") != "osiris.release_evidence.v1":
        raise ValueError("invalid release evidence schema")
    checks = evidence.get("checks")
    if not isinstance(checks, dict):
        raise ValueError("checks must be an object")
    missing = [name for name in REQUIRED if checks.get(name) is not True]
    # #371: bare booleans, or a record that enables live trading, can never
    # be "ready"; bind to a candidate and hashed retained artifacts.
    if evidence.get("live_trading_authorized") is not False:
        missing.append("live_trading_authorized_false")
    candidate = evidence.get("candidate_commit")
    if not _is_digest(candidate, re.compile(r"[0-9a-f]{40}")):
        missing.append("candidate_commit")
    digests = evidence.get("artifact_sha256s")
    if (not isinstance(digests, list) or not digests
            or any(not _is_digest(d, re.compile(r"[0-9a-f]{64}")) for d in digests)
            or len(set(digests)) != len(digests)):
        missing.append("artifact_sha256s")
    return {"ready": not missing, "missing": missing, "scope": "paper_and_network_only",
            "live_trading_authorized": False}

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/check_release_readiness.py evidence.json")
    try:
        report = assess(loads(Path(sys.argv[1]).read_text()))
    except (OSError, ValueError) as exc:
        print(json.dumps({"ready": False, "missing": [str(exc)],
                          "live_trading_authorized": False},
                         sort_keys=True))
        raise SystemExit(1)
    print(json.dumps(report, sort_keys=True))
    raise SystemExit(0 if report["ready"] else 1)
