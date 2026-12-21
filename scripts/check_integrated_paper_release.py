"""Fail-closed offline integration acceptance gate for OSIRIS paper release.

Consumes independently generated evidence statuses. This is a coordination
check, not proof that tests actually ran or that an external reviewer signed.
No broker connectivity or live trading is enabled.
"""
import argparse
import json
import math
import re
from pathlib import Path

REQUIRED = (
    "p2p_cross_host_passed",
    "crypto_negative_tests_passed",
    "authorized_market_data_passed",
    "paper_reconciliation_passed",
    "risk_kill_switch_passed",
    "operator_rbac_passed",
    "backup_restore_passed",
    "ci_passed",
    "network_partition_recovery_passed",
    "restart_replay_recovery_passed",
    "paper_order_trace_passed",
)

SHA40 = re.compile(r"^[0-9a-f]{40}$")
DIGEST64 = re.compile(r"^[0-9a-f]{64}$")

def validate(record):
    if not isinstance(record, dict):
        return ["integration evidence must be an object"]
    errors = [f"{key} must be true" for key in REQUIRED if record.get(key) is not True]
    # #371: self-asserted booleans are not verifiable third-party artifacts.
    # Bind the claim to a candidate, hashed artifacts, measured RTO/RPO and
    # a named independent paper-only signoff (schema check only -- it does
    # not authenticate the signer).
    if not isinstance(record.get("candidate_commit"), str) or not SHA40.fullmatch(record["candidate_commit"]):
        errors.append("candidate_commit must be a 40-character sha")
    digests = record.get("artifact_sha256s")
    if (not isinstance(digests, list) or not digests
            or any(not isinstance(d, str) or not DIGEST64.fullmatch(d) for d in digests)
            or len(set(digests)) != len(digests)):
        errors.append("artifact_sha256s must be unique SHA-256 digests of retained evidence bytes")
    for key in ("measured_rto_seconds", "measured_rpo_seconds"):
        value = record.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            errors.append(f"{key} must be a finite non-negative measurement")
    signoff = record.get("independent_signoff")
    if not isinstance(signoff, dict) or set(signoff) != {"reviewer", "organization", "decision"}:
        errors.append("independent_signoff record required")
    else:
        for field in ("reviewer", "organization"):
            if not isinstance(signoff[field], str) or len(signoff[field].strip()) < 3:
                errors.append(f"independent_signoff {field} required")
        if signoff["decision"] != "approved_paper_only":
            errors.append("independent_signoff decision must be approved_paper_only")
    if record.get("live_trading_enabled") is not False:
        errors.append("live_trading_enabled must be false")
    if record.get("test_mode") != "paper":
        errors.append("test_mode must be paper")
    if record.get("external_order_count") != 0 or type(record.get("external_order_count")) is not int:
        errors.append("external_order_count must be integer zero")
    return errors

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    errors = validate(json.loads(args.evidence.read_text(encoding="utf-8")))
    print(json.dumps({"passed": not errors, "errors": errors}))
    raise SystemExit(bool(errors))
