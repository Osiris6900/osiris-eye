import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from verify_paper_dr_artifacts import verify


def make_sqlite(path: Path) -> bytes:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO ledger VALUES (1, 'synthetic-paper-only')")
    return path.read_bytes()


class VerifyPaperDrArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        backup = make_sqlite(self.root / "local-paper-backup.sqlite3")
        (self.root / "local-paper-restored.sqlite3").write_bytes(backup)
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
            "live_execution": False,
            "broker_order_submitted": False,
            "rto_slo_certified": False,
            "rpo_slo_certified": False,
            "lost_intent_reapplied_once": True,
            "resumed_intent_replay_verified": True,
            "t18_release_gate_accepted": False,
            "commit_sha": "a" * 40,
            "github_run_url": None,
            "backup_file": "local-paper-backup.sqlite3",
            "restored_file": "local-paper-restored.sqlite3",
            "backup_sha256": digest,
            "restored_sha256": digest,
            "initial_fill_count": 1,
            "restored_fill_count": 1,
            "acknowledged_fill_count_before_failure": 2,
            "post_backup_acknowledged_fills_missing_at_restore": 1,
            "standby_fill_count_after_resume": 2,
            "audit_event_count": 3,
            "restore_elapsed_ms_local_only": 12.5,
            "measured_rto_ms_local_only": 13.0,
            "recovery_point_age_at_failure_ms_local_only": 40.0,
            "latest_lost_ack_age_at_failure_ms_local_only": 5.0,
            "switch_elapsed_ms_local_only": 9.0,
        }
        self.write_artifacts()

    def write_artifacts(self):
        (self.root / "local-paper-recovery-report.json").write_text(json.dumps(self.report))
        lines = [
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
            for p in sorted(self.root.iterdir())
            if p.is_file() and not p.is_symlink() and p.name != "sha256-manifest.txt"
        ]
        (self.root / "sha256-manifest.txt").write_text("".join(lines))

    def test_valid_local_artifacts(self):
        self.assertEqual(verify(self.root), [])

    def test_garbage_bytes_are_not_a_sqlite_backup(self):
        # Digest agreement over non-SQLite bytes must not verify.
        garbage = b"synthetic-paper-ledger-only"
        for name in ("local-paper-backup.sqlite3", "local-paper-restored.sqlite3"):
            (self.root / name).write_bytes(garbage)
        digest = hashlib.sha256(garbage).hexdigest()
        self.report["backup_sha256"] = digest
        self.report["restored_sha256"] = digest
        self.write_artifacts()
        self.assertTrue(any("sqlite_integrity_failed" in e for e in verify(self.root)))

    def test_zero_rpo_claim_rejected(self):
        self.report["post_backup_acknowledged_fills_missing_at_restore"] = 0
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_missing_rpo_measurement_rejected(self):
        del self.report["recovery_point_age_at_failure_ms_local_only"]
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_integer_true_claim_rejected(self):
        self.report["actual_backup_restore_tested"] = 1
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_forged_run_url_rejected(self):
        self.report["github_run_url"] = "https://example.org/actions/runs/1"
        self.write_artifacts()
        self.assertTrue(verify(self.root))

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
