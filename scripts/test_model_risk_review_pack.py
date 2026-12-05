"""The synthetic review pack is a fixture. It is not model-risk approval."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/quant-api/src"))
sys.path.insert(0, str(ROOT / "scripts"))

from build_model_risk_review_pack import main as build_main
from check_model_risk_review_pack import main as check_main
from osiris_api.model_risk_review_pack import (
    build_synthetic_review_pack,
    check_review_pack,
)

COMMIT = "a" * 40


class ReviewPackTests(unittest.TestCase):
    def test_synthetic_pack_is_pending_and_stable(self):
        first = build_synthetic_review_pack(commit_sha=COMMIT, worktree_clean=True)
        second = build_synthetic_review_pack(commit_sha=COMMIT, worktree_clean=True)
        self.assertEqual(first, second)
        checked = check_review_pack(first)
        self.assertTrue(checked["pack_valid"])
        self.assertFalse(checked["independent_review_verified"])
        self.assertFalse(checked["gates_accepted"])
        self.assertFalse(checked["t11_accepted"])
        self.assertFalse(checked["t12_accepted"])
        self.assertFalse(checked["t13_accepted"])
        self.assertFalse(checked["live_trading_authorized"])
        self.assertEqual(first["decision"], "pending")
        self.assertFalse(first["vendor_rights_claimed"])
        self.assertEqual(first["evidence_class"], "process_level_synthetic_fixture")
        self.assertEqual(first["risk_governance"]["approver"], None)
        self.assertFalse(first["walk_forward_report"]["blinded_holdout"])
        self.assertGreater(first["walk_forward_report"]["fold_count"], 0)

    def test_acceptance_bit_or_missing_blocker_is_rejected(self):
        pack = build_synthetic_review_pack(commit_sha=COMMIT, worktree_clean=False)
        forged = dict(pack)
        forged["t11_accepted"] = True
        checked = check_review_pack(forged)
        self.assertFalse(checked["pack_valid"])
        self.assertFalse(checked["independent_review_verified"])
        self.assertFalse(checked["gates_accepted"])
        shortened = dict(pack)
        shortened["blockers"] = pack["blockers"][:-1]
        shortened.pop("pack_sha256")
        self.assertFalse(check_review_pack(shortened)["pack_valid"])

    def test_cli_writes_a_pack_the_checker_accepts_as_structure_only(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "pack"
            code = build_main(["--output-dir", str(output), "--commit-sha", COMMIT])
            self.assertEqual(code, 0)
            payload = (output / "review-pack.json").read_text(encoding="utf-8")
            self.assertIn("process_level_synthetic_fixture", payload)
            self.assertEqual(check_main([str(output / "review-pack.json")]), 0)
            pack = json.loads(payload)
            self.assertFalse(pack["t11_accepted"])
            self.assertFalse(pack["live_trading_authorized"])
            pack["decision"] = "approved"
            forged = output / "forged.json"
            forged.write_text(json.dumps(pack), encoding="utf-8")
            self.assertEqual(check_main([str(forged)]), 1)


if __name__ == "__main__":
    unittest.main()
