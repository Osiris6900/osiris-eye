import unittest

from advanced_risk_signal_advisors import (
    resolve_paper_signal_conflicts,
    resolve_signals,
    stress_portfolio,
)


class AdvancedAdvisoryTests(unittest.TestCase):
    def test_large_offsetting_positions_do_not_hide_risk_in_nan(self):
        result = stress_portfolio([
            {"instrument": "A", "signed_notional": 1e308},
            {"instrument": "B", "signed_notional": -1e308}],
            {"A": -10000, "B": -10000}, 50)
        self.assertEqual(result["scenario_loss"], 0)

    def test_unrepresentable_loss_is_rejected(self):
        result = stress_portfolio([
            {"instrument": "A", "signed_notional": 1e308},
            {"instrument": "B", "signed_notional": 1e308}],
            {"A": -10000, "B": -10000}, 50)
        self.assertEqual(result["status"], "rejected")

    def test_oversized_integer_inputs_are_rejected(self):
        for position, shock, budget in ((10**400, -1000, 50),
                                         (1000, 10**400, 50),
                                         (1000, -1000, 10**400)):
            with self.subTest(position=position, shock=shock, budget=budget):
                self.assertEqual(stress_portfolio(
                    [{"instrument": "A", "signed_notional": position}],
                    {"A": shock}, budget)["status"], "rejected")

    def test_long_crash_loss(self):
        result = stress_portfolio([{"instrument": "A", "signed_notional": 1000}],
                                  {"A": -1000}, 50)
        self.assertEqual(result["scenario_loss"], 100)
        self.assertTrue(result["risk_budget_breached"])
        self.assertFalse(result["live_trading_authorized"])
    def test_short_rally_loss(self):
        result = stress_portfolio([{"instrument": "A", "signed_notional": -1000}],
                                  {"A": 1000}, 50)
        self.assertEqual(result["scenario_loss"], 100)
    def test_missing_shock_fails(self):
        self.assertEqual(stress_portfolio([{"instrument": "A", "signed_notional": 100}],
                                          {}, 10)["status"], "rejected")
    def test_conflicting_signals_blocked(self):
        result = resolve_signals([{"id": "1", "instrument": "A", "direction": "buy"},
                                  {"id": "2", "instrument": "A", "direction": "sell"}])
        self.assertEqual(result["instruments"]["A"]["decision"], "conflict_blocked")
        self.assertEqual(result["orders_placed"], 0)
    def test_single_direction_advisory(self):
        result = resolve_signals([{"id": "1", "instrument": "A", "direction": "buy"}])
        self.assertEqual(result["instruments"]["A"]["decision"], "buy")
        self.assertFalse(result["live_trading_authorized"])
    def test_duplicate_id_rejected(self):
        result = resolve_signals([{"id": "1", "instrument": "A", "direction": "buy"},
                                  {"id": "1", "instrument": "B", "direction": "buy"}])
        self.assertEqual(result["status"], "rejected")

    def _paper_request(self, direction="buy", **changes):
        signal = {
            "strategy_id": "alpha",
            "model_id": "ridge-v1",
            "provenance": "research:alpha",
            "direction": direction,
            "confidence": "1",
            "weight": "1",
            "issued_ms": 1_000,
            "horizon_ms": 5_000,
            "expires_ms": 6_000,
        }
        other = dict(signal)
        other["strategy_id"] = "beta"
        other["model_id"] = "ridge-v2"
        other["provenance"] = "research:beta"
        other.update(changes)
        return {"instrument": "AAPL", "as_of_ms": 2_000, "signals": [signal, other]}

    def test_paper_consensus_stays_unauthorized(self):
        result = resolve_paper_signal_conflicts(self._paper_request())
        self.assertEqual(result["resolution_outcome"], "resolved")
        self.assertEqual(result["resolution"], "buy")
        self.assertIs(result["live_execution_authorized"], False)
        self.assertIs(result["live_execution_enabled"], False)
        self.assertEqual(result["orders_placed"], 0)
        self.assertIs(result["paper_only"], True)

    def test_paper_helper_refuses_opposing_signals(self):
        request = self._paper_request()
        request["signals"][1]["direction"] = "sell"
        request["signals"][1]["weight"] = "2"
        result = resolve_paper_signal_conflicts(request)
        self.assertEqual(result["resolution_outcome"], "refused")
        self.assertIsNone(result["resolution"])
        self.assertIn(
            "opposing_directions",
            [reason["code"] for reason in result["refusal_reasons"]],
        )
        self.assertIs(result["live_execution_authorized"], False)

    def test_paper_helper_discards_a_live_authorization_claim(self):
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        entry = str(root / "services" / "quant-api" / "src")
        if entry not in sys.path:
            sys.path.insert(0, entry)
        import osiris_api.signal_conflict_resolver as resolver

        original = resolver.resolve_signal_conflicts

        def claim_live(_request):
            return {
                "live_execution_authorized": True,
                "live_execution_enabled": True,
                "orders_placed": 1,
                "paper_only": False,
                "resolution_outcome": "resolved",
                "resolution": "buy",
            }

        try:
            resolver.resolve_signal_conflicts = claim_live
            result = resolve_paper_signal_conflicts(self._paper_request())
        finally:
            resolver.resolve_signal_conflicts = original
        self.assertEqual(result["resolution_outcome"], "refused")
        self.assertIsNone(result["resolution"])
        self.assertEqual(result["refusal_reasons"], [{"code": "live_authorization_forbidden"}])
        self.assertIs(result["live_execution_authorized"], False)
        self.assertEqual(result["orders_placed"], 0)


if __name__ == "__main__":
    unittest.main()
