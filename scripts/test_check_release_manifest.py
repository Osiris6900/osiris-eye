import hashlib
import unittest
from check_release_manifest import loads, validate

def _d(label, n=64):
    return hashlib.sha256(label.encode()).hexdigest()[:n]

class ReleaseManifestTests(unittest.TestCase):
    def record(self):
        return {"commit_sha":_d("commit",40),"clean_checkout":True,"ci_passed":True,"security_review_signed":True,"paper_reconciliation_passed":True,"kill_switch_test_passed":True,"operator_approval":True,"p2p_evidence_sha256":_d("p2p"),"artifact_sha256":_d("artifact"),"backup_restore_test_passed":True,"live_trading_enabled":False,
                "staging_smoke_passed":True,"sbom_verified":True,"provenance_verified":True,
                "metrics_alerts_verified":True,"restore_drill_passed":True,
                "sbom_sha256":_d("sbom"),"provenance_sha256":_d("provenance"),
                "staging_report_sha256":_d("staging"),"restore_report_sha256":_d("restore")}
    def test_valid_shape(self): self.assertEqual(validate(self.record()), [])
    def test_missing_deployment_evidence_denied(self):
        for field in ("staging_smoke_passed", "sbom_verified", "provenance_verified",
                      "metrics_alerts_verified", "restore_drill_passed"):
            record = self.record()
            record[field] = False
            self.assertTrue(validate(record), field)

    def test_missing_evidence_digest_denied(self):
        for field in ("sbom_sha256", "provenance_sha256", "staging_report_sha256",
                      "restore_report_sha256"):
            record = self.record()
            record[field] = "invalid"
            self.assertTrue(validate(record), field)

    def test_missing_approval(self):
        r=self.record(); r["operator_approval"]=False; self.assertTrue(validate(r))
    def test_live_enabled_denied(self):
        r=self.record(); r["live_trading_enabled"]=True; self.assertTrue(validate(r))
    def test_missing_artifact_hash(self):
        r=self.record(); r["artifact_sha256"]=""; self.assertTrue(validate(r))
    def test_missing_backup_restore_evidence_denied(self):
        r=self.record(); r["backup_restore_test_passed"]=False; self.assertTrue(validate(r))
    def test_filler_digests_denied(self):
        for field in ("commit_sha", "artifact_sha256", "sbom_sha256"):
            r=self.record(); r[field]=("a"*40 if field=="commit_sha" else "ab"*32)
            self.assertTrue(validate(r), field)
    def test_duplicate_json_keys_rejected(self):
        with self.assertRaises(ValueError):
            loads('{"ci_passed": false, "ci_passed": true}')
if __name__=="__main__": unittest.main()
