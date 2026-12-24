"""Tests for the fail-closed issue-close readiness checker.

Evidence fixtures here are synthetic test data built in a temp dir; they
are never written to docs/external-evidence/ and claim nothing about the
real issues. The honest production state remains 0/27 close-ready until
real external evidence arrives.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import issue_close_readiness as readiness

EXPECTED_ISSUES = {
    413, 409, 405, 400, 399, 397, 395, 394, 393, 392, 391, 389, 388,
    384, 383, 382, 381, 379, 378, 374, 373, 371, 370, 369, 366, 348,
    323,
}
# Closed on GitHub and pruned from the registry: #380, plus
# #377/#386/#396/#414/#415 closed not-planned under the owner's
# keyless/no-licence decision (acceptance not claimed).
CLOSED_ISSUES = {377, 380, 386, 396, 414, 415}
TODAY = date(2026, 12, 22)


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def valid_item(item: dict) -> dict:
    evidence = {
        "evidence_type": item["evidence_type"],
        "signed": True,
        "signed_on": "2026-12-20",
        "signer": {"name": "A. Signer", "org": "Independent Org",
                   "role": "reviewer"},
        "statement": "I attest this acceptance item was verified in full.",
        "artifact": {"uri": "docs/external-evidence/artifacts/report.pdf",
                     "sha256": _digest(item["id"])},
        "live_trading_authorized": False,
    }
    kind = item["evidence_type"]
    if kind == "independent_host":
        evidence.update({
            "independent_hosts_verified": True,
            "same_host": False,
            "overlay_only": False,
            "machine_id_sha256": [_digest("host-a"), _digest("host-b")],
        })
    elif kind == "independent_reviewer":
        evidence["independence_attested"] = True
    elif kind == "vendor_licence":
        evidence.update({
            "licensed": True,
            "vendor": "Vendor Ltd",
            "licence_reference": "LIC-2026-001",
            "permitted_uses": ["paper_trading", "internal_research"],
            "expires_on": "2027-12-20",
        })
    elif kind == "owner_signoff":
        evidence["signer"] = {"name": "Hayat", "role": "owner"}
    elif kind == "deployment":
        evidence.update({"environment": "staging-eu",
                         "deployed_commit": "a" * 39 + "b"})
    return evidence


def write_evidence(directory: Path, number: int, mutate=None) -> Path:
    document = {
        "schema": readiness.SCHEMA,
        "issue": number,
        "live_trading_authorized": False,
        "items": {item["id"]: valid_item(item)
                  for item in readiness.REGISTRY[number]["items"]},
    }
    if mutate:
        mutate(document)
    path = directory / f"{number}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class RegistryTests(unittest.TestCase):
    def test_registry_covers_exactly_the_27_open_issues(self):
        self.assertEqual(set(readiness.REGISTRY), EXPECTED_ISSUES)
        self.assertEqual(len(readiness.REGISTRY), 27)

    def test_closed_issues_are_pruned_from_registry(self):
        # Closed issues must not be tracked: the registry covers only
        # the 27 live open issues, so --issue <closed> is unknown
        # (exit 2) and stray evidence files for them are unrecognized,
        # never counted toward the denominator.
        for number in CLOSED_ISSUES:
            self.assertNotIn(number, readiness.REGISTRY)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for number in CLOSED_ISSUES:
                (directory / f"{number}.json").write_text(
                    "{}", encoding="utf-8")
            report = readiness.scan(directory, today=TODAY)
            self.assertEqual(report["issues_total"], 27)
            self.assertEqual(
                report["unrecognized_files"],
                [f"{n}.json" for n in sorted(CLOSED_ISSUES)])
            for number in sorted(CLOSED_ISSUES):
                self.assertEqual(
                    readiness.main(["--evidence-dir", tmp,
                                    "--issue", str(number)]), 2)

    def test_every_issue_has_summary_and_external_items(self):
        for number, spec in readiness.REGISTRY.items():
            with self.subTest(issue=number):
                self.assertTrue(spec["title"].strip())
                self.assertTrue(spec["merged_code_summary"].strip())
                self.assertTrue(spec["items"])
                ids = [item["id"] for item in spec["items"]]
                self.assertEqual(len(ids), len(set(ids)))
                for item in spec["items"]:
                    self.assertIn(item["evidence_type"],
                                  readiness.EVIDENCE_TYPES)
                    self.assertTrue(item["description"].strip())


class ScanTests(unittest.TestCase):
    def test_no_evidence_means_zero_of_27_close_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = readiness.scan(Path(tmp), today=TODAY)
        self.assertEqual(report["issues_total"], 27)
        self.assertEqual(report["close_ready_count"], 0)
        self.assertFalse(report["live_trading_authorized"])
        for result in report["issues"]:
            self.assertFalse(result["close_ready"])
            self.assertTrue(result["missing_items"])

    def test_missing_default_evidence_dir_is_empty_not_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = readiness.scan(Path(tmp) / "absent", today=TODAY)
        self.assertEqual(report["close_ready_count"], 0)

    def test_complete_valid_evidence_makes_only_that_issue_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_evidence(directory, 366)
            report = readiness.scan(directory, today=TODAY)
        self.assertEqual(report["close_ready_issues"], [366])
        self.assertEqual(report["close_ready_count"], 1)

    def test_every_issue_can_become_ready_with_valid_evidence(self):
        # Proves the schema is satisfiable for all five evidence types;
        # fixtures are synthetic and live only in this temp dir.
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for number in EXPECTED_ISSUES:
                write_evidence(directory, number)
            report = readiness.scan(directory, today=TODAY)
        self.assertEqual(report["close_ready_count"], 27)

    def _reasons(self, number, mutate):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_evidence(directory, number, mutate)
            result = readiness.evaluate_issue(number, directory, TODAY)
        self.assertFalse(result["close_ready"])
        return {reason for missing in result["missing_items"]
                for reason in missing["reasons"]}

    def test_placeholder_and_unsigned_evidence_rejected(self):
        def mutate(doc):
            item = next(iter(doc["items"].values()))
            item["signed"] = False
            item["statement"] = "TODO fill in later"
            item["signer"]["name"] = "<name>"
        reasons = self._reasons(366, mutate)
        self.assertIn("unsigned", reasons)
        self.assertIn("statement_missing_placeholder_or_too_short", reasons)
        self.assertIn("signer_name_missing_or_placeholder", reasons)

    def test_same_host_and_overlay_only_rejected(self):
        def mutate(doc):
            item = next(iter(doc["items"].values()))
            item["same_host"] = True
            item["overlay_only"] = True
            item["machine_id_sha256"] = [_digest("only")] * 2
        reasons = self._reasons(366, mutate)
        self.assertIn("same_host_not_excluded", reasons)
        self.assertIn("overlay_only_not_excluded", reasons)
        self.assertIn("need_two_distinct_machine_id_hashes", reasons)

    def test_keyless_unlicensed_and_expired_licence_rejected(self):
        def mutate(doc):
            for item in doc["items"].values():
                if item["evidence_type"] == "vendor_licence":
                    item["licensed"] = False
                    item["expires_on"] = "2026-01-01"
        reasons = self._reasons(389, mutate)
        self.assertIn("not_licensed_keyless_or_unlicensed_rejected",
                      reasons)
        self.assertIn("licence_expired", reasons)

    def test_live_trading_claim_rejected_paper_only(self):
        def mutate(doc):
            doc["live_trading_authorized"] = True
        reasons = self._reasons(366, mutate)
        self.assertIn("live_trading_claim_rejected_paper_only", reasons)

    def test_self_review_and_future_signature_rejected(self):
        def mutate(doc):
            for item in doc["items"].values():
                if item["evidence_type"] == "independent_reviewer":
                    item["signer"]["role"] = "owner"
                    item["independence_attested"] = False
                    item["signed_on"] = (TODAY + timedelta(days=1)).isoformat()
        reasons = self._reasons(323, mutate)
        self.assertIn("reviewer_not_independent_of_owner_or_authors",
                      reasons)
        self.assertIn("independence_not_attested", reasons)
        self.assertIn("signed_on_in_future", reasons)

    def test_malformed_and_mismatched_files_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "366.json").write_text("{not json",
                                                encoding="utf-8")
            (directory / "999.json").write_text("{}", encoding="utf-8")
            (directory / "notes.txt").write_text("hi", encoding="utf-8")
            report = readiness.scan(directory, [366], TODAY)
        result = report["issues"][0]
        self.assertFalse(result["close_ready"])
        reasons = {r for m in result["missing_items"] for r in m["reasons"]}
        self.assertTrue(any(r.startswith("evidence_file_unreadable")
                            for r in reasons))
        self.assertEqual(report["unrecognized_files"],
                         ["999.json", "notes.txt"])


class CloseCommentTests(unittest.TestCase):
    def test_drafts_written_only_for_close_ready_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_evidence(directory, 323)
            report = readiness.scan(directory, today=TODAY)
            out = directory / "drafts"
            written = readiness.prepare_close_comments(report, out)
            self.assertEqual([p.name for p in written],
                             ["323-close-comment.md"])
            text = written[0].read_text(encoding="utf-8")
        self.assertIn("DRAFT", text)
        self.assertIn("live_trading_authorized=false", text)
        self.assertIn("commissioned-crypto-review", text)

    def test_no_drafts_when_nothing_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            report = readiness.scan(directory, today=TODAY)
            out = directory / "drafts"
            self.assertEqual(
                readiness.prepare_close_comments(report, out), [])
            self.assertFalse(out.exists())


class MainTests(unittest.TestCase):
    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                readiness.main(["--evidence-dir", tmp]), 0)
            self.assertEqual(
                readiness.main(["--evidence-dir", tmp,
                                "--require-ready"]), 1)
            self.assertEqual(
                readiness.main(["--evidence-dir", tmp,
                                "--issue", "999"]), 2)
            self.assertEqual(
                readiness.main(["--evidence-dir",
                                str(Path(tmp) / "absent")]), 2)

    def test_strict_flags_invalid_but_not_missing_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertEqual(
                readiness.main(["--evidence-dir", tmp, "--strict"]), 0)
            (directory / "366.json").write_text("{bad", encoding="utf-8")
            self.assertEqual(
                readiness.main(["--evidence-dir", tmp, "--strict"]), 1)


if __name__ == "__main__":
    unittest.main()
