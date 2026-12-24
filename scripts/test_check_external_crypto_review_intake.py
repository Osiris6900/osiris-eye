"""Offline negative tests for T06 independent security review intake."""
from __future__ import annotations

import datetime
import hashlib
import unittest
from check_external_crypto_review_intake import check

# Hash-derived fixture values: periodic hex such as
# "0123456789abcdef" * 4 is template filler and must not ride an approval.
REAL_COMMIT = hashlib.sha1(b"osiris candidate commit fixture").hexdigest()
REAL_REPORT_SHA = hashlib.sha256(b"signed report fixture").hexdigest()
REAL_REGISTER_SHA = hashlib.sha256(b"finding register fixture").hexdigest()

SCOPE = {
    "p2p_e2ee": True,
    "identity_key_lifecycle": True,
    "relay_bootstrap": True,
    "replay_protection": True,
    "threat_model": True,
    "operational_security": True,
    "paper_risk_boundary": True,
    "supply_chain_ci_provenance": True,
    "incident_handling": True,
    "negative_tests": True,
}


def finding(fid="A-1", severity="high", status="open",
            remediation_commit=None, retest_passed=False):
    return {"id": fid, "severity": severity, "status": status,
            "remediation_commit": remediation_commit,
            "retest_passed": retest_passed}


def sample():
    """The honest not-commissioned template: example values, pending."""
    return {
        "schema": "osiris.external_crypto_review_intake.v1",
        "candidate_commit": "a" * 40,
        "reviewer": {
            "organization": "EXAMPLE ONLY — not commissioned",
            "lead": "EXAMPLE ONLY",
            "independence_attested": False,
            "conflicts_disclosed": False,
        },
        "review": {
            "review_date": None,
            "methodology": None,
            "exclusions": None,
            "signature_verification": None,
        },
        "scope": dict(SCOPE),
        "artifacts": [
            {"url": "https://example.invalid/not-a-real-audit.pdf",
             "sha256": "b" * 64, "kind": "signed_report"}
        ],
        "findings": [],
        "decision": "pending",
        "paper_only": True,
    }


def approval_sample(decision="approved"):
    """Shape-complete approval declarations (still not verification)."""
    data = sample()
    data["candidate_commit"] = REAL_COMMIT
    data["reviewer"] = {
        "organization": "Independent Review LLP",
        "lead": "Named Lead",
        "independence_attested": True,
        "conflicts_disclosed": True,
    }
    data["review"] = {
        "review_date": (datetime.date.today() - datetime.timedelta(days=2)).isoformat(),
        "methodology": "manual code review plus negative tests at frozen SHA",
        "exclusions": "none",
        "signature_verification": "operator verified detached signature out of band",
    }
    data["artifacts"] = [
        {"url": "https://reports.reviewer-llp.co.uk/report.pdf",
         "sha256": REAL_REPORT_SHA, "kind": "signed_report"},
        {"url": "https://reports.reviewer-llp.co.uk/findings.json",
         "sha256": REAL_REGISTER_SHA, "kind": "finding_register"},
    ]
    data["decision"] = decision
    return data


