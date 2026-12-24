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


def _is_filler_hex(value: object) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real commit SHA or evidence digest."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _is_digest(value: object, length: int) -> bool:
    return isinstance(value, str) and bool(
        re.fullmatch(r"[0-9a-f]{%d}" % length, value)) \
        and not _is_filler_hex(value)


_PLACEHOLDER_TOKENS = ("example", "placeholder", "todo", "tbd", "changeme")


def _is_placeholder_text(value: object) -> bool:
    if not isinstance(value, str):
        return True
    text = value.strip().lower()
    return (len(text) < 3 or text in _PLACEHOLDER_TOKENS
            or _is_filler_hex(text.replace("-", "").replace("_", "")))


def _valid_evidence_url(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if any(ord(char) < 33 or ord(char) == 127 for char in value):
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower()
        return (
            parsed.scheme == "https"
            and bool(host) and "." in host
            and host not in ("example.com", "example.org", "example.net",
                             "localhost")
            and not host.endswith((".example", ".invalid", ".test",
                                   ".localhost"))
            and not any(token in host.split(".")
                        for token in _PLACEHOLDER_TOKENS)
            and parsed.username is None
            and parsed.password is None
            and parsed.port is None
            and not any(segment.lower() in _PLACEHOLDER_TOKENS
                        for segment in parsed.path.split("/"))
        )
    except ValueError:
        return False


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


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
        passed_identity = {}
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
                if any(m in lowered for m in _ENV_MARKERS[other]):
                    errors.append(
                        f"{name} rollback_command must not target {other}")
            if env.get("evidence_url") is not None:
                evidence[name] = env.get("evidence_url")
            status = env.get("drill_status")
            if status not in ("not_run", "passed", "failed"):
                errors.append(f"{name} drill_status must be not_run, passed, or failed")
            elif status == "passed":
                if not _valid_evidence_url(env.get("evidence_url")):
                    errors.append(f"{name} passed drill requires a valid HTTPS evidence_url")
                commit = env.get("commit_sha")
                if not _is_digest(commit, 40):
                    errors.append(f"{name} passed drill requires a 40-hex commit_sha")
                host_class = env.get("host_class")
                if _is_placeholder_text(host_class):
                    errors.append(f"{name} passed drill requires a host_class")
                if env.get("recovered_healthy") is not True:
                    errors.append(f"{name} passed drill requires recovered_healthy true")
                # #371: a URL alone is not a recovery measurement.
                if not _is_digest(env.get("evidence_sha256"), 64):
                    errors.append(f"{name} passed drill requires evidence_sha256 of downloaded bytes")
                if not _is_digest(env.get("candidate_commit"), 40):
                    errors.append(f"{name} passed drill requires candidate_commit")
                elif env["candidate_commit"] != commit:
                    # Evidence bound to a different candidate than the
                    # drilled commit proves nothing about this release.
                    errors.append(
                        f"{name} candidate_commit must equal commit_sha")
                for key in ("measured_rto_seconds", "measured_rpo_seconds"):
                    value = env.get(key)
                    if type(value) not in (int, float) or not _finite(value) \
                            or value < 0 or value > 7 * 24 * 3600:
                        errors.append(f"{name} passed drill requires finite {key}")
                if env.get("independent_host") is not True:
                    errors.append(f"{name} passed drill requires independent_host=true")
                fingerprint = env.get("host_fingerprint")
                if not isinstance(fingerprint, str) \
                        or len(fingerprint.strip()) < 8 \
                        or _is_placeholder_text(fingerprint):
                    errors.append(f"{name} passed drill requires host_fingerprint")
                passed_identity[name] = (
                    env.get("evidence_sha256"),
                    fingerprint.strip().lower()
                    if isinstance(fingerprint, str) else None)
            else:
                stale = [field for field in EVIDENCE_FIELDS if field in env]
                if stale:
                    errors.append(
                        f"{name} {status} drill must not carry evidence fields: "
                        + ", ".join(stale))
        if len(commands) == 2 and commands["staging"] == commands["production"]:
            errors.append("staging and production rollback_commands must differ")
        if len(evidence) == 2:
            # A query/fragment variant of one URL is still one artifact.
            def _url_identity(value):
                if not isinstance(value, str):
                    return value
                parsed = urlsplit(value)
                return (parsed.scheme, (parsed.hostname or "").lower(),
                        parsed.path.rstrip("/"))
            if _url_identity(evidence["staging"]) == \
                    _url_identity(evidence["production"]):
                errors.append("staging and production evidence_url must differ")
        if len(passed_identity) == 2:
            # The same evidence bytes or the same host cannot be both
            # independent environment drills.
            if passed_identity["staging"][0] is not None and \
                    passed_identity["staging"][0] == passed_identity["production"][0]:
                errors.append(
                    "staging and production evidence_sha256 must differ")
            if passed_identity["staging"][1] is not None and \
                    passed_identity["staging"][1] == passed_identity["production"][1]:
                errors.append(
                    "staging and production host_fingerprint must differ")
    if plan.get("executes_commands") is not False:
        errors.append("executes_commands must be false")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8"),
                          object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
    except (OSError, ValueError) as exc:
        print(json.dumps({"passed": False, "errors": [str(exc)],
                          "executed": False}))
        return 1
    errors = validate(plan)
    print(json.dumps({"passed": not errors, "errors": errors, "executed": False}))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
