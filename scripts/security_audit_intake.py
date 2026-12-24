#!/usr/bin/env python3
"""Fail-closed intake validation for the #380 independent security audit.

This replaces the former print-only stub. It validates the *shape and
internal consistency* of a structured audit record covering the #380 scope
(threat model, fuzz campaign, dependency audit, penetration test, code
review, signed report). It does NOT verify reviewer identity, independence,
or any signature, and a valid intake never closes #380 or authorizes live
trading: owner verification of the signed report remains a separate,
external step (see docs/external-packets/323-380-reviewer-commissioning-packet.md).

With no argument it reports the honest current state -- not commissioned --
and exits 2. It must never be cited as audit evidence.
"""
from __future__ import annotations

import argparse
import json
import math
import re
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

SCHEMA = "osiris.security_audit_intake.v1"
SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
FIELDS = {
    "schema", "candidate_commit", "reviewer", "scope", "fuzz_campaign",
    "penetration_test", "dependency_audit", "artifacts", "findings",
    "decision", "report_date", "paper_only", "live_trading_authorized",
}
REVIEWER_FIELDS = {"organization", "lead", "independence_attested", "conflicts_disclosed"}
SCOPE_FIELDS = {
    "threat_model", "fuzz_campaign", "dependency_audit",
    "penetration_test", "code_review",
}
FUZZ_FIELDS = {
    "tool", "targets", "total_cpu_hours", "corpus_sha256",
    "crashes_found", "crashes_fixed",
}
# Every wire-decoder harness in services/p2p-node/fuzz must be in campaign
# scope; a campaign that skipped a decoder is incomplete for #380.
REQUIRED_FUZZ_TARGETS = {
    "decode_key_binding_handshake", "decode_encrypted_envelope",
    "decode_delivery_receipt", "decode_revocation_sync",
    "decode_observation", "decode_gossip_payload",
}
PENTEST_FIELDS = {"surfaces", "methodology", "started", "ended"}
PENTEST_SURFACES = {
    "admin_api", "dashboard", "p2p_admission", "relay", "quant_api", "web",
}
DEPENDENCY_FIELDS = {"tools", "rerun_at_candidate_commit", "unresolved_critical_high"}
ARTIFACT_KINDS = {"signed_report", "finding_register", "fuzz_corpus", "pentest_report"}
DECISIONS = {"pending", "rejected", "approved_with_remediation", "approved"}
SEVERITIES = {"critical", "high", "medium", "low", "informational"}
FINDING_STATUSES = {"open", "mitigated", "accepted"}


def _result(failures: list[str]) -> dict:
    return {
        "schema": SCHEMA,
        "intake_valid": not failures,
        "failures": failures,
        "independent_audit_verified": False,
        "signed_report_cryptographically_verified": False,
        "issue_380_close_ready": False,
        "live_trading_authorized": False,
        "boundary": "schema_and_consistency_only_no_independent_verification",
    }


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


PLACEHOLDER_MARKERS = (
    "example", "placeholder", "tbd", "todo", "not commissioned",
    "not a real", "changeme", "your-", "xxx",
)


def _is_placeholder(value: object) -> bool:
    return isinstance(value, str) and any(
        marker in value.strip().lower() for marker in PLACEHOLDER_MARKERS)


