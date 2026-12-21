#!/usr/bin/env python3
"""Validate recovery plans without executing commands or asserting drill completion."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

REQUIRED = ("staging", "production")
# A rollback plan must name its own environment: a staging command that
# restarts production (or vice versa) is a separation failure, not a plan.
_ENV_MARKERS = {"staging": ("staging",), "production": ("production", "prod")}
_SHELL_META = set(";&|`$<>()\n\r")
_DANGEROUS = ("rm ", "curl", "wget", "live_trading", "enable-live", "mkfs", "dd ")


def _valid_evidence_url(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if any(ord(char) < 33 or ord(char) == 127 for char in value):
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and parsed.port is None
        )
    except ValueError:
        return False


def validate(plan: dict) -> list[str]:
    if not isinstance(plan, dict) or plan.get("schema") != "osiris.deploy-recovery-plan.v1":
        return ["schema must be osiris.deploy-recovery-plan.v1"]
    errors = []
    if plan.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized must be false")
    envs = plan.get("environments")
    if not isinstance(envs, dict):
        errors.append("environments must be an object")
    else:
        if set(envs) != set(REQUIRED):
            errors.append("environments must be exactly staging and production")
        commands, evidence = {}, {}
        for name in REQUIRED:
            env = envs.get(name)
            if not isinstance(env, dict):
                errors.append(f"{name} environment required")
                continue
            rollback = env.get("rollback_command")
            if not isinstance(rollback, str) or not rollback.strip():
                errors.append(f"{name} rollback_command required")
            else:
                commands[name] = rollback.strip()
                lowered = rollback.lower()
                if any(char in _SHELL_META for char in rollback) or any(
                    token in lowered for token in _DANGEROUS
                ):
                    errors.append(f"{name} rollback_command must be a single safe command")
                if not any(marker in lowered for marker in _ENV_MARKERS[name]):
                    errors.append(f"{name} rollback_command must name the {name} environment")
                other = "production" if name == "staging" else "staging"
                if name == "staging" and any(m in lowered for m in _ENV_MARKERS[other]):
                    errors.append("staging rollback_command must not target production")
            if env.get("evidence_url") is not None:
                evidence[name] = env.get("evidence_url")
            if env.get("drill_status") not in ("not_run", "passed", "failed"):
                errors.append(f"{name} drill_status must be not_run, passed, or failed")
            if env.get("drill_status") == "passed" and not _valid_evidence_url(env.get("evidence_url")):
                errors.append(f"{name} passed drill requires a valid HTTPS evidence_url")
        if len(commands) == 2 and commands["staging"] == commands["production"]:
            errors.append("staging and production rollback_commands must differ")
        if len(evidence) == 2 and evidence["staging"] == evidence["production"]:
            errors.append("staging and production evidence_url must differ")
    if plan.get("executes_commands") is not False:
        errors.append("executes_commands must be false")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args(argv)
    errors = validate(json.loads(args.plan.read_text(encoding="utf-8")))
    print(json.dumps({"passed": not errors, "errors": errors, "executed": False}))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
