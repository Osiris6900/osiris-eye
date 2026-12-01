# services/quant-api/tests/test_risk_validation_gate.py
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from osiris_api.risk_validation.input_validator import OrderInputValidator
from osiris_api.risk_validation.engine import RiskEngine, RiskResult

GOOD = {"order_id": "order-1", "symbol": "BTCUSD", "side": "buy",
        "quantity": 1.0, "price": 100.0}

class MockPortfolioRiskChecker:
    def check_order(self, order_dict, market_data_age):
        return {"new_risk_allowed": True, "reason": "Order is allowed"}

class MockRejectedPortfolioRiskChecker:
    def check_order(self, order_dict, market_data_age):
        return {"new_risk_allowed": False, "reason": "Order exceeds portfolio risk limit"}

class MockMalformedPortfolioRiskChecker:
    def check_order(self, order_dict, market_data_age):
        return {"new_risk_allowed": None, "reason": "Malformed response"}

class MockExceptionalPortfolioRiskChecker:
    def check_order(self, order_dict, market_data_age):
        raise ValueError("Checker exception")

class RiskValidationTests(unittest.TestCase):
    def test_valid_input(self):
        self.assertEqual(OrderInputValidator.validate(GOOD, 0), [])

    def test_bad_market_ages(self):
        for age in (None, -1, math.nan, math.inf, -math.inf, "0", True):
            with self.subTest(age=age):
                self.assertFalse(OrderInputValidator.is_valid(
                    OrderInputValidator.validate(GOOD, age)))

    def test_bad_quantity_and_price(self):
        for field in ("quantity", "price"):
            for value in (None, 0, -1, math.nan, math.inf, "10", True):
                with self.subTest(field=field, value=value):
                    self.assertTrue(OrderInputValidator.validate({**GOOD, field: value}, 0))

    def test_missing_identity(self):
        for field in ("order_id", "symbol", "side"):
            order = {**GOOD}
            del order[field]
            self.assertTrue(OrderInputValidator.validate(order, 0))

    def test_fail_closed(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30})
        self.assertFalse(engine.check_order(GOOD, 0).allowed)
        engine.kill_switch_active = False
        self.assertFalse(engine.check_order(GOOD, 31).allowed)
        self.assertFalse(engine.check_order(GOOD, 0).allowed)

    def test_invalid_config(self):
        for value in (0, -1, math.nan, math.inf, "30"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RiskEngine({"stale_data_threshold_seconds": value})

    def test_portfolio_risk_gate_missing(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30})
        engine.kill_switch_active = False
        self.assertFalse(engine.check_order(GOOD, 0).allowed)

    def test_portfolio_risk_gate_failure(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30}, MockRejectedPortfolioRiskChecker())
        engine.kill_switch_active = False
        self.assertFalse(engine.check_order(GOOD, 0).allowed)

    def test_portfolio_risk_gate_rejection(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30}, MockRejectedPortfolioRiskChecker())
        engine.kill_switch_active = False
        self.assertFalse(engine.check_order(GOOD, 0).allowed)

    def test_portfolio_risk_gate_valid_approval(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30}, MockPortfolioRiskChecker())
        engine.kill_switch_active = False
        result = engine.check_order(GOOD, 0)
        self.assertTrue(result.allowed)
        self.assertEqual(result.reason, "Order is allowed")
        self.assertIn("portfolio_gate", result.checks)

    def test_portfolio_risk_gate_malformed_response(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30}, MockMalformedPortfolioRiskChecker())
        engine.kill_switch_active = False
        result = engine.check_order(GOOD, 0)
        self.assertFalse(result.allowed)
        self.assertIn("portfolio_gate", result.checks)

    def test_portfolio_risk_gate_checker_exception(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30}, MockExceptionalPortfolioRiskChecker())
        engine.kill_switch_active = False
        result = engine.check_order(GOOD, 0)
        self.assertFalse(result.allowed)
        self.assertIn("portfolio_gate", result.checks)


    def test_portfolio_gate_strict_boolean(self):
        for value in [True, False, None, 1, 0, "true", "false", [], {}]:
            with self.subTest(value=value):
                class Gate:
                    def check_order(self, *args):
                        return {"new_risk_allowed": value}
                engine = RiskEngine({"stale_data_threshold_seconds": 30}, Gate())
                engine.kill_switch_active = False
                result = engine.check_order(GOOD, 0)
                self.assertEqual(result.allowed, value is True)
                self.assertIn("portfolio_gate", result.checks)

if __name__ == "__main__":
    unittest.main()
