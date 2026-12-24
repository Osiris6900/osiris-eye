#!/usr/bin/env python3
"""Validate recovery plans without executing commands or asserting drill completion.

A ``passed`` drill status is an evidence claim, so it must bind the exact
commit, the host class that ran it, a healthy recovery and an HTTPS
evidence reference (mirroring docs/evidence/deploy-recovery.schema.json).
Evidence fields on a drill that has not passed are stale claims and are
rejected. Validation alone never certifies T18.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



REQUIRED = ("staging", "production")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
EVIDENCE_FIELDS = ("evidence_url", "commit_sha", "host_class", "recovered_healthy",
                   "evidence_sha256", "candidate_commit", "measured_rto_seconds",
                   "measured_rpo_seconds", "independent_host", "host_fingerprint")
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
        for name in sorted(set(envs) - set(REQUIRED)):
            errors.append(f"unknown environment {name!r}")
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
            status = env.get("drill_status")
            if status not in ("not_run", "passed", "failed"):
                errors.append(f"{name} drill_status must be not_run, passed, or failed")
            elif status == "passed":
                if not _valid_evidence_url(env.get("evidence_url")):
                    errors.append(f"{name} passed drill requires a valid HTTPS evidence_url")
                commit = env.get("commit_sha")
                if not isinstance(commit, str) or not SHA40.fullmatch(commit):
                    errors.append(f"{name} passed drill requires a 40-hex commit_sha")
                host_class = env.get("host_class")
                if not isinstance(host_class, str) or not host_class.strip():
                    errors.append(f"{name} passed drill requires a host_class")
                if env.get("recovered_healthy") is not True:
                    errors.append(f"{name} passed drill requires recovered_healthy true")
                # #371: a URL alone is not a recovery measurement.
                if not isinstance(env.get("evidence_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", env["evidence_sha256"]):
                    errors.append(f"{name} passed drill requires evidence_sha256 of downloaded bytes")
                if not isinstance(env.get("candidate_commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", env["candidate_commit"]):
                    errors.append(f"{name} passed drill requires candidate_commit")
                for key in ("measured_rto_seconds", "measured_rpo_seconds"):
                    value = env.get(key)
                    if type(value) not in (int, float) or not _finite(value) or value < 0:
                        errors.append(f"{name} passed drill requires finite {key}")
                if env.get("independent_host") is not True:
                    errors.append(f"{name} passed drill requires independent_host=true")
                fingerprint = env.get("host_fingerprint")
                if not isinstance(fingerprint, str) or len(fingerprint.strip()) < 8:
                    errors.append(f"{name} passed drill requires host_fingerprint")
            else:
                stale = [field for field in EVIDENCE_FIELDS if field in env]
                if stale:
                    errors.append(
                        f"{name} {status} drill must not carry evidence fields: "
                        + ", ".join(stale))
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
