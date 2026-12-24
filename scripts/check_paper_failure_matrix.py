"""Offline fail-closed acceptance of paper OMS/risk failure-test evidence.

This validates independently generated simulator results; it does not run the
production OMS and cannot replace a real E2E failure-injection test.
"""
import argparse
import json
import re
from pathlib import Path

SCENARIOS = ("kill_switch", "restart_recovery", "stale_data_rejection")
SHA = re.compile(r"^[a-f0-9]{40}$")
_TRIVIAL_COMMANDS = {"true", "echo", "printf", ":", "exit", "pass"}


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real commit SHA; it must not pass this gate."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(name):
    raise ValueError(f"non-finite JSON constant: {name}")


def validate(report):
    errors = []
    if not isinstance(report, dict):
        return ["report must be an object"]
    if not isinstance(report.get("commit_sha"), str) \
            or not SHA.fullmatch(report["commit_sha"]) \
            or _is_filler_hex(report["commit_sha"]):
        errors.append("exact commit SHA required")
    if report.get("live_execution_enabled") is not False:
        errors.append("live execution must be disabled")
    scenarios = report.get("scenarios")
    if not isinstance(scenarios, dict):
        return errors + ["scenarios object required"]
    if set(scenarios) != set(SCENARIOS):
        errors.append("all three scenarios required, no extras")
    for name in SCENARIOS:
        item = scenarios.get(name)
        if not isinstance(item, dict):
            errors.append(f"{name}: result missing")
            continue
        if set(item) != {"passed", "commit_sha",
                         "orders_accepted_after_failure",
                         "unreconciled_orders", "test_command",
                         "ci_run_url"}:
            errors.append(f"{name}: exact result fields required")
        if item.get("passed") is not True:
            errors.append(f"{name}: failure simulation did not pass")
        if item.get("commit_sha") != report.get("commit_sha"):
            errors.append(f"{name}: commit mismatch")
        if type(item.get("orders_accepted_after_failure")) is not int or item["orders_accepted_after_failure"] != 0:
            errors.append(f"{name}: orders accepted after failure")
        if type(item.get("unreconciled_orders")) is not int or item["unreconciled_orders"] != 0:
            errors.append(f"{name}: unreconciled orders")
        command = item.get("test_command")
        if (not isinstance(command, str) or command != command.strip() \
                or not 0 < len(command) <= 512 \
                or any(ord(c) < 32 or ord(c) == 127 for c in command) \
                or command.split()[0].rsplit("/", 1)[-1]
                in _TRIVIAL_COMMANDS):
            errors.append(f"{name}: test command missing or trivial")
        if not isinstance(item.get("ci_run_url"), str) or not re.fullmatch(
            r"https://github\.com/Osiris6900/osiris-eye/actions/runs/[1-9][0-9]*", item["ci_run_url"]
        ):
            errors.append(f"{name}: CI run URL missing or invalid")
    return errors


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    errors = validate(json.loads(args.report.read_text(encoding="utf-8"),
                                  object_pairs_hook=_unique_object,
                                  parse_constant=_reject_constant))
    print(json.dumps({"passed": not errors, "errors": errors}, indent=2))
    raise SystemExit(bool(errors))


if __name__ == "__main__":
    main()
