#!/usr/bin/env python3
"""Offline regression tests for the multi-host evidence classification boundary."""
import subprocess
import sys
import unittest
from pathlib import Path

from run_p2p_soak import measurement_class

class HostClassificationTests(unittest.TestCase):
    def test_distinct_hosts(self):
        m = {"a": {"host_fingerprint": "host-one"},
             "b": {"host_fingerprint": "host-two"}}
        self.assertEqual(measurement_class(m, False), "operator_attested_real_multi_host")
    def test_same_host_cannot_claim_multihost(self):
        m = {"a": {"host_fingerprint": "same"}, "b": {"host_fingerprint": "same"}}
        self.assertEqual(measurement_class(m, False), "single_host_process_regression")
    def test_local_agents_cannot_claim_multihost(self):
        m = {"a": {"host_fingerprint": "one"}, "b": {"host_fingerprint": "two"}}
        self.assertEqual(measurement_class(m, True), "single_host_process_regression")
    def test_one_host_cannot_claim_multihost(self):
        self.assertEqual(measurement_class({"a": {"host_fingerprint": "one"}}, False),
                         "single_host_process_regression")

    def test_missing_fingerprint_cannot_claim_multihost(self):
        m = {"a": {"host_fingerprint": "host-one"}, "b": {}}
        self.assertEqual(measurement_class(m, False), "single_host_process_regression")
    def test_empty_fingerprint_cannot_claim_multihost(self):
        m = {"a": {"host_fingerprint": "host-one"}, "b": {"host_fingerprint": " "}}
        self.assertEqual(measurement_class(m, False), "single_host_process_regression")

class SecondHostMatrixValidatorWiringTests(unittest.TestCase):
    def test_matrix_validator_suite_gates_transitively(self):
        # Direct workflow wiring is pending .github/workflows push
        # permission (docs/CI_WORKFLOW_WIRING_PENDING.md); until then this
        # ci.yml-gating suite executes the #366/#405 matrix validator
        # suite as a subprocess so a regression fails this step.
        suite = Path(__file__).with_name(
            "test_check_second_host_matrix_evidence.py")
        result = subprocess.run([sys.executable, str(suite)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
