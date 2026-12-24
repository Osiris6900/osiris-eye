"""Verify offline release manifest completeness; does not attest external audit.

Required: commit_sha, clean_checkout, ci_passed, security_review_signed,
paper_reconciliation_passed, kill_switch_test_passed, p2p_evidence_sha256,
artifact_sha256, operator_approval. This gate never enables live trading.
"""
import argparse
import json
import re
from pathlib import Path

SHA40 = re.compile(r"^[a-f0-9]{40}$")
SHA256 = re.compile(r"^[a-f0-9]{64}$")
BOOL_GATES = ("clean_checkout", "ci_passed", "security_review_signed",
              "paper_reconciliation_passed", "kill_switch_test_passed",
              "operator_approval")


def _is_filler_hex(value) -> bool:
    """Repeated-block hex (``aaaa…``/``abab…``) is template filler, never
    a real commit SHA or artifact SHA-256; it must not pass this gate."""
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1))


def _is_digest(value, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.fullmatch(value)) \
        and not _is_filler_hex(value)


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def loads(text):
    """JSON with duplicate keys rejected instead of last-value-wins."""
    return json.loads(text, object_pairs_hook=_unique_object)

def validate(manifest):
    if not isinstance(manifest, dict):
        return ["manifest must be an object"]
    errors = []
    if not _is_digest(manifest.get("commit_sha"), SHA40):
        errors.append("valid commit_sha required")
    for field in BOOL_GATES:
        if manifest.get(field) is not True:
            errors.append(f"{field} must be true")
    for field in ("p2p_evidence_sha256", "artifact_sha256"):
        if not _is_digest(manifest.get(field), SHA256):
            errors.append(f"{field} must be SHA-256")
    for field in ("staging_smoke_passed", "sbom_verified", "provenance_verified",
                  "metrics_alerts_verified", "restore_drill_passed"):
        if manifest.get(field) is not True:
            errors.append(f"{field} must be true")
    for field in ("sbom_sha256", "provenance_sha256", "staging_report_sha256",
                  "restore_report_sha256"):
        if not _is_digest(manifest.get(field), SHA256):
            errors.append(f"{field} must be SHA-256")
    if manifest.get("backup_restore_test_passed") is not True:
        errors.append("backup_restore_test_passed must be true")
    if manifest.get("live_trading_enabled") is not False:
        errors.append("live_trading_enabled must explicitly be false")
    return errors

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("manifest", type=Path)
    a = p.parse_args()
    try:
        errors = validate(loads(a.manifest.read_text()))
    except (OSError, ValueError) as exc:
        errors = [str(exc)]
    print(json.dumps({"passed": not errors, "errors": errors}))
    raise SystemExit(bool(errors))
