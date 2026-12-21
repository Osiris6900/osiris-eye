"""Offline verifier tests for the local paper service-DR bundle."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from verify_paper_service_dr_artifacts import EXPECTED_SOURCE_FILES, verify


def make_sqlite(path: Path, note: str) -> bytes:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO ledger VALUES (1, ?)", (note,))
    return path.read_bytes()


def snapshot(fill_count: int) -> dict:
    return {
        "fill_count": fill_count,
        "live_execution": False,
        "broker_order_submitted": False,
    }


class VerifyPaperServiceDrArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        backup = make_sqlite(self.root / "service-online-backup.sqlite3", "backup")
        resumed = make_sqlite(self.root / "service-resumed.sqlite3", "resumed")
        self.report = {
            "schema": "osiris.local-paper-service-dr.v1",
            "passed": True,
            "candidate_commit": "b" * 40,
            "source_sha256": {name: "c" * 64 for name in EXPECTED_SOURCE_FILES},
            "working_tree_dirty": False,
            "scope": "one-local-host-disposable-authenticated-api-processes",
            "live_execution": False,
            "broker_order_submitted": False,
            "independent_hosts_verified": False,
            "production_service_recovery_verified": False,
            "rto_slo_certified": False,
            "rpo_slo_certified": False,
            "t18_release_gate_accepted": False,
            "authenticated_api_tested": True,
            "previous_process_credential_refused": True,
            "actual_primary_sigkill": True,
            "api_outage_observed": True,
            "consistent_online_backup_tested": True,
            "different_database_restore_tested": True,
            "same_loopback_port_rebound": True,
            "lost_intent_reapplied_once": True,
            "resumed_intent_replay_verified": True,
            "backup_file": "service-online-backup.sqlite3",
            "resumed_file": "service-resumed.sqlite3",
            "backup_sha256": hashlib.sha256(backup).hexdigest(),
            "resumed_database_sha256": hashlib.sha256(resumed).hexdigest(),
            "backup_snapshot": snapshot(1),
            "acknowledged_before_failure": snapshot(2),
            "recovered_before_replay": snapshot(1),
            "resumed_snapshot": snapshot(2),
            "measured_rto_ms_local_only": 100.0,
            "recovery_point_age_at_failure_ms_local_only": 50.0,
            "latest_lost_ack_age_at_failure_ms_local_only": 10.0,
            "acknowledged_fills_missing_at_restore": 1,
            "backed_up_intent_replays_verified": 2,
            "limitations": ["one local host"],
        }
        self.write_artifacts()

    def write_artifacts(self):
        (self.root / "service-recovery-report.json").write_text(
            json.dumps(self.report, sort_keys=True))
        manifest = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(self.root.iterdir())
            if p.is_file() and p.name != "files-sha256.json"
        }
        (self.root / "files-sha256.json").write_text(json.dumps(manifest, sort_keys=True))

    def test_valid_bundle_and_commit_binding(self):
        self.assertEqual(verify(self.root), [])
        self.assertEqual(verify(self.root, expected_commit="b" * 40), [])
        self.assertTrue(verify(self.root, expected_commit="d" * 40))

    def test_expected_source_files_match_producer(self):
        try:
            from scripts.run_paper_service_dr_exercise import SOURCE_FILES
        except ImportError:
            self.skipTest("quant-api package not installed in this environment")
        self.assertEqual(tuple(SOURCE_FILES), EXPECTED_SOURCE_FILES)

    def test_garbage_database_rejected_despite_matching_digests(self):
        garbage = b"not-a-database"
        (self.root / "service-online-backup.sqlite3").write_bytes(garbage)
        self.report["backup_sha256"] = hashlib.sha256(garbage).hexdigest()
        self.write_artifacts()
        self.assertTrue(any("sqlite_integrity_failed" in e for e in verify(self.root)))

    def test_zero_rpo_claim_rejected(self):
        self.report["acknowledged_fills_missing_at_restore"] = 0
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_recovered_past_backup_point_rejected(self):
        self.report["recovered_before_replay"] = snapshot(2)
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_forged_gate_acceptance_rejected(self):
        self.report["t18_release_gate_accepted"] = True
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_failed_report_rejected(self):
        self.report["passed"] = False
        self.report["error"] = {"type": "ValueError", "message": "x"}
        self.write_artifacts()
        self.assertTrue(verify(self.root))

    def test_manifest_tamper_rejected(self):
        (self.root / "files-sha256.json").write_text("{}")
        self.assertTrue(verify(self.root))

    def test_extra_artifact_rejected(self):
        (self.root / "extra.log").write_text("x")
        self.assertTrue(verify(self.root))


if __name__ == "__main__":
    unittest.main()
