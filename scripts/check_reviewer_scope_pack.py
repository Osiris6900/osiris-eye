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
REQUIRED_PATHS = {
    "docs/security-review-commission-scope.md",
    "docs/security-reviewer-intake-checklist.md",
    "docs/P2P_SECURITY_MODEL.md",
    "docs/P2P_RESILIENCE.md",
    "docs/P2P_DEPENDENCY_REVIEW.md",
    "docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md",
    "services/p2p-node/src/e2ee.rs",
    "services/p2p-node/src/delivery_receipt.rs",
    "services/p2p-node/src/revocation.rs",
    "services/p2p-node/src/peer_auth.rs",
    "services/p2p-node/src/peer_key_store.rs",
    "services/p2p-node/src/main.rs",
    "services/p2p-node/src/bin/relay.rs",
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
    blocked = pack.get("blocked_until")
    if not isinstance(blocked, list) or len(blocked) < 4:
        failures.append("blocked_requirements_missing")
    paths = set(REQUIRED_PATHS)
    for item in pack.get("read_first") or []:
        if isinstance(item, str):
            paths.add(item)
    for item in pack.get("code") or []:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            paths.add(item["path"])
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
        result = evaluate(json.loads(args.pack.read_text()), args.root)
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
