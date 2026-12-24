import copy
import unittest
from check_paper_failure_matrix import SCENARIOS, validate

SHA = "3f794c12ec28ac91fb16931ff7a30619a239fb9f"
URL = "https://github.com/Osiris6900/osiris-eye/actions/runs/123"

def sample():
    return {"commit_sha": SHA, "live_execution_enabled": False,
            "scenarios": {name: {"passed": True, "commit_sha": SHA,
                "orders_accepted_after_failure": 0, "unreconciled_orders": 0,
                "test_command": "pytest -q tests/test_failure_matrix.py",
                "ci_run_url": URL} for name in SCENARIOS}}

class FailureMatrixEvidenceTests(unittest.TestCase):
    def test_valid_shape(self):
        self.assertEqual(validate(sample()), [])
    def test_missing_scenario(self):
        r = sample(); del r["scenarios"]["kill_switch"]
        self.assertTrue(validate(r))
    def test_unblocked_order_fails(self):
        r = sample(); r["scenarios"]["stale_data_rejection"]["orders_accepted_after_failure"] = 1
        self.assertTrue(validate(r))
    def test_restart_unreconciled_fails(self):
        r = sample(); r["scenarios"]["restart_recovery"]["unreconciled_orders"] = 1
        self.assertTrue(validate(r))
    def test_live_execution_fails(self):
        r = sample(); r["live_execution_enabled"] = True
        self.assertTrue(validate(r))
    def test_missing_ci_fails(self):
        r = sample(); r["scenarios"]["kill_switch"]["ci_run_url"] = ""
        self.assertTrue(validate(r))

    def test_bool_and_float_zero_counts_fail(self):
        r = sample(); r["scenarios"]["kill_switch"]["orders_accepted_after_failure"] = False
        self.assertTrue(validate(r))
        r = sample(); r["scenarios"]["kill_switch"]["unreconciled_orders"] = 0.0
        self.assertTrue(validate(r))


    def test_filler_sha_and_trivial_command_rejected(self):
        r = sample()
        r["commit_sha"] = "0" * 40
        for item in r["scenarios"].values():
            item["commit_sha"] = "0" * 40
        self.assertTrue(validate(r))
        for command in ("true", "echo ok", "pytest -q x\nrm -rf /"):
            r = sample()
            r["scenarios"]["kill_switch"]["test_command"] = command
            self.assertTrue(validate(r), command)
        r = sample()
        r["scenarios"]["kill_switch"]["extra"] = True
        self.assertTrue(validate(r))

if __name__ == "__main__":
    unittest.main()
