#!/usr/bin/env python3
"""The default fuzz-smoke command must say that no fuzzer ran."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_p2p_wire_fuzz_smoke.py"


class WireFuzzSmokeTest(unittest.TestCase):
    def test_default_run_is_not_a_campaign(self):
        completed = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertEqual(report["schema"], "osiris.p2p.wire-fuzz-smoke.v1")
        self.assertFalse(report["executed"])
        self.assertFalse(report["fuzz_campaign_complete"])
        self.assertFalse(report["independent_audit"])
        self.assertFalse(report["live_trading_authorized"])
        self.assertEqual(report["evidence_class"], "harness_not_executed")
        self.assertEqual(len(report["targets"]), 5)

    def test_require_execution_fails_when_nothing_ran(self):
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--require-execution"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(completed.returncode, 2)
        report = json.loads(completed.stdout)
        self.assertFalse(report["executed"])


if __name__ == "__main__":
    unittest.main()
