import unittest
from master_integration_preflight import preflight

class PreflightTests(unittest.TestCase):
    def test_skip_cargo_never_reports_passed(self):
        report = preflight(skip_cargo=True)
        self.assertFalse(report["passed"])
        self.assertTrue(report["cargo_skipped"])
        self.assertFalse(report["complete"])
        self.assertIs(report["live_trading_authorized"], False)
    def test_missing_proposed_module_not_ok(self):
        report = preflight(skip_cargo=True)
        for check in report["checks"]:
            if check["check"] == "proposed-module":
                self.assertEqual(check["ok"], check["exists"])
                self.assertTrue(check["informational"])

if __name__ == "__main__":
    unittest.main()
