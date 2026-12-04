import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from verify_paper_dr_artifacts import verify


class VerifyPaperDrArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        backup = b"synthetic-paper-ledger-only"
        for name in ("local-paper-backup.sqlite3", "local-paper-restored.sqlite3"):
            (self.root / name).write_bytes(backup)
        digest = hashlib.sha256(backup).hexdigest()
        self.report = {
            "schema": "osiris.local-paper-ledger-dr.v1",
            "status": "passed",
            "scope": "single-runner-temporary-sqlite-paper-ledger",
            "temporary_fixture_only": True,
            "independent_hosts_verified": False,
            "production_service_recovery_verified": False,
            "actual_backup_restore_tested": True,
            "same_runner_standby_switch_tested": True,
            "real_dr_failover_tested": False,
            "rto_slo_certified": False,
            "rpo_slo_certified": False,
            "initial_fill_count": 1,
            "restored_fill_count": 1,
            "standby_fill_count_after_resume": 2,
            "live_execution": False,
            "broker_order_submitted": False,
            "t18_release_gate_accepted": False,
            "commit_sha": "a" * 40,
            "backup_file": "local-paper-backup.sqlite3",
            "restored_file": "local-paper-restored.sqlite3",
            "backup_sha256": digest,
            "restored_sha256": digest,
        }
        self.write_artifacts()

    def write_artifacts(self):
        (self.root / "local-paper-recovery-report.json").write_text(json.dumps(self.report))
        lines = [
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
            for p in sorted(self.root.iterdir())
            if p.is_file() and p.name != "sha256-manifest.txt"
        ]
        (self.root / "sha256-manifest.txt").write_text("".join(lines))

    def test_valid_local_artifacts(self):
        self.assertEqual(verify(self.root), [])

    def test_inconsistent_recovery_metadata_rejected(self):
        original = self.report.copy()
        for key, value in (
            ("restored_fill_count", 0),
            ("standby_fill_count_after_resume", 1),
            ("initial_fill_count", True),
            ("actual_backup_restore_tested", False),
            ("rto_slo_certified", True),
            ("live_execution", 0),
        ):
            with self.subTest(key=key):
                self.report = {**original, key: value}
                self.write_artifacts()
                self.assertIn("invalid_report_" + key, verify(self.root))

    def test_invalid_manifest_encoding_returns_error(self):
        (self.root / "sha256-manifest.txt").write_bytes(b"\xff")
        self.assertIn("unreadable_artifact", verify(self.root))

    def test_tampered_backup_rejected(self):
        (self.root / "local-paper-backup.sqlite3").write_bytes(b"tampered")
        self.assertTrue(verify(self.root))

    def test_forged_production_claim_rejected(self):
        self.report["production_service_recovery_verified"] = True
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_forged_gate_acceptance_rejected(self):
        self.report["t18_release_gate_accepted"] = True
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_unexpected_artifact_rejected(self):
        (self.root / "extra.txt").write_text("unexpected")
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_forged_filename_rejected(self):
        self.report["backup_file"] = "../other.sqlite3"
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_symlink_artifact_rejected(self):
        target = self.root / "outside.txt"
        target.write_text("test")
        (self.root / "linked.txt").symlink_to(target)
        self.assertTrue(verify(self.root))

    def test_missing_manifest_rejected(self):
        (self.root / "sha256-manifest.txt").unlink()
        self.assertTrue(verify(self.root))

    def test_manifest_tamper_rejected(self):
        (self.root / "sha256-manifest.txt").write_text("fake")
        self.assertTrue(verify(self.root))


if __name__ == "__main__":
    unittest.main()
