#!/usr/bin/env python3
"""The single-runner receipt-intent harness must fail closed and stay labelled."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_single_runner_receipt_intent as harness
import verify_receipt_intent_artifact as verifier


class SingleRunnerReceiptIntentTests(unittest.TestCase):
    def test_harness_and_verifier_agree_and_do_not_accept_t19(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "receipt-intent.json"
            completed = subprocess.run(
                [sys.executable, str(harness.__file__), "--output", str(output)],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
            raw = output.read_bytes()
            report = json.loads(raw)
            self.assertEqual(verifier.verify(
                report, raw, output.with_suffix(".json.sha256").read_text(),
                artifact_name=output.name,
            ), [])
            self.assertFalse(report["t19_gate_accepted"])
            self.assertFalse(report["rust_e2ee_exercised"])
            self.assertEqual(report["evidence_class"], "single-runner-process")
            checked = subprocess.run(
                [sys.executable, str(verifier.__file__), "--artifact", str(output)],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(checked.returncode, 0, checked.stdout)
            self.assertFalse(json.loads(checked.stdout)["t19_gate_accepted"])

    def test_verifier_rejects_a_relabelled_gate_or_live_order(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "receipt-intent.json"
            subprocess.run(
                [sys.executable, str(harness.__file__), "--output", str(output)],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            report = json.loads(output.read_text())
            report["t19_gate_accepted"] = True
            report["live_execution"] = True
            raw = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
            sidecar = __import__("hashlib").sha256(raw).hexdigest() + "  receipt-intent.json\n"
            errors = verifier.verify(report, raw, sidecar, artifact_name="receipt-intent.json")
            self.assertTrue(any("t19_gate_accepted" in item for item in errors))
            self.assertTrue(any("live_execution" in item for item in errors))

    def test_output_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "receipt-intent.json"
            output.write_text("keep\n")
            completed = subprocess.run(
                [sys.executable, str(harness.__file__), "--output", str(output)],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(output.read_text(), "keep\n")


if __name__ == "__main__":
    unittest.main()
