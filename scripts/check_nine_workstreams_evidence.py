#!/usr/bin/env python3
"""Fail-closed evidence gate for nine OSIRIS integration workstreams.

Only checks declared artifacts and their SHA-256 digests. Does NOT independently
validate that tests actually ran, hosts are independent, or reviews are genuine.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path

MAX_EVIDENCE_BYTES = 1_048_576


def _unique_object(pairs):
    # Duplicate JSON keys must not launder a failing field into a passing
    # one (json.loads silently keeps the last value).
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _loads_evidence(raw: bytes):
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence file too large")
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def _load_evidence(path):
    # Bounded read: never materialise an unbounded evidence file.
    with open(path, "rb") as handle:
        raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    return _loads_evidence(raw)


WORKSTREAMS = {
    "dashboard": 363, "paper_account": 364, "p2p_telemetry": 365,
    "network_acceptance": 366, "receipt_to_order": 367,
    "market_data": 368, "model_risk": 369,
    "paper_realism": 370, "recovery_signoff": 371,
}


def evaluate(manifest: object, root: Path) -> dict:
    failures = []
    if not isinstance(manifest, dict) or set(manifest) != {"commit_sha", "workstreams"}:
        return {"status": "blocked", "failures": ["invalid_manifest_shape"], "paper_only": True}
    sha = manifest["commit_sha"]
    if not isinstance(sha, str) or len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
        failures.append("invalid_commit_sha")
    entries = manifest["workstreams"]
    if not isinstance(entries, dict) or set(entries) != set(WORKSTREAMS):
        return {"status": "blocked", "failures": failures + ["missing_or_extra_workstreams"], "paper_only": True}
    # Each workstream needs its own evidence: one artifact (or one byte-identical
    # copy of it) must not satisfy several workstreams at once. This mirrors the
    # reuse rejection in check_master_integration.py.
    seen_artifacts: dict[str, str] = {}
    seen_digests: dict[str, str] = {}
    for name in WORKSTREAMS:
        item = entries[name]
        if not isinstance(item, dict) or set(item) != {"issue", "artifact", "sha256", "reviewed"}:
            failures.append(f"{name}:invalid_entry")
            continue
        if type(item["issue"]) is not int or item["issue"] != WORKSTREAMS[name]:
            failures.append(f"{name}:issue_mismatch")
        if item["reviewed"] is not True:
            failures.append(f"{name}:review_pending")
        rel = item["artifact"]
        digest = item["sha256"]
        if (not isinstance(rel, str) or not rel or Path(rel).is_absolute()
                or any(part in ("..", "") for part in Path(rel).parts)
                or not isinstance(digest, str) or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)):
            failures.append(f"{name}:invalid_artifact_reference")
            continue
        normalized = "/".join(Path(rel).parts)
        if normalized in seen_artifacts:
            failures.append(f"{name}:artifact_reused")
            continue
        if digest in seen_digests:
            failures.append(f"{name}:artifact_digest_reused")
            continue
        seen_artifacts[normalized] = name
        seen_digests[digest] = name
        path = root / rel
        try:
            # Reject symlinks at any component below root, not just the final
            # file, and anything resolving outside root.
            component = root
            for part in Path(rel).parts:
                component = component / part
                if component.is_symlink():
                    raise ValueError("unsafe_or_missing_artifact")
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("unsafe_or_missing_artifact")
            size = path.stat().st_size if path.is_file() else -1
            if size <= 0 or size > 10_000_000:
                raise ValueError("unsafe_or_missing_artifact")
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                failures.append(f"{name}:digest_mismatch")
        except (OSError, ValueError):
            failures.append(f"{name}:artifact_unavailable")
    return {"status": "evidence_present_not_independently_verified" if not failures else "blocked",
            "failures": failures, "paper_only": True,
            "live_trading_authorized": False,
            "independent_acceptance_verified": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--root", type=Path, default=Path("."))
    args = parser.parse_args()
    try:
        result = evaluate(_load_evidence(args.manifest), args.root)
    except (OSError, ValueError) as exc:
        result = {"status": "blocked", "failures": [str(exc)], "paper_only": True}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "evidence_present_not_independently_verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
