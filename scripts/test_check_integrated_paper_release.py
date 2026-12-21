import unittest
from check_integrated_paper_release import REQUIRED, validate

class IntegratedPaperReleaseTests(unittest.TestCase):
    def record(self):
        return {**{key: True for key in REQUIRED}, "commit_sha": "33f07a2" + "b" * 33, "live_trading_enabled": False, "live_trading_authorized": False, "test_mode": "paper", "external_order_count": 0}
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

if __name__ == "__main__":
    unittest.main()
