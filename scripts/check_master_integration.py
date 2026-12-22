"""Fail-closed, offline master integration evidence validator (#409).

Validates independently supplied, structured, digest-bound evidence for all
seven #409 acceptance tracks. It cannot certify that external tests ran or
authenticate an attestor; a green result is a completeness preflight only,
never independent acceptance, a release signoff, or live-trading authority.
Paper-only: live_trading_authorized must be explicitly false everywhere.
"""
import argparse
import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
EVIDENCE_SCHEMA = "osiris.master_gate_evidence.v1"
MAX_EVIDENCE_AGE = timedelta(days=366)
# Seven #409 tracks -> gates. Tracks 1/2/3/6/7 previously had no gate at
# all, so a manifest could pass without browser-E2E, dashboard, canonical
# account, OOS/walk-forward, or HA/RTO/RPO evidence.
TRACK_GATES = {
    "track1_browser_e2e": ("browser_e2e", "ci_exact_commit"),
    "track2_dashboard": ("dashboard_backend", "operator_rbac"),
    "track3_canonical_paper_account": ("canonical_paper_account", "paper_reconciliation"),
    "track4_p2p": ("p2p_cross_host", "crypto_negative_tests", "crypto_replay_restart"),
    "track5_market_data": ("market_data_authorized", "events_data_authorized"),
    "track6_models_execution": ("ai_backtest", "model_oos_walkforward", "risk_limits", "kill_switch"),
    "track7_operations_security": ("ops_ha_rto_rpo", "backup_restore", "security_review"),
}
GATES = tuple(gate for gates in TRACK_GATES.values() for gate in gates)
_TOP_KEYS = {"commit_sha", "live_trading_enabled", "live_trading_authorized", "gates"}
_GATE_KEYS = {"passed", "commit_sha", "artifact", "sha256"}
_LIVE_FLAGS = ("live_trading_enabled", "live_trading_authorized",
               "live_execution_enabled", "broker_order_submitted")


