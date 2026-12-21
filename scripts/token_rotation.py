#!/usr/bin/env python3
"""Token generation, validation, rotation planning and config checking.

PAPER-ONLY operator tooling. Design rules (fail closed, no leakage):

- ``generate`` prints a fresh CSPRNG token to stdout exactly once. Capture it
  straight into the operator secret store; never commit it, paste it into
  chat/tickets, or pass it as a command-line argument anywhere.
- ``validate`` reads a candidate from stdin (never argv, which leaks via
  process listings) and reports only a verdict code, never the value.
- ``rotate-plan`` prints env-var *names* and ordered steps only.
- ``check`` scans env/config files (or the process environment) for short or
  low-entropy token values and reports file/line/name/reason only. Values
  are never printed, hashed into output, or included in errors.

Length policy: generated tokens are >= 32 chars; the validator/checker
reject anything under 16 chars (the >=16 rule; note the runtime in this
base still accepts shorter bearer tokens, so this tool is deliberately
stricter than the service and must not be weakened to match it).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import string
import sys
from collections import Counter
from pathlib import Path

MIN_ACCEPTED_LENGTH = 16
MIN_GENERATED_LENGTH = 32
MAX_GENERATED_LENGTH = 128
# token_urlsafe alphabet: URL/header safe, no quoting hazards in env files.
TOKEN_CHARSET = frozenset(string.ascii_letters + string.digits + "-_")
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,127}$")
_SECRET_NAME_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|API_KEY|_KEY$|HMAC)", re.I)
# Names that reference key material rather than containing it.
_REFERENCE_SUFFIXES = ("_FILE", "_ID", "_VERSION", "_REF", "_EPOCH", "_PATH")
_PLACEHOLDERS = frozenset({
    "changeme", "change-me", "placeholder", "password", "letmein", "secret",
    "token", "example", "sample", "default", "test", "testing", "dev",
    "development", "staging", "production", "osiris", "admin", "root",
    "your-token-here", "your_token_here", "replace-me", "replace_me",
    "xxxxxxxx", "00000000", "12345678", "1234567890",
})

# Known rotatable env vars and what must restart / re-read them, in the
# order the runbook rotates them. Names only; no values ever live here.
ROTATABLE: dict[str, str] = {
    "OSIRIS_API_TOKEN": "quant-api (main bearer middleware), then API clients",
    "OSIRIS_ADMIN_TOKENS": "quant-api (admin RBAC, JSON role->token), then dashboard",
    "OSIRIS_SESSION_SECRET": "quant-api control-plane sessions (invalidates sessions)",
    "OSIRIS_INTEGRATION_GATE_SECRET": "quant-api integration gate + paper-signal signers",
    "OSIRIS_OBSERVATION_HMAC_KEY": "quant-api observation HMAC + signers",
    "OSIRIS_PAPER_WRITER_TOKEN": "paper writer service, then its callers",
}


def generate_token(length: int = 43) -> str:
    """Return a CSPRNG token of exactly ``length`` chars (>= 32).

    43 chars is ``secrets.token_urlsafe(32)`` (256 bits). Longer requests
    draw more random bytes and truncate the urlsafe encoding, which keeps
    every character uniformly drawn from the 64-symbol alphabet.
    """
    if not isinstance(length, int) or isinstance(length, bool):
        raise ValueError("length_must_be_int")
    if length < MIN_GENERATED_LENGTH:
        raise ValueError("refusing_to_generate_under_32_chars")
    if length > MAX_GENERATED_LENGTH:
        raise ValueError("refusing_to_generate_over_128_chars")
    nbytes = (length * 6 + 7) // 8 + 1
    token = secrets.token_urlsafe(nbytes)[:length]
    verdict = validate_token(token)
    if verdict:  # pragma: no cover - CSPRNG output failing is a hard stop
        raise RuntimeError(f"generated_token_failed_validation:{verdict}")
    return token


def _shannon_bits_per_char(value: str) -> float:
    counts = Counter(value)
    n = len(value)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def validate_token(value: object) -> str | None:
    """Return None if acceptable, else a reason code. Never echoes value."""
    if not isinstance(value, str) or not value:
        return "empty"
    if value != value.strip() or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return "whitespace_or_control_chars"
    if len(value) < MIN_ACCEPTED_LENGTH:
        return "too_short_under_16"
    lowered = value.lower()
    if lowered in _PLACEHOLDERS or any(p in lowered for p in ("changeme", "placeholder", "your-token", "your_token", "replace-me", "replace_me")):
        return "placeholder"
    if len(set(value)) < 8:
        return "low_entropy_few_distinct_chars"
    # Repeated short period, e.g. abcdabcdabcdabcd.
    for period in range(1, 5):
        if all(value[i] == value[i % period] for i in range(len(value))):
            return "low_entropy_repeated_pattern"
    if value in string.digits * 4 or value in string.ascii_lowercase * 2 \
            or value in string.ascii_uppercase * 2:
        return "low_entropy_sequence"
    if _shannon_bits_per_char(value) * len(value) < 48:
        return "low_entropy_estimated_under_48_bits"
    return None


def rotation_plan(names: list[str]) -> list[str]:
    """Ordered rotation steps naming env vars only (no values, ever)."""
    unknown = [n for n in names if not _NAME_RE.match(n)]
    if unknown:
        raise ValueError("invalid_env_var_name")
    if len(set(names)) != len(names):
        raise ValueError("duplicate_env_var_name")
    lines = [
        "rotation plan (names only; capture generated values into the secret store, never into this output)",
        "1. snapshot current values from the secret store for rollback (do not print them)",
        "2. generate one fresh token per name below (>=32 chars, CSPRNG) and stage it in the secret store as the pending value",
    ]
    step = 3
    for name in names:
        restart = ROTATABLE.get(name, "every process reading this variable, then its callers")
        lines.append(f"{step}. {name}: promote pending value, restart/reload {restart}")
        step += 1
    lines += [
        f"{step}. verify: new token accepted, old token rejected (401), /health still 200, no 503 admin_not_configured / production-token errors",
        f"{step + 1}. revoke the old value in the secret store only after verification passes",
        f"{step + 2}. rollback if verification fails: restore the snapshot value for the failing name, restart the same processes in reverse order, re-verify old token accepted",
    ]
    return lines


def _is_secret_name(name: str) -> bool:
    upper = name.upper()
    if upper.endswith(_REFERENCE_SUFFIXES) or "PUBLIC" in upper:
        return False
    return bool(_SECRET_NAME_RE.search(upper))


def _findings_for(name: str, value: str, where: str, seen: dict[str, str]) -> list[str]:
    """Check one name/value; ``seen`` maps value->first name for sharing."""
    out: list[str] = []
    if name.upper() == "OSIRIS_ADMIN_TOKENS":
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return [f"{where} {name}: malformed_json_role_map"]
        if not isinstance(parsed, dict) or not parsed:
            return [f"{where} {name}: empty_role_map"]
        for role in sorted(parsed):
            token = parsed[role]
            if not isinstance(token, str):
                out.append(f"{where} {name}[{role}]: not_a_string")
                continue
            out += _findings_for(f"{name}[{role}]", token, where, seen)
        return out
    reason = validate_token(value)
    if reason:
        out.append(f"{where} {name}: {reason} (length {len(value)})")
    if value:
        first = seen.setdefault(value, name)
        if first != name:
            out.append(f"{where} {name}: shared_value_with {first}")
    return out


_ASSIGN_RE = re.compile(
    r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[:=]\s*(.*?)\s*$")


def check_text(text: str, source: str) -> list[str]:
    """Scan env/YAML-ish/JSON config text; findings never contain values."""
    findings: list[str] = []
    seen: dict[str, str] = {}
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return [f"{source}: malformed_json"]
        if isinstance(parsed, dict):
            for name in sorted(parsed):
                value = parsed[name]
                if _is_secret_name(name) and isinstance(value, str):
                    findings += _findings_for(name, value, source, seen)
                elif name.upper() == "OSIRIS_ADMIN_TOKENS" and isinstance(value, dict):
                    findings += _findings_for(
                        name, json.dumps(value), source, seen)
            return findings
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _ASSIGN_RE.match(line)
        if not match:
            continue
        name, raw = match.groups()
        if not _is_secret_name(name):
            continue
        value = raw.strip().strip(",")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        findings += _findings_for(name, value, f"{source}:{lineno}", seen)
    return findings


def check_files(paths: list[str]) -> list[str]:
    findings: list[str] = []
    for raw_path in paths:
        path = Path(raw_path)
        if path.is_dir() or not path.is_file():
            raise ValueError(f"not_a_regular_file:{raw_path}")
        findings += check_text(path.read_text(encoding="utf-8", errors="replace"),
                               str(path))
    return findings


def check_environment(env: dict[str, str] | None = None) -> list[str]:
    env = dict(os.environ if env is None else env)
    findings: list[str] = []
    seen: dict[str, str] = {}
    for name in sorted(env):
        if name.startswith("OSIRIS_") and _is_secret_name(name):
            findings += _findings_for(name, env[name], "environment", seen)
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="print a fresh token once to stdout")
    gen.add_argument("--name", required=True, help="env-var name it is for")
    gen.add_argument("--length", type=int, default=43)
    gen.add_argument("--admin-role", help="emit OSIRIS_ADMIN_TOKENS JSON for this role")

    sub.add_parser("validate", help="read candidate from stdin, print verdict only")

    plan = sub.add_parser("rotate-plan", help="print ordered steps, names only")
    plan.add_argument("names", nargs="+")

    check = sub.add_parser("check", help="scan files (or --env) without printing values")
    check.add_argument("files", nargs="*")
    check.add_argument("--env", action="store_true", help="scan OSIRIS_* process env")

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            if not _NAME_RE.match(args.name):
                parser.error("invalid env-var name")
            token = generate_token(args.length)
            print("warning: plaintext below is shown once; store it in the "
                  "secret store now, never commit or paste it", file=sys.stderr)
            if args.admin_role:
                if args.name != "OSIRIS_ADMIN_TOKENS":
                    parser.error("--admin-role requires --name OSIRIS_ADMIN_TOKENS")
                print(f"{args.name}={json.dumps({args.admin_role: token})}")
            else:
                print(f"{args.name}={token}")
            return 0
        if args.command == "validate":
            candidate = sys.stdin.read().strip("\n").rstrip("\r")
            reason = validate_token(candidate)
            print("valid" if reason is None else f"invalid: {reason}")
            return 0 if reason is None else 1
        if args.command == "rotate-plan":
            print("\n".join(rotation_plan(args.names)))
            return 0
        if args.command == "check":
            if not args.files and not args.env:
                parser.error("check needs files and/or --env")
            findings = check_files(args.files)
            if args.env:
                findings += check_environment()
            if findings:
                print("\n".join(findings))
                print(f"check failed: {len(findings)} finding(s), values redacted")
                return 1
            print("check ok: no short or low-entropy token values found")
            return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 2  # pragma: no cover


if __name__ == "__main__":
    raise SystemExit(main())