def _is_repeated_hex(value: object) -> bool:
    return isinstance(value, str) and len(set(value)) == 1


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def check(data: object, *, today: date | None = None) -> dict:
    failures: list[str] = []
    if not isinstance(data, dict) or set(data) != FIELDS:
        return _result(["invalid_top_level_shape"])
    today = today or date.today()
    if data["schema"] != SCHEMA:
        failures.append("invalid_schema")
    if not isinstance(data["candidate_commit"], str) or not SHA.fullmatch(data["candidate_commit"]):
        failures.append("invalid_candidate_commit")
    decision = data["decision"]
    if decision not in DECISIONS:
        failures.append("invalid_decision")
    approving = decision in {"approved", "approved_with_remediation"}

    reviewer = data["reviewer"]
    if not isinstance(reviewer, dict) or set(reviewer) != REVIEWER_FIELDS:
        failures.append("invalid_reviewer_shape")
        reviewer = {}
    else:
        for field in ("organization", "lead"):
            if not _is_nonempty_str(reviewer[field]):
                failures.append("missing_reviewer_" + field)
        for field in ("independence_attested", "conflicts_disclosed"):
            if type(reviewer[field]) is not bool:
                failures.append("invalid_" + field)
    if approving:
        for field in ("independence_attested", "conflicts_disclosed"):
            if reviewer.get(field) is not True:
                failures.append("approval_requires_" + field)

    scope = data["scope"]
    if not isinstance(scope, dict) or set(scope) != SCOPE_FIELDS or any(
        type(value) is not bool for value in scope.values()
    ):
        failures.append("invalid_scope")
    elif approving and not all(scope.values()):
        failures.append("approval_requires_complete_scope")

    fuzz = data["fuzz_campaign"]
    if not isinstance(fuzz, dict) or set(fuzz) != FUZZ_FIELDS:
        failures.append("invalid_fuzz_campaign_shape")
    else:
        tool = fuzz["tool"]
        if not _is_nonempty_str(tool):
            failures.append("missing_fuzz_tool")
        elif "smoke" in tool.lower():
            # scripts/run_p2p_wire_fuzz_smoke.py is explicitly not a campaign.
            failures.append("fuzz_smoke_is_not_a_campaign")
        targets = fuzz["targets"]
        if (
            not isinstance(targets, list)
            or not all(_is_nonempty_str(t) for t in targets)
            or len(set(targets)) != len(targets)
        ):
            failures.append("invalid_fuzz_targets")
        elif approving and not REQUIRED_FUZZ_TARGETS.issubset(set(targets)):
            failures.append("approval_requires_all_fuzz_targets")
        hours = fuzz["total_cpu_hours"]
        if type(hours) not in (int, float) or not math.isfinite(hours):
            failures.append("invalid_fuzz_cpu_hours")
        elif hours < 0 or (approving and hours < 1):
            failures.append("approval_requires_fuzz_campaign_duration" if approving else "invalid_fuzz_cpu_hours")
        if not isinstance(fuzz["corpus_sha256"], str) or not DIGEST.fullmatch(fuzz["corpus_sha256"]):
            failures.append("invalid_fuzz_corpus_digest")
        for field in ("crashes_found", "crashes_fixed"):
            if type(fuzz[field]) is not int or fuzz[field] < 0:
                failures.append("invalid_" + field)
        if (
            type(fuzz["crashes_found"]) is int
            and type(fuzz["crashes_fixed"]) is int
            and fuzz["crashes_fixed"] > fuzz["crashes_found"]
        ):
            failures.append("fuzz_crashes_fixed_exceeds_found")
        if (
            decision == "approved"
            and type(fuzz["crashes_found"]) is int
            and type(fuzz["crashes_fixed"]) is int
            and fuzz["crashes_found"] != fuzz["crashes_fixed"]
        ):
            failures.append("approved_with_unfixed_fuzz_crashes")

    pentest = data["penetration_test"]
    pentest_ended = None
    if not isinstance(pentest, dict) or set(pentest) != PENTEST_FIELDS:
        failures.append("invalid_penetration_test_shape")
    else:
        surfaces = pentest["surfaces"]
        if (
            not isinstance(surfaces, list)
            or not surfaces
            or not all(s in PENTEST_SURFACES for s in surfaces)
            or len(set(surfaces)) != len(surfaces)
        ):
            failures.append("invalid_pentest_surfaces")
        if not _is_nonempty_str(pentest["methodology"]):
            failures.append("missing_pentest_methodology")
        started = _parse_date(pentest["started"])
        pentest_ended = _parse_date(pentest["ended"])
        if started is None or pentest_ended is None:
            failures.append("invalid_pentest_dates")
        elif pentest_ended < started:
            failures.append("pentest_ended_before_started")
        elif pentest_ended > today:
            failures.append("pentest_ended_in_future")

    dependency = data["dependency_audit"]
    if not isinstance(dependency, dict) or set(dependency) != DEPENDENCY_FIELDS:
        failures.append("invalid_dependency_audit_shape")
    else:
        tools = dependency["tools"]
        if not isinstance(tools, list) or not tools or not all(_is_nonempty_str(t) for t in tools):
            failures.append("invalid_dependency_tools")
        if type(dependency["rerun_at_candidate_commit"]) is not bool:
            failures.append("invalid_dependency_rerun_flag")
        elif approving and dependency["rerun_at_candidate_commit"] is not True:
            failures.append("approval_requires_dependency_rerun_at_candidate")
        unresolved = dependency["unresolved_critical_high"]
        if type(unresolved) is not int or unresolved < 0:
            failures.append("invalid_dependency_unresolved_count")
        elif decision == "approved" and unresolved != 0:
            failures.append("approved_with_unresolved_dependency_critical_high")

    artifacts = data["artifacts"]
    if not isinstance(artifacts, list) or not artifacts:
        failures.append("missing_artifacts")
        artifacts = []
    else:
        seen_urls: set[str] = set()
        seen_digests: set[str] = set()
        for item in artifacts:
            if not isinstance(item, dict) or set(item) != {"url", "sha256", "kind"}:
                failures.append("invalid_artifact_shape")
                continue
            url = item["url"]
            try:
                parsed = urlparse(url) if isinstance(url, str) else None
                valid_url = bool(
                    parsed and parsed.scheme == "https" and parsed.hostname
                    and not parsed.username and not parsed.password
                    and len(url) <= 2048 and (parsed.port is None or parsed.port > 0)
                )
            except ValueError:
                valid_url = False
            if not valid_url:
                failures.append("invalid_artifact_url")
            elif url in seen_urls:
                failures.append("duplicate_artifact_url")
            else:
                seen_urls.add(url)
            if not isinstance(item["sha256"], str) or not DIGEST.fullmatch(item["sha256"]):
                failures.append("invalid_artifact_digest")
            elif item["sha256"] in seen_digests:
                # One byte string cannot be both the signed report and
                # another artifact kind (mirrors the #323 intake).
                failures.append("duplicate_artifact_digest")
            else:
                seen_digests.add(item["sha256"])
            if item["kind"] not in ARTIFACT_KINDS:
                failures.append("invalid_artifact_kind")
    if approving and not any(
        isinstance(item, dict) and item.get("kind") == "signed_report" for item in artifacts
    ):
        failures.append("approval_requires_signed_report")
    if approving:
        # Template/example values must never ride an approval (mirrors
        # check_external_crypto_review_intake for #323).
        if _is_placeholder(reviewer.get("organization")) \
                or _is_placeholder(reviewer.get("lead")):
            failures.append("approval_rejects_placeholder_reviewer")
        if _is_repeated_hex(data["candidate_commit"]):
            failures.append("approval_rejects_placeholder_candidate_commit")
        if any(
            isinstance(item, dict)
            and set(item) == {"url", "sha256", "kind"}
            and (_is_placeholder(item["url"])
                 or (isinstance(item["url"], str)
                     and (urlparse(item["url"]).hostname or "").endswith(
                         (".invalid", ".example", ".test", ".localhost")))
                 or _is_repeated_hex(item["sha256"]))
            for item in artifacts
        ):
            failures.append("approval_rejects_placeholder_artifact")

    findings = data["findings"]
    findings_valid = isinstance(findings, list) and not any(
        not isinstance(f, dict) or set(f) != {"id", "severity", "status"}
        or not _is_nonempty_str(f["id"])
        or f["severity"] not in SEVERITIES
        or f["status"] not in FINDING_STATUSES
        for f in findings
    )
    if not findings_valid:
        failures.append("invalid_findings")
    elif len({f["id"] for f in findings}) != len(findings):
        failures.append("duplicate_finding_ids")
    if decision == "approved" and findings_valid and any(
        f["severity"] in ("critical", "high")
        and f["status"] in ("open", "accepted") for f in findings
    ):
        failures.append("approved_with_open_critical_high_findings")

    report_date = _parse_date(data["report_date"])
    if report_date is None:
        failures.append("invalid_report_date")
    elif report_date > today:
        failures.append("report_date_in_future")
    elif pentest_ended is not None and report_date < pentest_ended:
        failures.append("report_before_pentest_ended")

    if data["paper_only"] is not True:
        failures.append("paper_only_required")
    if data["live_trading_authorized"] is not False:
        failures.append("live_trading_must_stay_unauthorized")
    return _result(failures)


def not_commissioned() -> dict:
    result = _result(["independent_security_audit_not_commissioned"])
    result["status"] = "not_commissioned"
    result["next"] = (
        "Owner commissions an independent auditor per "
        "docs/external-packets/323-380-reviewer-commissioning-packet.md; "
        "then validate the returned record with this script. Internal "
        "tooling is intake scaffolding, not an audit."
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intake", type=Path, nargs="?", help="audit intake JSON to validate")
    args = parser.parse_args()
    if args.intake is None:
        print(json.dumps(not_commissioned(), sort_keys=True))
        return 2
    try:
        result = check(json.loads(args.intake.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        result = _result([f"unreadable_intake: {exc}"])
    print(json.dumps(result, sort_keys=True))
    return 0 if result["intake_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
