import unittest
from check_release_readiness import REQUIRED, assess

def bound(checks):
    return {"schema": "osiris.release_evidence.v1", "checks": checks,
            "live_trading_authorized": False, "candidate_commit": "a" * 40,
            "artifact_sha256s": ["b" * 64]}

class ReleaseGateTests(unittest.TestCase):
    def test_missing_evidence_blocks(self):
        self.assertFalse(assess({"schema": "osiris.release_evidence.v1", "checks": {}})["ready"])

    def test_partial_evidence_blocks(self):
        report = assess({"schema": "osiris.release_evidence.v1", "checks": {REQUIRED[0]: True}})
        self.assertIn("paper_ledger_reconciliation", report["missing"])

    def test_explicit_checks_pass(self):
        self.assertTrue(assess(bound({x: True for x in REQUIRED}))["ready"])

    def test_string_true_does_not_pass(self):
        self.assertFalse(assess({"schema": "osiris.release_evidence.v1", "checks": {x: "true" for x in REQUIRED}})["ready"])


    def test_bare_booleans_not_ready(self):
        self.assertFalse(assess({"schema": "osiris.release_evidence.v1",
                                 "checks": {x: True for x in REQUIRED}})["ready"])
    def test_live_trading_record_never_ready(self):
        record = bound({x: True for x in REQUIRED}); record["live_trading_authorized"] = True
        report = assess(record)
        self.assertFalse(report["ready"]); self.assertFalse(report["live_trading_authorized"])
    def test_duplicate_artifact_digests_not_ready(self):
        record = bound({x: True for x in REQUIRED}); record["artifact_sha256s"] *= 2
        self.assertFalse(assess(record)["ready"])

if __name__ == "__main__":
    unittest.main()