class AuditIntakeTests(unittest.TestCase):
    def test_unhashable_decision_is_rejected(self):
        for decision in ([], {}):
            data = sample()
            data["decision"] = decision
            self.assertIn("invalid_decision", check(data)["failures"])

    def test_malformed_https_urls_are_rejected(self):
        for url in ("https://[broken", "https://example.invalid:wrong/report",
                    "https://example.invalid:99999/report"):
            with self.subTest(url=url):
                data = sample()
                data["artifacts"][0]["url"] = url
                self.assertIn("invalid_artifact_url", check(data)["failures"])

    def test_valid_shape_never_grants_signoff(self):
        result = check(sample())
        self.assertTrue(result["intake_valid"], result)
        self.assertFalse(result["independent_review_verified"])
        self.assertFalse(result["signed_report_cryptographically_verified"])
        self.assertFalse(result["t06_accepted"])
        self.assertFalse(result["live_trading_authorized"])

    def test_malformed_or_forged_inputs_fail(self):
        for field, value in (
            ("candidate_commit", "short"),
            ("decision", "automatically_certified"),
            ("paper_only", False),
            ("artifacts", []),
            ("scope", {}),
            ("reviewer", {}),
            ("review", {}),
            ("findings", [{"id": "A", "severity": "critical", "status": "closed"}]),
            ("findings", [finding(status="closed")]),
            ("findings", [finding(remediation_commit="short")]),
            ("findings", [finding(retest_passed="yes")]),
        ):
            with self.subTest(field=field, value=value):
                data = sample()
                data[field] = value
                self.assertFalse(check(data)["intake_valid"])

    def test_missing_scope_and_unsafe_urls_fail(self):
        for field in SCOPE:
            with self.subTest(scope=field):
                data = sample()
                data["scope"][field] = False
                self.assertIn("incomplete_scope", check(data)["failures"])
        data = sample()
        del data["scope"]["paper_risk_boundary"]
        self.assertIn("invalid_scope", check(data)["failures"])
        data = sample()
        data["artifacts"][0]["url"] = "http://example.invalid"
        self.assertFalse(check(data)["intake_valid"])
        data = sample()
        data["artifacts"][0]["sha256"] = "bad"
        self.assertFalse(check(data)["intake_valid"])

    def test_duplicate_findings_and_artifacts_fail(self):
        data = sample()
        data["findings"] = [finding(), finding(severity="low")]
        self.assertIn("duplicate_finding_id", check(data)["failures"])
        data = approval_sample()
        data["artifacts"][1]["url"] = data["artifacts"][0]["url"]
        self.assertIn("duplicate_artifact_url", check(data)["failures"])
        data = approval_sample()
        data["artifacts"][1]["sha256"] = data["artifacts"][0]["sha256"]
        self.assertIn("duplicate_artifact_digest", check(data)["failures"])

    def test_approved_claim_still_cannot_certify_independence(self):
        result = check(approval_sample())
        self.assertTrue(result["intake_valid"], result)
        self.assertFalse(result["t06_accepted"])
        self.assertFalse(result["independent_review_verified"])
        self.assertFalse(result["signed_report_cryptographically_verified"])
        self.assertFalse(result["live_trading_authorized"])

    def test_template_placeholders_cannot_ride_an_approval(self):
        # The exact pre-hardening hole: flip the blank template to approved
        # with attestation booleans and it used to validate.
        for decision in ("approved", "approved_with_remediation"):
            with self.subTest(decision=decision):
                data = sample()
                data["decision"] = decision
                data["reviewer"].update(
                    independence_attested=True, conflicts_disclosed=True)
                result = check(data)
                self.assertFalse(result["intake_valid"])
                for failure in (
                    "approval_rejects_placeholder_reviewer",
                    "approval_rejects_placeholder_candidate_commit",
                    "approval_rejects_placeholder_artifact",
                    "approval_requires_finding_register",
                    "approval_requires_valid_review_date",
                    "approval_requires_methodology",
                    "approval_requires_exclusions",
                    "approval_requires_signature_verification",
                ):
                    self.assertIn(failure, result["failures"])

    def test_approval_requires_dated_review_record(self):
        for field, value, failure in (
            ("review_date", "20 Dec 2026", "approval_requires_valid_review_date"),
            ("review_date", "2999-01-01", "approval_requires_valid_review_date"),
            ("review_date", None, "approval_requires_valid_review_date"),
            ("methodology", "  ", "approval_requires_methodology"),
            ("methodology", "TBD", "approval_requires_methodology"),
            ("exclusions", None, "approval_requires_exclusions"),
            ("signature_verification", "placeholder",
             "approval_requires_signature_verification"),
        ):
            with self.subTest(field=field, value=value):
                data = approval_sample()
                data["review"][field] = value
                self.assertIn(failure, check(data)["failures"])

    def test_approval_declarations_require_independence_and_disclosure(self):
        for decision in ("approved", "approved_with_remediation"):
            for field in ("independence_attested", "conflicts_disclosed"):
                with self.subTest(decision=decision, field=field):
                    data = approval_sample(decision)
                    data["reviewer"][field] = False
                    result = check(data)
                    self.assertFalse(result["intake_valid"])
                    self.assertIn("approval_requires_" + field, result["failures"])

    def test_approval_declarations_require_signed_report_and_register(self):
        for decision in ("approved", "approved_with_remediation"):
            with self.subTest(decision=decision):
                data = approval_sample(decision)
                data["artifacts"] = [data["artifacts"][1]]
                self.assertIn("approval_requires_signed_report",
                              check(data)["failures"])
                data = approval_sample(decision)
                data["artifacts"] = [data["artifacts"][0]]
                self.assertIn("approval_requires_finding_register",
                              check(data)["failures"])

    def test_unconditional_approval_rejects_unresolved_critical_high(self):
        for severity in ("critical", "high"):
            for status in ("open", "accepted"):
                with self.subTest(severity=severity, status=status):
                    data = approval_sample()
                    data["findings"] = [finding(severity=severity, status=status)]
                    result = check(data)
                    self.assertFalse(result["intake_valid"])
                    self.assertIn("approved_with_open_critical_high_findings",
                                  result["failures"])

    def test_mitigated_critical_high_requires_fix_commit_and_retest(self):
        for remediation, retest in (
            (None, True), ("a" * 40, True),
            (REAL_COMMIT, False),
        ):
            with self.subTest(remediation=remediation, retest=retest):
                data = approval_sample()
                data["findings"] = [finding(
                    status="mitigated", remediation_commit=remediation,
                    retest_passed=retest)]
                self.assertIn(
                    "mitigated_critical_high_requires_remediation_and_retest",
                    check(data)["failures"])
        data = approval_sample()
        data["findings"] = [finding(
            status="mitigated",
            remediation_commit=REAL_COMMIT,
            retest_passed=True)]
        self.assertTrue(check(data)["intake_valid"], check(data))

    def test_conditional_review_preserves_honest_open_findings_without_acceptance(self):
        data = approval_sample("approved_with_remediation")
        data["findings"] = [finding()]
        result = check(data)
        self.assertTrue(result["intake_valid"], result)
        self.assertFalse(result["t06_accepted"])
        self.assertFalse(result["independent_review_verified"])
        self.assertFalse(result["signed_report_cryptographically_verified"])
        self.assertFalse(result["live_trading_authorized"])

    def test_approval_rejects_self_operator_internal_reviewer(self):
        # A self-review used to validate as an approval when the
        # independence booleans were flipped: organization/lead naming
        # the project, its owner, or a first-party role is not an
        # independent reviewer.
        for decision in ("approved", "approved_with_remediation"):
            for organization, lead in (
                    ("self", "operator"),
                    ("internal team", "owner"),
                    ("Osiris6900", "Hayat"),
                    ("Operator", "Internal"),
                    ("in-house", "author"),
                    ("Osiris Eye internal", "project maintainer")):
                with self.subTest(decision=decision,
                                  organization=organization, lead=lead):
                    data = approval_sample(decision)
                    data["reviewer"].update(organization=organization,
                                            lead=lead)
                    result = check(data)
                    self.assertFalse(result["intake_valid"])
                    self.assertIn("approval_rejects_placeholder_reviewer",
                                  result["failures"])
                    self.assertFalse(result["t06_accepted"])
        # Token matching: a surname or legal name merely containing a
        # first-party word is still representable as a real reviewer.
        data = approval_sample()
        data["reviewer"].update(organization="Internal Audit Partners LLP",
                                lead="Jane Selfridge")
        self.assertTrue(check(data)["intake_valid"], check(data))
        # Pending honestly declares the self-review state; only an
        # approval decision rejects it.
        data = sample()
        data["reviewer"].update(organization="internal team", lead="operator")
        self.assertTrue(check(data)["intake_valid"], check(data))

    def test_approval_rejects_periodic_filler_hex(self):
        # Periodic filler ("abab…", "0123…abcdef" x4) is not a real
        # commit/digest even though no single character repeats alone.
        data = approval_sample()
        data["candidate_commit"] = "ab" * 20
        self.assertIn("approval_rejects_placeholder_candidate_commit",
                      check(data)["failures"])
        for digest in ("ab" * 32, "0123456789abcdef" * 4, "deadbeef" * 8):
            with self.subTest(digest=digest[:12]):
                data = approval_sample()
                data["artifacts"][0]["sha256"] = digest
                self.assertIn("approval_rejects_placeholder_artifact",
                              check(data)["failures"])
        data = approval_sample()
        data["findings"] = [finding(status="mitigated",
                                    remediation_commit="deadbeef" * 5,
                                    retest_passed=True)]
        self.assertIn(
            "mitigated_critical_high_requires_remediation_and_retest",
            check(data)["failures"])

    def test_pending_and_rejected_intakes_preserve_false_attestations(self):
        for decision in ("pending", "rejected"):
            with self.subTest(decision=decision):
                data = sample()
                data["decision"] = decision
                self.assertTrue(check(data)["intake_valid"])


if __name__ == "__main__":
    unittest.main()
