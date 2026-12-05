#!/usr/bin/env python3
"""The scope pack must stay uncommissioned."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_reviewer_scope_pack as pack_check

ROOT = Path(__file__).resolve().parents[1]


class ReviewerScopePackTest(unittest.TestCase):
    def load(self):
        return json.loads((ROOT / "docs" / "P2P_REVIEWER_SCOPE_PACK.json").read_text())

    def test_current_pack_is_not_a_review(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check_reviewer_scope_pack.py")],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertFalse(result["t06_accepted"])
        self.assertFalse(result["independent_review_performed"])
        self.assertFalse(result["live_trading_authorized"])
        self.assertGreaterEqual(result["paths_checked"], 13)

    def test_claiming_acceptance_or_a_reviewer_fails(self):
        pack = self.load()
        pack["t06_accepted"] = True
        with self.assertRaises(ValueError):
            pack_check.evaluate(pack, ROOT)
        pack = self.load()
        pack["status"] = "commissioned"
        with self.assertRaises(ValueError):
            pack_check.evaluate(pack, ROOT)
        pack = self.load()
        pack["reviewer"]["organization"] = "Example Review LLC"
        with self.assertRaises(ValueError):
            pack_check.evaluate(pack, ROOT)


if __name__ == "__main__":
    unittest.main()
