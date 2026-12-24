#!/usr/bin/env python3
"""Fail-closed validation of an independent cryptography review intake.

Intake completeness is NOT proof of independence, a signed audit, or T06 signoff.
The checks below only enforce internal consistency of the declarations a
reviewer/operator record after a real engagement: full commissioning scope
(docs/security-review-commission-scope.md), a dated review record with
methodology/exclusions/signature-verification method, report + finding
register artifacts, a remediation/retest record per finding, and rejection
of placeholder/example, repeated-hex filler, and self/operator/internal
(self-review) values under any approval decision. A pending or
rejected intake may still carry the blank template's example values, so the
honest not-commissioned state stays representable. Nothing here fetches a
URL, verifies a signature, or verifies independence.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
from pathlib import Path
from urllib.parse import urlparse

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


def _load_evidence(path):
    # Bounded read: never materialise an unbounded evidence file.
    with open(path, "rb") as handle:
        raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence file too large")
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)

SHA = re.compile(r"[0-9a-f]{40}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
FIELDS = {
    "schema", "candidate_commit", "reviewer", "review", "scope", "artifacts",
    "findings", "decision", "paper_only",
}
REVIEWER_FIELDS = {"organization", "lead", "independence_attested", "conflicts_disclosed"}
REVIEW_FIELDS = {"review_date", "methodology", "exclusions", "signature_verification"}
# Mirrors the minimum technical scope in
# docs/security-review-commission-scope.md (key lifecycle, recipient-only
# E2EE, replay/recovery, network trust, operational security, paper-risk
# boundary, test provenance) plus the supply-chain / incident / negative-test
# lines of issue #323. Every line must be declared covered; an approval
# cannot silently narrow the commissioned scope.
SCOPE_FIELDS = {
    "p2p_e2ee", "identity_key_lifecycle", "relay_bootstrap",
    "replay_protection", "threat_model", "operational_security",
    "paper_risk_boundary", "supply_chain_ci_provenance",
    "incident_handling", "negative_tests",
}
FINDING_FIELDS = {"id", "severity", "status", "remediation_commit", "retest_passed"}
DECISIONS = {"pending", "rejected", "approved_with_remediation", "approved"}
APPROVALS = {"approved", "approved_with_remediation"}
PLACEHOLDER_MARKERS = (
    "example", "placeholder", "tbd", "todo", "not commissioned",
    "not a real", "changeme", "your-", "xxx",
)


def _is_placeholder(value: object) -> bool:
    return isinstance(value, str) and any(
        marker in value.strip().lower() for marker in PLACEHOLDER_MARKERS
    )


def _is_filler_hex(value: object) -> bool:
    """Repeated-block hex (``aaaa…``, ``abab…``, ``0123…abcdef`` x4).

    A real commit SHA or artifact SHA-256 is never a short block repeated
    to length; template filler is, including periodic patterns that an
    all-same-character check alone would wave through an approval.
    """
    return isinstance(value, str) and bool(value) and any(
        value == (value[:period] * (len(value) // period + 1))[:len(value)]
        for period in range(1, len(value) // 2 + 1)
    )


# A reviewer naming the project, its owner, or a first-party role is a
# self-review, however it is padded ("self", "internal team", "operator",
# "Osiris6900", "Hayat"), and cannot ride an approval decision. Token
# matching keeps surnames such as "Selfridge" and legal names such as
# "Internal Audit Partners LLP" representable. Pending/rejected intakes
# may still carry these declarations honestly; only approvals reject.
_PROJECT_TOKENS = {"osiris", "osiris6900", "hayat"}
_FIRST_PARTY_TOKENS = {"self", "operator", "internal", "owner", "author",
                       "maintainer", "founder", "developer", "in", "house",
                       "first", "party", "project", "eye"}
_GENERIC_NAME_TOKENS = {"the", "of", "and", "review", "reviewer", "team",
                        "audit", "security", "assurance", "independent",
                        "external", "lead", "ltd", "llp", "inc", "company",
                        "group"}


def _is_non_independent_name(value: object) -> bool:
    if not isinstance(value, str):
        return True
    tokens = re.findall(r"[a-z0-9]+", value.lower())
    if not tokens or _PROJECT_TOKENS & set(tokens):
        return True
    meaningful = [token for token in tokens
                  if token not in _GENERIC_NAME_TOKENS]
    return bool(meaningful) and all(
        token in _FIRST_PARTY_TOKENS for token in meaningful)


def check(data: object) -> dict:
    failures: list[str] = []
    if not isinstance(data, dict) or set(data) != FIELDS:
        return {"intake_valid": False, "failures": ["invalid_top_level_shape"],
                "independent_review_verified": False, "t06_accepted": False}
    if data["schema"] != "osiris.external_crypto_review_intake.v1":
        failures.append("invalid_schema")
    if not isinstance(data["candidate_commit"], str) or not SHA.fullmatch(data["candidate_commit"]):
        failures.append("invalid_candidate_commit")
    reviewer = data["reviewer"]
    if not isinstance(reviewer, dict) or set(reviewer) != REVIEWER_FIELDS:
        failures.append("invalid_reviewer_shape")
    else:
        for field in ("organization", "lead"):
            if not isinstance(reviewer[field], str) or not reviewer[field].strip():
                failures.append("missing_reviewer_" + field)
        for field in ("independence_attested", "conflicts_disclosed"):
            if type(reviewer[field]) is not bool:
                failures.append("invalid_" + field)
    review = data["review"]
    if not isinstance(review, dict) or set(review) != REVIEW_FIELDS or any(
        value is not None and not isinstance(value, str) for value in review.values()
    ):
        failures.append("invalid_review_shape")
        review = {}
    scope = data["scope"]
    if not isinstance(scope, dict) or set(scope) != SCOPE_FIELDS or any(
        type(value) is not bool for value in scope.values()
    ):
        failures.append("invalid_scope")
    elif not all(scope.values()):
        failures.append("incomplete_scope")
    artifacts = data["artifacts"]
    if not isinstance(artifacts, list) or not artifacts:
        failures.append("missing_artifacts")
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
                valid_url = (parsed and parsed.scheme == "https" and parsed.hostname
                             and not parsed.username and not parsed.password
                             and len(url) <= 2048 and (parsed.port is None or parsed.port > 0))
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
                # One byte string cannot be both the signed report and the
                # finding register/attestation.
                failures.append("duplicate_artifact_digest")
            else:
                seen_digests.add(item["sha256"])
            if item["kind"] not in ("signed_report", "finding_register", "reviewer_attestation"):
                failures.append("invalid_artifact_kind")
    findings = data["findings"]
    findings_valid = isinstance(findings, list) and not any(
        not isinstance(f, dict) or set(f) != FINDING_FIELDS
        or not isinstance(f["id"], str) or not f["id"].strip()
        or f["severity"] not in ("critical", "high", "medium", "low", "informational")
        or f["status"] not in ("open", "mitigated", "accepted")
        or not (f["remediation_commit"] is None
                or (isinstance(f["remediation_commit"], str)
                    and SHA.fullmatch(f["remediation_commit"])))
        or type(f["retest_passed"]) is not bool
        for f in findings
    )
    if not findings_valid:
        failures.append("invalid_findings")
    else:
        ids = [finding["id"] for finding in findings]
        if len(ids) != len(set(ids)):
            failures.append("duplicate_finding_id")
        for finding in findings:
            # A mitigated critical/high finding is only closed by an exact
            # fix commit plus an independent retest; "mitigated" alone is
            # an assertion, not remediation evidence.
            if finding["severity"] in ("critical", "high") \
                    and finding["status"] == "mitigated" \
                    and (not finding["remediation_commit"]
                         or _is_filler_hex(finding["remediation_commit"])
                         or finding["retest_passed"] is not True):
                failures.append("mitigated_critical_high_requires_remediation_and_retest")
    if not isinstance(data["decision"], str) or data["decision"] not in DECISIONS:
        failures.append("invalid_decision")
    if isinstance(data["decision"], str) and data["decision"] in APPROVALS:
        # These are consistency checks on the reviewer's declarations, not
        # authentication of their identity, signature or independence.
        for field in ("independence_attested", "conflicts_disclosed"):
            if not isinstance(reviewer, dict) or reviewer.get(field) is not True:
                failures.append("approval_requires_" + field)
        kinds = {
            item["kind"] for item in artifacts
            if isinstance(item, dict) and set(item) == {"url", "sha256", "kind"}
        } if isinstance(artifacts, list) else set()
        if "signed_report" not in kinds:
            failures.append("approval_requires_signed_report")
        if "finding_register" not in kinds:
            failures.append("approval_requires_finding_register")
        # The blank template's example values must never ride an approval:
        # a named reviewer, a real frozen commit, and real artifact
        # locations/digests are the minimum shape of a completed review.
        # Neither may a self-review: an organization/lead naming the
        # project, its owner, or a first-party role (self/operator/
        # internal/owner/author) is not an independent reviewer, however
        # the independence booleans are set.
        if isinstance(reviewer, dict) and (
            _is_placeholder(reviewer.get("organization"))
            or _is_placeholder(reviewer.get("lead"))
            or _is_non_independent_name(reviewer.get("organization"))
            or _is_non_independent_name(reviewer.get("lead"))
        ):
            failures.append("approval_rejects_placeholder_reviewer")
        if _is_filler_hex(data["candidate_commit"]):
            failures.append("approval_rejects_placeholder_candidate_commit")
        if isinstance(artifacts, list) and any(
            isinstance(item, dict) and set(item) == {"url", "sha256", "kind"}
            and (_is_placeholder(item["url"])
                 or (isinstance(item["url"], str)
                     and (urlparse(item["url"]).hostname or "").endswith(
                         (".invalid", ".example", ".test", ".localhost")))
                 or _is_filler_hex(item["sha256"]))
            for item in artifacts
        ):
            failures.append("approval_rejects_placeholder_artifact")
        review_date = review.get("review_date")
        try:
            parsed_date = datetime.date.fromisoformat(review_date) \
                if isinstance(review_date, str) else None
        except ValueError:
            parsed_date = None
        if parsed_date is None or parsed_date.year < 2020 \
                or parsed_date > datetime.date.today():
            failures.append("approval_requires_valid_review_date")
        for field in ("methodology", "exclusions", "signature_verification"):
            value = review.get(field)
            # "none" is an honest exclusions declaration; empty/placeholder
            # text is not a methodology or a verification method.
            if not isinstance(value, str) or not value.strip() \
                    or _is_placeholder(value):
                failures.append("approval_requires_" + field)
    if data["decision"] == "approved" and findings_valid and any(
        finding["severity"] in ("critical", "high")
        and finding["status"] in ("open", "accepted")
        for finding in findings
    ):
        # Risk-accepted critical/high findings are still unresolved for an
        # unconditional approval (evidence schema: unresolved count zero);
        # they belong in approved_with_remediation or rejected.
        failures.append("approved_with_open_critical_high_findings")
    if data["paper_only"] is not True:
        failures.append("paper_only_required")
    return {
        "intake_valid": not failures,
        "failures": failures,
        "independent_review_verified": False,
        "signed_report_cryptographically_verified": False,
        "t06_accepted": False,
        "live_trading_authorized": False,
        "boundary": "schema_only_no_independent_verification",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intake", type=Path)
    args = parser.parse_args()
    try:
        result = check(_load_evidence(args.intake))
    except (OSError, ValueError) as exc:
        result = {"intake_valid": False, "failures": [str(exc)],
                  "independent_review_verified": False, "t06_accepted": False}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["intake_valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
