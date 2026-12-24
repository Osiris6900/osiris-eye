"""Next-gaps slice C: evidence checkers must not launder duplicate JSON
keys or non-finite constants, must bound evidence reads, and must fail
closed (JSON verdict, exit 1) instead of traceback on malformed input.

Offline fixtures only; a passing shape check is never acceptance,
signoff, or live authorization.
"""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from check_cross_module_acceptance import STAGE_SCHEMA, STAGES, validate  # noqa: E402


def run_checker(script, *args):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / script), *map(str, args)],
        capture_output=True, text=True, cwd=ROOT)
    return proc.returncode, proc.stdout + proc.stderr


class StrictLoaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_outage_duplicate_key_cannot_launder_delivery(self):
        path = self.write("outage.json", (
            '{"samples":['
            '{"elapsed_ms":0,"connected":true,"delivered":true},'
            '{"elapsed_ms":100,"connected":false,"delivered":false},'
            '{"elapsed_ms":200,"connected":true,'
            '"delivered":false,"delivered":true}]}'))
        code, out = run_checker(
            "check_p2p_outage_recovery.py", path,
            "--outage-start-ms", 100, "--max-recovery-ms", 1000)
        self.assertEqual(code, 1, out)
        self.assertIn("duplicate", out)
        self.assertNotIn('"status": "pass"', out)

    def test_outage_nonfinite_constant_rejected(self):
        path = self.write("outage.json", (
            '{"samples":['
            '{"elapsed_ms":0,"connected":true,"delivered":true},'
            '{"elapsed_ms":100,"connected":false,"delivered":false},'
            '{"elapsed_ms":200,"connected":true,"delivered":true}],'
            '"pad":NaN}'))
        code, out = run_checker(
            "check_p2p_outage_recovery.py", path,
            "--outage-start-ms", 100, "--max-recovery-ms", 1000)
        self.assertEqual(code, 1, out)
        self.assertIn("non-finite", out)

    def test_operator_duplicate_role_cannot_launder_authorization(self):
        path = self.write("ops.json", (
            '[{"role":"viewer","role":"risk_officer",'
            '"action":"activate_kill_switch","authenticated":true}]'))
        code, out = run_checker("check_operator_permissions.py", path)
        self.assertEqual(code, 1, out)
        self.assertIn("duplicate", out)
        self.assertNotIn("Traceback", out)

    def test_operator_malformed_and_missing_fail_closed_no_traceback(self):
        path = self.write("ops.json", "{bad json")
        for target in (path, self.dir / "missing.json"):
            code, out = run_checker("check_operator_permissions.py", target)
            self.assertEqual(code, 1, out)
            self.assertNotIn("Traceback", out)
            self.assertFalse(json.loads(out)["passed"])

    def test_cross_module_malformed_manifest_fails_closed_no_traceback(self):
        path = self.write("manifest.json", "{bad json")
        for target in (path, self.dir / "missing.json"):
            code, out = run_checker(
                "check_cross_module_acceptance.py", target,
                "--evidence-dir", self.dir)
            self.assertEqual(code, 1, out)
            self.assertNotIn("Traceback", out)
            self.assertFalse(json.loads(out)["passed_offline_contract"])

    def test_cross_module_duplicate_payload_key_rejected(self):
        commit = "a" * 40
        url = "https://github.com/Osiris6900/osiris-eye/actions/runs/123"
        report = {"commit_sha": commit, "live_execution_enabled": False,
                  "t19_gate_accepted": False, "stages": {}}
        previous = None
        for i, name in enumerate(STAGES):
            payload = {
                "schema": STAGE_SCHEMA, "stage": name,
                "commit_sha": commit, "ci_run_url": url, "passed": True,
                "output_receipt_id": f"receipt-{i}",
                "input_receipt_id": previous,
                "live_execution_enabled": False,
                "broker_order_submitted": False,
                "mode": "paper_only",
                "paper_fill_simulated": name == "paper_execution",
            }
            raw = (json.dumps(payload, sort_keys=True) + "\n").encode()
            if name == "rust_p2p_receipt":
                # Digest-bound bytes that a first-wins parser reads as a
                # failed stage and a last-wins parser reads as passed.
                raw = raw.replace(b'"passed": true',
                                  b'"passed": false, "passed": true')
            (self.dir / f"{name}.json").write_bytes(raw)
            report["stages"][name] = {
                "passed": True, "commit_sha": commit, "ci_run_url": url,
                "artifact": f"{name}.json",
                "sha256": hashlib.sha256(raw).hexdigest(),
                "output_receipt_id": payload["output_receipt_id"],
                "input_receipt_id": previous,
            }
            previous = payload["output_receipt_id"]
        errors = validate(report, self.dir)
        self.assertTrue(any("duplicate" in e for e in errors), errors)

    def test_intake_pack_and_provenance_duplicate_keys_rejected(self):
        dup = self.write("dup.json", '{"paper_only":false,"paper_only":true}')
        cases = [
            ("check_external_crypto_review_intake.py", [dup]),
            ("check_model_risk_review_pack.py", [dup]),
            ("check_reviewer_scope_pack.py",
             ["--pack", dup, "--root", ROOT]),
            ("check_macro_news_provenance.py",
             [dup, "--now", "2026-12-25T00:00:00Z"]),
        ]
        for script, args in cases:
            with self.subTest(script=script):
                code, out = run_checker(script, *args)
                self.assertEqual(code, 1, out)
                self.assertIn("duplicate", out)
                self.assertNotIn("Traceback", out)

    def test_oversized_evidence_rejected_before_parse(self):
        big = self.write("big.json",
                         '{"pad":"' + "a" * 1_100_000 + '"}')
        cases = [
            ("check_p2p_outage_recovery.py",
             [big, "--outage-start-ms", 100, "--max-recovery-ms", 1000]),
            ("check_operator_permissions.py", [big]),
            ("check_cross_module_acceptance.py",
             [big, "--evidence-dir", self.dir]),
            ("check_external_crypto_review_intake.py", [big]),
            ("check_model_risk_review_pack.py", [big]),
            ("check_reviewer_scope_pack.py",
             ["--pack", big, "--root", ROOT]),
            ("check_macro_news_provenance.py",
             [big, "--now", "2026-12-25T00:00:00Z"]),
        ]
        for script, args in cases:
            with self.subTest(script=script):
                code, out = run_checker(script, *args)
                self.assertEqual(code, 1, out[:500])
                self.assertIn("too large", out)
                self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main()
