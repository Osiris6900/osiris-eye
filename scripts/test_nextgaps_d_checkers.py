"""Next-gaps slice D: huge-int evidence must fail closed, not crash.

math.isfinite(10**400) raises OverflowError; evidence checkers must
turn that into a rejection verdict instead of a traceback.
PAPER-ONLY throughout.
"""
import unittest

import check_deploy_recovery
import check_integrated_paper_release
import check_market_data_contract
import check_p2p_capacity_evidence
import check_p2p_load_acceptance
import check_second_host_matrix_evidence

HUGE = 10 ** 400


class HugeIntCheckerTests(unittest.TestCase):
    def test_finite_helpers_reject_huge_int(self):
        self.assertFalse(
            check_p2p_capacity_evidence._finite_nonnegative(HUGE))
        self.assertFalse(check_second_host_matrix_evidence._is_num(HUGE))
        self.assertFalse(check_deploy_recovery._finite(HUGE))
        self.assertFalse(check_integrated_paper_release._finite(HUGE))
        self.assertFalse(check_market_data_contract._finite(HUGE))

    def test_load_acceptance_number_rejects_huge_int(self):
        with self.assertRaises(ValueError):
            check_p2p_load_acceptance._number(HUGE, "x")

    def test_market_data_huge_max_delay_rejected(self):
        failures = check_market_data_contract.validate([{}], HUGE)
        self.assertTrue(failures)


if __name__ == "__main__":
    unittest.main()
