"""Fail-closed offline integration acceptance gate for OSIRIS paper release.

Consumes independently generated evidence statuses. This is a coordination
check, not proof that tests actually ran or that an external reviewer signed.
No broker connectivity or live trading is enabled.
"""
import argparse
import json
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

_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_KEYS = set(REQUIRED) | {"commit_sha", "live_trading_enabled",
                         "live_trading_authorized", "test_mode",
                         "external_order_count"}

def validate(record):
    if not isinstance(record, dict):
        return ["integration evidence must be an object"]
    errors = [f"{key} must be true" for key in REQUIRED if record.get(key) is not True]
    if set(record) != _KEYS:
        errors.append("evidence keys must match the exact required set")
    sha = record.get("commit_sha")
    if not isinstance(sha, str) or not _SHA40.fullmatch(sha) or len(set(sha)) == 1:
        errors.append("exact candidate commit_sha required")
    if record.get("live_trading_enabled") is not False:
        errors.append("live_trading_enabled must be false")
    if record.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized must be false")
    if record.get("test_mode") != "paper":
        errors.append("test_mode must be paper")
    if record.get("external_order_count") != 0 or type(record.get("external_order_count")) is not int:
        errors.append("external_order_count must be integer zero")
    return errors

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    def no_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate key: {key}")
            obj[key] = value
        return obj
    try:
        record = json.loads(args.evidence.read_text(encoding="utf-8"),
                            object_pairs_hook=no_duplicates)
        errors = validate(record)
    except (OSError, ValueError, UnicodeError) as exc:
        errors = [f"evidence unreadable: {exc}"]
    print(json.dumps({"passed": not errors, "live_trading_authorized": False,
                      "errors": errors}))
    raise SystemExit(bool(errors))
