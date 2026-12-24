#!/usr/bin/env python3
"""Fail if the P2P reviewer scope pack claims a review or accepts T06.

The pack is a map for a future reviewer. This check only confirms that the
map still says no review has been commissioned. It does not appoint anyone.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "docs" / "P2P_REVIEWER_SCOPE_PACK.json"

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
# Every crypto-bearing surface a #323 reviewer must be pointed at. The pack
# itself must list each path (not merely have it exist on disk), so the map
# cannot silently shrink back to the Rust envelope alone: the Python E2EE /
# identity implementation, the paper-signal HMAC contract, the receipt
# bridge, the fuzz harness, and the vendored-crate disposition are all in
# scope. Removing one is a deliberate, reviewed change to this set.
REQUIRED_READ_FIRST = {
    "docs/security-review-commission-scope.md",
    "docs/security-reviewer-intake-checklist.md",
    "docs/external-packets/323-380-reviewer-commissioning-packet.md",
    "docs/release/T06_EXTERNAL_CRYPTO_AUDIT_INTAKE.md",
    "docs/P2P_SECURITY_MODEL.md",
    "docs/P2P_TRANSPORT_THREAT_MODEL.md",
    "docs/P2P_RESILIENCE.md",
    "docs/P2P_DEPENDENCY_REVIEW.md",
    "docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md",
    "services/p2p-node/vendor/netlink-packet-core/VENDOR.md",
}
REQUIRED_CODE = {
    "services/p2p-node/src/e2ee.rs",
    "services/quant-api/src/osiris_api/p2p_e2ee.py",
    "services/quant-api/src/osiris_api/p2p_identity.py",
    "services/p2p-node/src/delivery_receipt.rs",
    "services/p2p-node/src/verified_receipt_bridge.rs",
    "services/p2p-node/src/revocation.rs",
    "services/p2p-node/src/peer_auth.rs",
    "services/p2p-node/src/peer_trust.rs",
    "services/p2p-node/src/peer_key_store.rs",
    "services/p2p-node/src/paper_signal.rs",
    "services/quant-api/src/osiris_api/paper_integration.py",
    "services/p2p-node/src/wire_decode.rs",
    "services/p2p-node/fuzz/fuzz_targets/decode_encrypted_envelope.rs",
    "services/p2p-node/src/main.rs",
    "services/p2p-node/src/bin/relay.rs",
    "services/p2p-node/Cargo.toml",
    "services/p2p-node/Cargo.lock",
    "services/p2p-node/vendor/netlink-packet-core/SHA256SUMS",
}
REQUIRED_PATHS = REQUIRED_READ_FIRST | REQUIRED_CODE
REQUIRED_COMMAND_FRAGMENTS = {
    "check_external_crypto_review_intake",
    "check_t01_residual",
    "check_reviewer_scope_pack",
    "test_p2p_e2ee",
}
# Claims that were true once and must not creep back as current fact.
STALE_CLAIMS = ("paste 1.0.15 / RUSTSEC-2024-0436 remains", "in_flight_scaffolding")
PACK_FIELDS = {
    "schema", "status", "t06_accepted", "independent_review_performed",
    "live_trading_authorized", "trackers", "gate", "reviewer",
    "blocked_until", "read_first", "code", "commands", "does_not_prove",
}


def evaluate(pack: dict, root: Path) -> dict:
    failures: list[str] = []
    if pack.get("schema") != "osiris.p2p-reviewer-scope-pack.v1":
        failures.append("invalid_schema")
    if pack.get("status") != "not_commissioned":
        failures.append("status_must_stay_not_commissioned")
    if pack.get("t06_accepted") is not False:
        failures.append("t06_must_stay_unaccepted")
    if pack.get("independent_review_performed") is not False:
        failures.append("review_must_stay_unperformed")
    if pack.get("live_trading_authorized") is not False:
        failures.append("live_trading_must_stay_disabled")
    reviewer = pack.get("reviewer")
    if not isinstance(reviewer, dict):
        failures.append("missing_reviewer")
    else:
        if reviewer.get("organization") is not None or reviewer.get("lead") is not None:
            failures.append("reviewer_identity_belongs_in_the_intake_after_commissioning")
        if reviewer.get("independence_attested") is not False or reviewer.get("conflicts_disclosed") is not False:
            failures.append("attestations_belong_in_the_intake_after_commissioning")
    if not isinstance(pack, dict) or set(pack) != PACK_FIELDS:
        failures.append("invalid_pack_shape")
    if pack.get("trackers") != ["#323", "#380", "#405"] or pack.get("gate") != "T06":
        failures.append("trackers_or_gate_changed")
    blocked = pack.get("blocked_until")
    if not isinstance(blocked, list) or len(blocked) < 4 or not all(
        isinstance(item, str) and item.strip() for item in blocked
    ):
        failures.append("blocked_requirements_missing")
    read_first = pack.get("read_first")
    if not isinstance(read_first, list) or not all(
        isinstance(item, str) for item in read_first
    ):
        failures.append("invalid_read_first")
        read_first = []
    if len(read_first) != len(set(read_first)):
        failures.append("duplicate_read_first_paths")
    if not REQUIRED_READ_FIRST.issubset(read_first):
        failures.append(
            "read_first_incomplete:"
            + ",".join(sorted(REQUIRED_READ_FIRST - set(read_first)))
        )
    code = pack.get("code")
    if not isinstance(code, list) or not all(
        isinstance(item, dict) and set(item) == {"path", "question"}
        and isinstance(item["path"], str)
        and isinstance(item["question"], str) and item["question"].strip()
        for item in code
    ):
        failures.append("invalid_code_entries")
        code = [item for item in code if isinstance(item, dict)] \
            if isinstance(code, list) else []
    code_paths = [item["path"] for item in code if isinstance(item.get("path"), str)]
    if len(code_paths) != len(set(code_paths)):
        failures.append("duplicate_code_paths")
    if not REQUIRED_CODE.issubset(code_paths):
        failures.append(
            "code_inventory_incomplete:"
            + ",".join(sorted(REQUIRED_CODE - set(code_paths)))
        )
    commands = pack.get("commands")
    if not isinstance(commands, list) or not all(
        isinstance(item, str) and item.strip() for item in commands
    ) or not all(
        any(fragment in command for command in commands)
        for fragment in REQUIRED_COMMAND_FRAGMENTS
    ):
        failures.append("commands_incomplete")
    does_not_prove = pack.get("does_not_prove")
    if not isinstance(does_not_prove, list) or len(does_not_prove) < 4:
        failures.append("does_not_prove_missing")
    if any(claim in json.dumps(pack) for claim in STALE_CLAIMS):
        failures.append("stale_claim_in_pack")
    paths = set(read_first) | set(code_paths)
    missing = sorted(path for path in paths if not (root / path).is_file())
    if missing:
        failures.append("missing_paths:" + ",".join(missing))
    if failures:
        raise ValueError("; ".join(failures))
    return {
        "schema": "osiris.reviewer-scope-pack-check.v1",
        "pack_status": "not_commissioned",
        "t06_accepted": False,
        "independent_review_performed": False,
        "live_trading_authorized": False,
        "paths_checked": len(paths),
        "boundary": "pack_has_not_commissioned_a_review",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, default=PACK)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        result = evaluate(_load_evidence(args.pack), args.root)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"BLOCK: {exc}")
        return 1
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if result["t06_accepted"] or result["independent_review_performed"] or result["live_trading_authorized"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
