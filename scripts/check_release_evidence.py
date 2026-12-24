#!/usr/bin/env python3
"""Fail-closed, offline OSIRIS release evidence inventory.

This checks evidence references, not whether a deployment or security audit passed.
``ready`` means reference preflight completeness only. Review declarations are
required for the independent decision gates, but are not verified approvals.
Run: python scripts/check_release_evidence.py path/to/release-evidence.json
"""
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

GATES = (
    "dependency_security", "ci_immutable_actions", "p2p_final_host_e2ee",
    "p2p_outage_load", "p2p_public_operations", "independent_crypto_audit",
    "authorized_market_data", "streaming_data_quality", "feed_entitlements",
    "event_provenance", "model_lifecycle", "strategy_oos_validation",
    "portfolio_risk", "broker_sandbox_oms", "paper_fill_accounting",
    "kill_switch_failure_tests", "operator_auth_dashboard",
    "observability_backups_dr", "capacity_release_ci", "compliance_signoff",
)
# These decisions are required by the release inventory. A caller cannot make
# them optional by omitting or clearing independent_review_required.
INDEPENDENT_REVIEW_GATES = frozenset({
    "independent_crypto_audit", "feed_entitlements", "model_lifecycle",
    "strategy_oos_validation", "portfolio_risk", "compliance_signoff",
})
SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real commit SHA or artifact digest."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _is_digest(value, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value)) \
        and not _is_filler_hex(value)


_PLACEHOLDER_HOSTS = ("example.com", "example.org", "example.net", "localhost")


def _valid_evidence_url(value) -> bool:
    """HTTPS evidence reference; placeholder hosts, embedded credentials,
    explicit ports and placeholder path segments are template filler."""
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
            and host not in _PLACEHOLDER_HOSTS
            and not host.endswith((".example", ".invalid", ".test", ".localhost"))
            and "example" not in host.split(".")
            and "placeholder" not in host.split(".")
            and parsed.username is None and parsed.password is None
            and parsed.port is None
            and not any(segment.lower() in ("example", "placeholder", "todo", "tbd")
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


def report(errors, verified):
    return {"ready": not errors, "errors": errors, "verified_gates": verified,
            "gate_count": len(GATES), "evidence_only": True,
            "independent_review_verified": False, "release_accepted": False,
            "live_trading_authorized": False,
            "warning": "References and hashes are syntax-checked, not fetched or independently verified."}


def evaluate(payload):
    errors = []
    if not isinstance(payload, dict):
        return report(["manifest must be an object"], [])
    candidate = payload.get("candidate_commit")
    if not _is_digest(candidate, SHA):
        errors.append("candidate_commit must be a full lowercase Git commit SHA")
    if "live_trading_authorized" in payload \
            and payload["live_trading_authorized"] is not False:
        errors.append("live_trading_authorized must be false")
    gates = payload.get("gates")
    if not isinstance(gates, dict):
        return report(errors + ["gates must be an object"], [])
    if any(not isinstance(name, str) for name in gates):
        return report(errors + ["gate names must be strings"], [])
    unknown = sorted(set(gates) - set(GATES))
    if unknown:
        errors.append("unknown gates: " + ", ".join(unknown))
    verified = []
    seen_digests = {}
    for name in GATES:
        item = gates.get(name)
        if not isinstance(item, dict):
            errors.append(name + ": missing evidence object")
            continue
        if item.get("status") != "passed":
            errors.append(name + ": status is not passed")
            continue
        if item.get("candidate_commit") != candidate:
            errors.append(name + ": evidence candidate differs from release")
            continue
        malformed_review = False
        for field in ("independent_review_required", "independent_reviewed"):
            if field in item and type(item[field]) is not bool:
                errors.append(name + ": " + field + " must be boolean")
                malformed_review = True
        if malformed_review:
            continue
        review_required = (name in INDEPENDENT_REVIEW_GATES
                           or item.get("independent_review_required") is True)
        if review_required and item.get("independent_reviewed") is not True:
            errors.append(name + ": independent review missing")
            continue
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            errors.append(name + ": evidence list empty")
            continue
        valid = all(
            isinstance(e, dict)
            and _valid_evidence_url(e.get("url"))
            and _is_digest(e.get("sha256"), DIGEST)
            for e in evidence
        )
        if not valid:
            errors.append(name + ": each evidence item needs HTTPS URL and SHA-256")
            continue
        # One artifact cannot evidence every gate: a digest reused across
        # gates (or duplicated inside one gate) is copy-paste laundering,
        # not twenty independent evidence references.
        digests = [e["sha256"] for e in evidence]
        if len(set(digests)) != len(digests) or any(
                digest in seen_digests for digest in digests):
            errors.append(name + ": evidence digest reused across gates")
            continue
        for digest in digests:
            seen_digests[digest] = name
        verified.append(name)
    return report(errors, verified)


def main(argv):
    if len(argv) != 2:
        print("Usage: check_release_evidence.py manifest.json", file=sys.stderr)
        return 2
    try:
        data = json.loads(Path(argv[1]).read_text(encoding="utf-8"),
                          object_pairs_hook=_unique_object,
                          parse_constant=_reject_constant)
    except (OSError, ValueError) as exc:
        print(json.dumps(report([str(exc)], [])))
        return 2
    result = evaluate(data)
    print(json.dumps(result, indent=2))
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
