import unittest
from check_integrated_paper_release import REQUIRED, validate

class IntegratedPaperReleaseTests(unittest.TestCase):
    def record(self):
        return {**{key: True for key in REQUIRED}, "commit_sha": "33f07a2" + "b" * 33,
                "live_trading_enabled": False, "live_trading_authorized": False,
                "test_mode": "paper", "external_order_count": 0,
                "candidate_commit": "a" * 40, "artifact_sha256s": ["b" * 64],
                "measured_rto_seconds": 60, "measured_rpo_seconds": 5,
                "independent_signoff": {"reviewer": "Jane Reviewer",
                "organization": "Independent Assurance Ltd",
                "decision": "approved_paper_only"}}
    def test_complete_evidence_shape(self):
        self.assertEqual(validate(self.record()), [])
    def test_each_missing_gate_fails_closed(self):
        for key in REQUIRED:
            record = self.record()
            record[key] = False
            self.assertTrue(validate(record), key)
    def test_live_trading_denied(self):
        record = self.record()
        record["live_trading_enabled"] = True
        self.assertTrue(validate(record))
    def test_non_paper_mode_denied(self):
        record = self.record()
        record["test_mode"] = "live"
        self.assertTrue(validate(record))

    def test_external_order_denied(self):
        record = self.record()
        record["external_order_count"] = 1
        self.assertTrue(validate(record))

    def test_boolean_external_order_denied(self):
        record = self.record()
        record["external_order_count"] = False
        self.assertTrue(validate(record))

    def test_live_trading_authorized_denied(self):
        record = self.record(); record["live_trading_authorized"] = True
        self.assertTrue(validate(record))
    def test_missing_commit_denied(self):
        record = self.record(); del record["commit_sha"]
        self.assertTrue(validate(record))
    def test_unknown_key_denied(self):
        record = self.record(); record["release_approved"] = True
        self.assertTrue(validate(record))
    def test_nonobject_denied(self):
        self.assertTrue(validate([]))


    def test_bare_booleans_no_longer_pass(self):
        record = {**{key: True for key in REQUIRED}, "live_trading_enabled": False,
                  "test_mode": "paper", "external_order_count": 0}
        self.assertTrue(validate(record))
    def test_unbound_or_unmeasured_evidence_fails(self):
        for key, bad in (("candidate_commit", "abc"), ("artifact_sha256s", []),
                         ("artifact_sha256s", ["b" * 64, "b" * 64]),
                         ("measured_rto_seconds", -1), ("measured_rpo_seconds", float("nan")),
                         ("measured_rto_seconds", True)):
            record = self.record(); record[key] = bad
            self.assertTrue(validate(record), (key, bad))
    def test_signoff_must_be_paper_only_and_named(self):
        for signoff in (None, {"reviewer": "", "organization": "Org", "decision": "approved_paper_only"},
                        {"reviewer": "Jane", "organization": "Org", "decision": "approved_live"}):
            record = self.record(); record["independent_signoff"] = signoff
            self.assertTrue(validate(record), signoff)

if __name__ == "__main__":
    unittest.main()