def _parse_when(value):
    """Return an aware datetime for an ISO date/datetime, else None."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.combine(date.fromisoformat(text), datetime.min.time(),
                                tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _check_fresh(name, field, value, now, errors):
    when = _parse_when(value)
    if when is None:
        errors.append(f"{name}: ISO {field} required")
    elif when > now + timedelta(minutes=5):
        errors.append(f"{name}: {field} is in the future")
    elif now - when > MAX_EVIDENCE_AGE:
        errors.append(f"{name}: {field} is stale (>366 days)")


def _check_live_flags(name, payload, errors):
    for flag in _LIVE_FLAGS:
        if flag in payload and payload[flag] is not False:
            errors.append(f"{name}: {flag} must be false")
    if "external_order_count" in payload and payload["external_order_count"] != 0:
        errors.append(f"{name}: external_order_count must be zero")


def _check_gate_evidence(name, payload, sha, now, errors):
    """Structured, gate/commit-bound evidence; free text never passes."""
    if not isinstance(payload, dict):
        errors.append(f"{name}: evidence JSON object required")
        return
    if payload.get("schema") != EVIDENCE_SCHEMA:
        errors.append(f"{name}: evidence schema must be {EVIDENCE_SCHEMA}")
    if payload.get("gate") != name:
        errors.append(f"{name}: evidence gate mismatch")
    if payload.get("commit_sha") != sha:
        errors.append(f"{name}: evidence commit mismatch")
    if payload.get("passed") is not True:
        errors.append(f"{name}: evidence must record passed=true")
    if payload.get("live_trading_authorized") is not False:
        errors.append(f"{name}: evidence live_trading_authorized must be false")
    _check_live_flags(name, payload, errors)
    if payload.get("independent") is not True:
        errors.append(f"{name}: independent attestation declaration required")
    for field in ("attestor", "evidence_source", "summary"):
        if not isinstance(payload.get(field), str) or not payload[field].strip():
            errors.append(f"{name}: evidence {field} required")
    _check_fresh(name, "generated_at", payload.get("generated_at"), now, errors)


def _check_security_review(review, sha, now, errors):
    name = "security_review"
    if not isinstance(review, dict):
        errors.append(f"{name}: valid JSON review report required")
        return
    if review.get("decision") != "approved":
        errors.append(f"{name}: explicit approved decision required")
    if review.get("commit_sha") != sha:
        errors.append(f"{name}: reviewed commit mismatch")
    if review.get("independent") is not True:
        errors.append(f"{name}: independent review declaration required")
    if review.get("live_trading_authorized") is not False:
        errors.append(f"{name}: live_trading_authorized must be false")
    _check_live_flags(name, review, errors)
    for field in ("reviewer", "organization", "report_reference", "scope"):
        if not isinstance(review.get(field), str) or not review[field].strip():
            errors.append(f"{name}: {field} required")
    _check_fresh(name, "review_date", review.get("review_date"), now, errors)
    findings = review.get("findings")
    if not isinstance(findings, list):
        errors.append(f"{name}: findings list required")
    elif any(not isinstance(item, dict) or
             item.get("severity") not in ("critical", "high", "medium", "low", "info") or
             item.get("status") not in ("resolved", "accepted", "open") or
             not isinstance(item.get("id"), str) or not item["id"].strip()
             for item in findings):
        errors.append(f"{name}: invalid finding record")
    else:
        ids = [item["id"] for item in findings]
        if len(ids) != len(set(ids)):
            errors.append(f"{name}: duplicate finding ids")
        if any(item["severity"] in ("critical", "high") and item["status"] != "resolved"
               for item in findings):
            errors.append(f"{name}: critical/high findings must be resolved")
    unresolved = review.get("unresolved_critical_high")
    if not isinstance(unresolved, int) or isinstance(unresolved, bool) or unresolved != 0:
        errors.append(f"{name}: unresolved critical/high findings must be zero")


def validate(record, evidence_dir, now=None):
    errors = []
    if not isinstance(record, dict):
        return ["manifest must be an object"]
    now = now or datetime.now(timezone.utc)
    if set(record) != _TOP_KEYS:
        errors.append("manifest keys must be exactly commit_sha, "
                      "live_trading_enabled, live_trading_authorized, gates")
    sha = record.get("commit_sha")
    if not isinstance(sha, str) or not SHA40.fullmatch(sha) or len(set(sha)) == 1:
        errors.append("valid exact commit_sha required")
    if record.get("live_trading_enabled") is not False:
        errors.append("live trading must explicitly be disabled")
    if record.get("live_trading_authorized") is not False:
        errors.append("live_trading_authorized must explicitly be false")
    gates = record.get("gates")
    if not isinstance(gates, dict):
        return errors + ["gates must be an object"]
    if set(gates) != set(GATES):
        errors.append("gate set must match required master acceptance gates "
                      "(all seven #409 tracks)")
    root = Path(evidence_dir).resolve()
    used_paths, used_digests, used_inodes = set(), set(), set()
    payloads = {}
    for name in GATES:
        gate = gates.get(name)
        if not isinstance(gate, dict):
            errors.append(f"{name}: evidence object required")
            continue
        if set(gate) != _GATE_KEYS:
            errors.append(f"{name}: gate keys must be exactly passed, "
                          "commit_sha, artifact, sha256")
        if gate.get("passed") is not True:
            errors.append(f"{name}: must be passed")
        if gate.get("commit_sha") != sha:
            errors.append(f"{name}: commit mismatch")
        relative = gate.get("artifact")
        digest = gate.get("sha256")
        if (not isinstance(relative, str) or not relative
                or Path(relative).is_absolute() or "\\" in relative
                or ".." in PurePosixPath(relative).parts):
            errors.append(f"{name}: invalid artifact path")
            continue
        normalized = PurePosixPath(relative).as_posix()
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if normalized in used_paths:
            errors.append(f"{name}: evidence artifact reused across gates")
        used_paths.add(normalized)
        if not isinstance(digest, str) or not SHA256.fullmatch(digest):
            errors.append(f"{name}: invalid artifact digest")
            continue
        if digest in used_digests:
            errors.append(f"{name}: evidence content reused across gates")
        used_digests.add(digest)
        raw_path = root / relative
        if any(part.is_symlink() for part in (raw_path, *raw_path.parents)
               if part != root and root in part.parents):
            errors.append(f"{name}: symlink in evidence path")
            continue
        path = raw_path.resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.is_symlink():
            errors.append(f"{name}: artifact missing or unsafe")
            continue
        stat = path.stat()
        inode = (stat.st_dev, stat.st_ino)
        if inode in used_inodes:
            errors.append(f"{name}: evidence file reused across gates (hardlink)")
        used_inodes.add(inode)
        if stat.st_size == 0:
            errors.append(f"{name}: empty evidence artifact")
            continue
        if stat.st_size > 10 * 1024 * 1024:
            errors.append(f"{name}: artifact exceeds 10 MiB limit")
            continue
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            errors.append(f"{name}: artifact digest mismatch")
            continue
        try:
            payloads[name] = json.loads(raw.decode("utf-8"),
                                        object_pairs_hook=_no_duplicates)
        except (ValueError, UnicodeError):
            errors.append(f"{name}: evidence must be valid JSON without duplicate keys")
    for name, payload in payloads.items():
        if name == "security_review":
            _check_security_review(payload, sha, now, errors)
        else:
            _check_gate_evidence(name, payload, sha, now, errors)
    return errors


def _no_duplicates(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key: {key}")
        obj[key] = value
    return obj


def load_manifest(path):
    return json.loads(Path(path).read_text(encoding="utf-8"),
                      object_pairs_hook=_no_duplicates)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        record = load_manifest(args.manifest)
    except (OSError, ValueError, UnicodeError) as exc:
        print(json.dumps({"passed": False, "live_trading_authorized": False,
                          "errors": [f"manifest unreadable: {exc}"]}))
        return 1
    errors = validate(record, args.evidence_dir)
    print(json.dumps({"passed": not errors, "live_trading_authorized": False,
                      "independent_acceptance_verified": False, "errors": errors}))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
