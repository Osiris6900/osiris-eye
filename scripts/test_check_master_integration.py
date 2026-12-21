import hashlib
import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from check_master_integration import EVIDENCE_SCHEMA, GATES, TRACK_GATES, validate

SHA = "33f07a2" + "b" * 33
TODAY = date.today().isoformat()

def evidence_for(name):
    if name == "security_review":
        return {"decision": "approved", "commit_sha": SHA, "independent": True,
                "live_trading_authorized": False,
                "reviewer": "Example external reviewer",
                "organization": "Example audit firm", "review_date": TODAY,
                "report_reference": "example-report-001", "scope": "P2P and risk",
                "unresolved_critical_high": 0, "findings": []}
    return {"schema": EVIDENCE_SCHEMA, "gate": name, "commit_sha": SHA,
            "passed": True, "independent": True, "attestor": f"reviewer-{name}",
            "evidence_source": f"ci://example/{name}", "summary": f"{name} evidence",
            "generated_at": TODAY, "live_trading_authorized": False}

class MasterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        gates = {}
        for name in GATES:
            artifact = f"{name}.json"
            path = self.root / artifact
            path.write_text(json.dumps(evidence_for(name)), encoding="utf-8")
            gates[name] = {"passed": True, "commit_sha": SHA, "artifact": artifact,
                           "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        self.record = {"commit_sha": SHA, "live_trading_enabled": False,
                       "live_trading_authorized": False, "gates": gates}

    def rewrite(self, name, payload):
        path = self.root / f"{name}.json"
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                        encoding="utf-8")
        self.record["gates"][name]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()

    def test_valid_shape_and_digests(self):
        self.assertEqual(validate(self.record, self.root), [])

    def test_all_seven_tracks_have_gates(self):
        self.assertEqual(len(TRACK_GATES), 7)
        for track in ("browser_e2e", "dashboard_backend", "canonical_paper_account",
                      "model_oos_walkforward", "ops_ha_rto_rpo"):
            self.assertIn(track, GATES)

    def test_missing_track_gate_fails(self):
        for name in ("browser_e2e", "dashboard_backend", "canonical_paper_account",
                     "model_oos_walkforward", "ops_ha_rto_rpo", "security_review"):
            record = json.loads(json.dumps(self.record))
            del record["gates"][name]
            self.assertTrue(validate(record, self.root), name)

    def test_live_trading_authorized_true_fails(self):
        self.record["live_trading_authorized"] = True
        self.assertTrue(validate(self.record, self.root))

    def test_missing_live_trading_authorized_fails(self):
        del self.record["live_trading_authorized"]
        self.assertTrue(validate(self.record, self.root))

    def test_unknown_manifest_key_fails(self):
        self.record["release_approved"] = True
        self.assertTrue(validate(self.record, self.root))

    def test_copied_artifact_content_fails(self):
        # Distinct paths, identical bytes: previously passed for every gate.
        raw = (self.root / "kill_switch.json").read_bytes()
        (self.root / "risk_limits.json").write_bytes(raw)
        self.record["gates"]["risk_limits"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.assertTrue(validate(self.record, self.root))

    def test_dot_slash_reused_artifact_fails(self):
        self.record["gates"]["risk_limits"]["artifact"] = "./kill_switch.json"
        self.record["gates"]["risk_limits"]["sha256"] = \
            self.record["gates"]["kill_switch"]["sha256"]
        self.assertTrue(validate(self.record, self.root))

    def test_hardlinked_artifact_fails(self):
        target = self.root / "risk_limits.json"
        target.unlink()
        os.link(self.root / "kill_switch.json", target)
        self.record["gates"]["risk_limits"]["sha256"] = \
            self.record["gates"]["kill_switch"]["sha256"]
        self.assertTrue(validate(self.record, self.root))

    def test_free_text_evidence_fails(self):
        self.rewrite("risk_limits", "independent evidence, trust me")
        self.assertTrue(validate(self.record, self.root))

    def test_evidence_for_wrong_gate_fails(self):
        payload = evidence_for("kill_switch")
        payload["summary"] = "unique summary"
        self.rewrite("risk_limits", payload)
        self.assertTrue(validate(self.record, self.root))

    def test_self_attested_evidence_fails(self):
        payload = evidence_for("risk_limits"); payload["independent"] = False
        self.rewrite("risk_limits", payload)
        self.assertTrue(validate(self.record, self.root))

    def test_future_and_stale_evidence_fail(self):
        for when in ((date.today() + timedelta(days=30)).isoformat(),
                     (date.today() - timedelta(days=400)).isoformat()):
            payload = evidence_for("risk_limits"); payload["generated_at"] = when
            self.rewrite("risk_limits", payload)
            self.assertTrue(validate(self.record, self.root), when)

    def test_evidence_live_flag_fails(self):
        payload = evidence_for("risk_limits"); payload["broker_order_submitted"] = True
        self.rewrite("risk_limits", payload)
        self.assertTrue(validate(self.record, self.root))

    def test_duplicate_json_keys_fail(self):
        self.rewrite("risk_limits",
                     '{"schema": "%s", "passed": false, "passed": true}' % EVIDENCE_SCHEMA)
        self.assertTrue(validate(self.record, self.root))

    def test_placeholder_commit_fails(self):
        self.record["commit_sha"] = "a" * 40
        self.assertTrue(validate(self.record, self.root))

    def test_wrong_commit_fails(self):
        self.record["gates"]["kill_switch"]["commit_sha"] = "c" * 39 + "d"
        self.assertTrue(validate(self.record, self.root))

    def test_false_gate_fails(self):
        self.record["gates"]["risk_limits"]["passed"] = False
        self.assertTrue(validate(self.record, self.root))

    def test_tampered_artifact_fails(self):
        self.root.joinpath("risk_limits.json").write_text("tampered", encoding="utf-8")
        self.assertTrue(validate(self.record, self.root))

    def test_path_traversal_fails(self):
        self.record["gates"]["operator_rbac"]["artifact"] = "../outside"
        self.assertTrue(validate(self.record, self.root))

    def test_reused_artifact_fails(self):
        self.record["gates"]["risk_limits"]["artifact"] = "kill_switch.json"
        self.record["gates"]["risk_limits"]["sha256"] = \
            self.record["gates"]["kill_switch"]["sha256"]
        self.assertTrue(validate(self.record, self.root))

    def test_oversized_artifact_fails(self):
        path = self.root / "risk_limits.json"
        path.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
        self.record["gates"]["risk_limits"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertTrue(validate(self.record, self.root))

    def test_empty_evidence_fails(self):
        path = self.root / "risk_limits.json"
        path.write_bytes(b"")
        self.record["gates"]["risk_limits"]["sha256"] = hashlib.sha256(b"").hexdigest()
        self.assertTrue(validate(self.record, self.root))

    def test_symlinked_evidence_directory_fails(self):
        target = self.root / "actual"; target.mkdir()
        (target / "report.json").write_text(json.dumps(evidence_for("risk_limits")))
        (self.root / "linked").symlink_to(target, target_is_directory=True)
        self.record["gates"]["risk_limits"]["artifact"] = "linked/report.json"
        self.record["gates"]["risk_limits"]["sha256"] = hashlib.sha256(
            (target / "report.json").read_bytes()).hexdigest()
        self.assertTrue(validate(self.record, self.root))

    def test_unapproved_security_review_fails(self):
        review = evidence_for("security_review"); review["decision"] = "pending"
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_wrong_commit_fails(self):
        review = evidence_for("security_review"); review["commit_sha"] = "c" * 39 + "d"
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_future_date_fails(self):
        review = evidence_for("security_review"); review["review_date"] = "2999-01-01"
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_high_findings_fail(self):
        review = evidence_for("security_review"); review["unresolved_critical_high"] = 1
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_open_high_finding_fails(self):
        review = evidence_for("security_review")
        review["findings"] = [{"id": "SEC-1", "severity": "high", "status": "open"}]
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_duplicate_finding_ids_fail(self):
        review = evidence_for("security_review")
        review["findings"] = [{"id": "SEC-1", "severity": "low", "status": "resolved"},
                              {"id": "SEC-1", "severity": "low", "status": "resolved"}]
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_security_review_invalid_date_fails(self):
        review = evidence_for("security_review"); review["review_date"] = "not-a-date"
        self.rewrite("security_review", review)
        self.assertTrue(validate(self.record, self.root))

    def test_live_trading_fails(self):
        self.record["live_trading_enabled"] = True
        self.assertTrue(validate(self.record, self.root))

if __name__ == "__main__":
    unittest.main()
