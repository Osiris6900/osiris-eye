#!/usr/bin/env python3
"""Capture the blocker for independent-host peer-trust measurement.

This process does not open sockets, does not start nodes, and does not
simulate a passing multi-host run. Without an operator bundle it writes a
BLOCKED record. With a bundle it checks shape only. Shape is not acceptance:
``harness_verified_multi_host`` stays false and the release inventory is not
updated.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

MAX_BUNDLE_BYTES = 1_048_576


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


def _load_bundle(path):
    # Bounded read: never materialise an unbounded bundle file.
    with open(path, "rb") as handle:
        raw = handle.read(MAX_BUNDLE_BYTES + 1)
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("bundle file too large")
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


UNBLOCK = [
    "At least two machines with distinct kernel boot ids; shared-kernel containers do not count.",
    "Same reviewed 40-character commit on each machine and the SHA-256 of osiris-p2p-node. Do not include private keys.",
    "Same revocation authority public key, an explicit allowlist, and OSIRIS_PEER_TRUST_QUARANTINE on durable storage.",
    "Retain sanitized logs for allowlisted admission, a signed revocation that disconnects and blocks reconnect, a higher transport-key epoch that is accepted, and a lower epoch that is rejected.",
    "An independent reviewer accepts the artifact. This harness cannot accept it, and it must not change the 3 evidenced / 14 partial / 3 remaining release inventory.",
]


def blocker(missing: list[str]) -> dict:
    return {
        "schema": "osiris.peer_trust_multihost.v1",
        "status": "BLOCKED",
        "blocker_class": "external/human",
        "measurement_executed_by_harness": False,
        "harness_verified_multi_host": False,
        "multi_host_measured": False,
        "live_trading_authorized": False,
        "release_gate_updated": False,
        "accepted": False,
        "missing": missing,
        "unblock": UNBLOCK,
    }


def _nonempty_str(value: object, limit: int = 256) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= limit and value.strip() == value


def validate_bundle(payload: object) -> list[str]:
    missing = []
    if not isinstance(payload, dict):
        return ["bundle_not_object"]
    if payload.get("schema") != "osiris.peer_trust_multihost_bundle.v1":
        missing.append("schema")
    if payload.get("simulated") is not False:
        missing.append("simulated")
    if payload.get("live_trading_authorized") is not False:
        missing.append("live_trading_authorized")
    commit = payload.get("commit")
    if not isinstance(commit, str) or len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        missing.append("commit")
    hosts = payload.get("hosts")
    if not isinstance(hosts, list) or len(hosts) < 2:
        missing.append("hosts")
        return missing
    boots = []
    for host in hosts:
        if not isinstance(host, dict):
            missing.append("host")
            continue
        boot = host.get("boot_id")
        binary = host.get("binary_sha256")
        if not _nonempty_str(boot, 128):
            missing.append("boot_id")
        else:
            boots.append(boot)
        if not isinstance(binary, str) or len(binary) != 64 or any(char not in "0123456789abcdef" for char in binary):
            missing.append("binary_sha256")
        if not _nonempty_str(host.get("peer_id"), 128):
            missing.append("peer_id")
    if len(set(boots)) < 2:
        missing.append("distinct_boot_ids")
    checks = payload.get("checks")
    expected = {"admission", "revocation_disconnect", "key_rotation_accepted", "key_rollback_rejected"}
    if not isinstance(checks, dict) or set(checks) != expected or any(value is not True for value in checks.values()):
        missing.append("checks")
    attestation = payload.get("operator_attestation")
    if not isinstance(attestation, dict) or not _nonempty_str(attestation.get("name"), 128) or not _nonempty_str(attestation.get("statement"), 2000):
        missing.append("operator_attestation")
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.bundle is None:
        document = blocker(["operator_bundle"])
        status = 2
    else:
        try:
            payload = _load_bundle(args.bundle)
        except (OSError, UnicodeError, ValueError, RecursionError):
            document = blocker(["unreadable_bundle"])
            status = 2
        else:
            missing = validate_bundle(payload)
            document = blocker(missing)
            if not missing:
                document["status"] = "operator_bundle_shape_ok_not_accepted"
                document["missing"] = []
                status = 0
            else:
                status = 2
    encoded = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if args.output is None:
        print(encoded, end="")
    else:
        args.output.write_text(encoded, encoding="utf-8")
        print(json.dumps({"wrote": str(args.output), "status": document["status"], "accepted": False}))
    return status


if __name__ == "__main__":
    sys.exit(main())
