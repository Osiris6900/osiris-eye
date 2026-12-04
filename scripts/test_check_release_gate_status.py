"""Inventory rules for the release-gate status manifest."""
import copy
import io
import tempfile
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from check_release_gate_status import (
    DOC_PATH,
    MANIFEST_PATH,
    ROOT,
    collect_facts,
    main,
    validate,
    validate_document,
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

    def test_refresh_facts_refuses_to_replace_missing_historical_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "release-gate-status.json"
            manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
            original = manifest_path.read_bytes()
            stderr = io.StringIO()
            with patch("check_release_gate_status.commit_exists", return_value=False):
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
                    main(["--manifest", str(manifest_path), "--refresh-facts"])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("git fetch --unshallow origin", stderr.getvalue())
            self.assertEqual(manifest_path.read_bytes(), original)

    def test_refresh_facts_preserves_existing_baseline_and_acceptance(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "release-gate-status.json"
            expected_facts = self.manifest["facts"].copy()
            self.manifest["facts"]["mutable_action_uses"] = 99
            manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
            with patch("check_release_gate_status.commit_exists", return_value=True):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(main(["--manifest", str(manifest_path), "--refresh-facts"]), 0)
            updated = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["facts"], expected_facts)
            self.assertEqual(updated["baseline_commit"], self.manifest["baseline_commit"])
            self.assertEqual(updated["items"], self.manifest["items"])
            self.assertFalse(updated["live_trading_authorized"])

    def test_document_must_repeat_status(self):
        self.assertTrue(any("T02" in error for error in validate_document(self.manifest, "T02 missing")))


if __name__ == "__main__":
    unittest.main()
