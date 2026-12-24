"""Fail-closed metadata gate for a final-candidate P2P release record.

Usage: python scripts/check_p2p_release_evidence.py evidence.json
No network access or credentials are needed. This validates evidence shape,
not the authenticity of an independent-host run or the contents of its logs.
Repeated-block filler digests (``aaaa…``/``abab…``), a bare or placeholder
workflow URL, case-variant host IDs, an unbounded duration, and duplicate
JSON keys (last-value-wins laundering) are rejected, never passed.
"""
import argparse
import json
import re
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
WORKFLOW_URL = re.compile(
    r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/"
    r"([A-Za-z0-9][A-Za-z0-9._-]*)/actions/runs/([0-9]+)$")
MAX_DURATION_SECONDS = 366 * 24 * 3600


def _is_filler_hex(value) -> bool:
    """Repeated-block hex is template filler, never a real SHA/digest."""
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


def check(record):
    errors = []
    def require(condition, message):
        if not condition:
            errors.append(message)
    require(isinstance(record, dict), "record must be an object")
    if not isinstance(record, dict):
        return errors
    require(_is_digest(record.get("commit_sha"), SHA),
            "valid commit_sha required")
    require(record.get("clean_checkout") is True, "clean_checkout must be true")
    require(record.get("test_passed") is True, "test_passed must be true")
    duration = record.get("duration_seconds")
    require(isinstance(duration, int) and not isinstance(duration, bool)
            and 60 <= duration <= MAX_DURATION_SECONDS,
            "sustained test duration >=60 seconds required")
    require(record.get("topology") in ("two_independent_hosts", "three_independent_hosts"), "independent-host topology required")
    hosts = record.get("hosts")
    require(isinstance(hosts, list), "hosts must be a list")
    if isinstance(hosts, list):
        expected = 2 if record.get("topology") == "two_independent_hosts" else 3
        require(len(hosts) == expected, "host count does not match topology")
        ids = [h.get("host_id") for h in hosts if isinstance(h, dict)]
        # "HostA"/"hosta" (and padded spellings) are one host, not two
        # independent hosts.
        require(len(ids) == len(hosts) and all(isinstance(i, str) and i.strip() for i in ids) and len({i.strip().casefold() for i in ids if isinstance(i, str)}) == len(ids), "host IDs must be nonempty and distinct")
        require(all(isinstance(h, dict) and _is_digest(h.get("binary_sha256"), DIGEST) for h in hosts), "each host requires binary_sha256")
    require(_is_digest(record.get("payload_sha256"), DIGEST),
            "payload_sha256 required")
    require(record.get("recipient_digest_matched") is True, "recipient digest proof required")
    if record.get("topology") == "three_independent_hosts":
        require(record.get("nonrecipient_discarded") is True, "nonrecipient discard proof required")
    url = record.get("workflow_url")
    match = WORKFLOW_URL.fullmatch(url) if isinstance(url, str) else None
    require(match is not None
            and match.group(1).casefold() not in ("example", "placeholder")
            and int(match.group(3)) > 0,
            "GitHub workflow URL required")
    return errors

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        record = loads(args.evidence.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(json.dumps({"passed": False, "errors": [str(exc)]}))
        return 1
    errors = check(record)
    print(json.dumps({"passed": not errors, "errors": errors}))
    return int(bool(errors))

if __name__ == "__main__":
    raise SystemExit(main())
