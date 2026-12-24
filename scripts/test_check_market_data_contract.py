import unittest
from check_market_data_contract import validate

class MarketDataTests(unittest.TestCase):
    def row(self):
        return {"symbol":"BTCUSD","source":"authorized_vendor","entitlement":"authorized","event_time":"2026-11-08T10:00:00Z","available_time":"2026-11-08T10:00:01Z","received_time":"2026-11-08T10:00:02Z","price":"1.25"}
    def test_valid(self): self.assertEqual(validate([self.row()]), [])
    def test_reject_unlicensed(self):
        r=self.row(); r["entitlement"]="unknown"; self.assertTrue(validate([r]))
    def test_reject_future_availability(self):
        r=self.row(); r["available_time"]="2026-11-08T11:00:00Z"; self.assertTrue(validate([r]))
    def test_reject_nonfinite_price(self):
        r=self.row(); r["price"]="NaN"; self.assertTrue(validate([r]))
    def test_reject_stale(self):
        r=self.row(); r["received_time"]="2026-11-08T10:10:00Z"; self.assertTrue(validate([r]))
    def test_invalid_freshness_limit_denied(self):
        self.assertTrue(validate([self.row()], -1))
        self.assertTrue(validate([self.row()], True))
    def test_empty_observations_denied(self):
        self.assertTrue(validate([]))
    def test_nonfinite_freshness_limit_denied(self):
        import math
        r=self.row(); r["received_time"]="2026-11-09T10:00:02Z"
        self.assertTrue(validate([r], math.inf))
        self.assertTrue(validate([r], math.nan))

class HugeIntCheckerTests(unittest.TestCase):
    """Next-gaps D: huge-int evidence fails closed, never OverflowError."""
    HUGE = 10 ** 400
    def test_huge_freshness_limit_denied(self):
        self.assertTrue(validate([{}], self.HUGE))
    def test_checker_finite_helpers_reject_huge_int(self):
        import check_deploy_recovery, check_integrated_paper_release
        import check_p2p_capacity_evidence, check_p2p_load_acceptance
        import check_second_host_matrix_evidence
        self.assertFalse(check_p2p_capacity_evidence._finite_nonnegative(self.HUGE))
        self.assertFalse(check_second_host_matrix_evidence._is_num(self.HUGE))
        self.assertFalse(check_deploy_recovery._finite(self.HUGE))
        self.assertFalse(check_integrated_paper_release._finite(self.HUGE))
        with self.assertRaises(ValueError):
            check_p2p_load_acceptance._number(self.HUGE, "x")
if __name__=="__main__": unittest.main()
