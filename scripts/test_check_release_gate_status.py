"""Inventory rules for the release-gate status manifest."""
import copy
import json
import unittest
from pathlib import Path

from check_release_gate_status import (
    DOC_PATH,
    MANIFEST_PATH,
    ROOT,
    collect_facts,
    validate,
    validate_document,
    validate_evidence_paths,
)


class ReleaseGateInventoryTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        self.facts = collect_facts(ROOT)

    def test_checked_in_inventory_matches_worktree_and_doc(self):
        self.assertEqual(validate(self.manifest, self.facts), [])
        document = DOC_PATH.read_text(encoding="utf-8")
        self.assertEqual(validate_document(self.manifest, document), [])
        self.assertIn("5176eae8843a1e5144ac903f37843fe9bb46cdd9", document)

    def test_only_evidenced_rows_are_implemented(self):
        implemented = [item["id"] for item in self.manifest["items"] if item["status"] == "Implemented with evidence"]
        self.assertEqual(implemented, ["T02", "T03", "T05"])
        self.assertFalse(self.manifest["live_trading_authorized"])

    def test_implemented_without_ci_run_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence"] = ["docs/ROADMAP.md"]
        errors = validate(manifest, self.facts)
        self.assertTrue(any("CI run URL" in error for error in errors))

    def test_malformed_ci_run_urls_are_rejected(self):
        for bad_url in (
            "https://github.com/Osiris6900/osiris-eye/actions/runs/not-a-run",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/123/extra",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/0",
            "https://github.com/other/repo/actions/runs/123",
        ):
            with self.subTest(url=bad_url):
                manifest = copy.deepcopy(self.manifest)
                manifest["items"][1]["evidence"] = [bad_url]
                errors = validate(manifest, self.facts)
                self.assertTrue(any("CI run URL" in error for error in errors))

    def test_partial_without_blocker_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["blocker"] = " "
        self.assertTrue(any("T01" in error for error in validate(manifest, self.facts)))

    def test_false_acceptance_flag_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["status"] = "Implemented with evidence"
        errors = validate(manifest, self.facts)
        self.assertTrue(any("acceptance_satisfied" in error for error in errors))

    def test_stale_mutable_action_count_is_rejected(self):
        facts = copy.deepcopy(self.facts)
        facts["mutable_action_uses"] = 59
        self.assertTrue(any("mutable_action_uses" in error for error in validate(self.manifest, facts)))

    def test_checked_in_evidence_paths_exist(self):
        self.assertEqual(validate_evidence_paths(self.manifest, ROOT), [])

    def test_missing_evidence_path_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"].append("docs/evidence/does-not-exist.md")
        errors = validate_evidence_paths(manifest, ROOT)
        self.assertTrue(any("T01" in error and "does-not-exist" in error for error in errors))

    def test_evidence_path_escaping_repository_is_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"].append("../outside/evidence.md")
        errors = validate_evidence_paths(manifest, ROOT)
        self.assertTrue(any("stay in the repository" in error for error in errors))

    def test_artifact_names_and_urls_are_not_treated_as_paths(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["evidence"] = [
            "capacity-report-1-1 (downloaded ZIP SHA-256: " + "0" * 64 + ")",
            "https://github.com/Osiris6900/osiris-eye/actions/runs/1",
        ]
        self.assertEqual(validate_evidence_paths(manifest, ROOT), [])

    def test_document_must_repeat_status(self):
        self.assertTrue(any("T02" in error for error in validate_document(self.manifest, "T02 missing")))



    def _flip(self, gate_id):
        manifest = copy.deepcopy(self.manifest)
        item = next(i for i in manifest["items"] if i["id"] == gate_id)
        item.update(status="Implemented with evidence", acceptance_satisfied=True,
                    evidence=["https://github.com/Osiris6900/osiris-eye/actions/runs/123"],
                    evidence_commits=["a" * 40])
        item.pop("blocker", None)
        return manifest, item

    def test_external_gate_cannot_be_flipped_without_signoff(self):
        for gate in ("T06", "T09", "T18", "T20"):
            manifest, _ = self._flip(gate)
            self.assertTrue(any("independent_signoff" in e for e in validate(manifest, self.facts)), gate)

    def test_external_gate_signoff_must_bind_candidate_and_artifact(self):
        manifest, item = self._flip("T20")
        item["independent_signoff"] = {
            "reviewer": "Jane Reviewer", "organization": "Independent Assurance Ltd",
            "candidate_commit": "c" * 40, "artifact_sha256": "not-a-digest",
            "decision": "approved_live", "date": "2999-01-01"}
        errors = validate(manifest, self.facts)
        for needle in ("candidate_commit", "artifact_sha256", "approved_paper_only", "date"):
            self.assertTrue(any(needle in e for e in errors), needle)

    def test_placeholder_signoff_rejected_and_real_shape_accepted(self):
        manifest, item = self._flip("T06")
        item["independent_signoff"] = {
            "reviewer": "PENDING", "organization": "operator",
            "candidate_commit": "a" * 40, "artifact_sha256": "b" * 64,
            "decision": "approved_paper_only", "date": "2026-01-01"}
        self.assertTrue(any("placeholder" in e for e in validate(manifest, self.facts)))
        item["independent_signoff"].update(reviewer="Jane Reviewer",
                                           organization="Independent Assurance Ltd")
        self.assertEqual(validate(manifest, self.facts), [])

    def test_malformed_or_duplicate_evidence_commits_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][1]["evidence_commits"] = ["a" * 40, "not-a-sha", "a" * 40]
        self.assertTrue(any("evidence_commit" in e for e in validate(manifest, self.facts)))

    def test_bool_open_pr_rejected(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["items"][0]["open_prs"] = [True]
        self.assertTrue(any("open_prs" in e for e in validate(manifest, self.facts)))

if __name__ == "__main__":
    unittest.main()
