#!/usr/bin/env python3
"""Paper demo: signal -> risk -> paper order -> PnL, fail-closed guards."""
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.paper_demo import KillSwitchEngaged, main, run_demo  # noqa: E402


class PaperDemoTests(unittest.TestCase):
    def test_end_to_end_buy_sell_and_pnl(self):
        report = run_demo()
        self.assertTrue(report["passed"])
        self.assertTrue(report["paper_only"])
        self.assertIs(report["live_trading_authorized"], False)
        sides = [o["side"] for o in report["orders"]]
        self.assertEqual(sides, ["buy", "sell"])
        self.assertTrue(all(o["state"] == "filled" for o in report["orders"]))
        self.assertEqual(Decimal(report["final_position"]), Decimal("0"))
        # PnL identity: equity - initial == pnl; flat book => cash == equity.
        self.assertEqual(
            Decimal(report["equity"]) - Decimal(report["initial_cash"]),
            Decimal(report["pnl"]),
        )
        self.assertEqual(Decimal(report["cash"]), Decimal(report["equity"]))
        buy, sell = report["orders"]
        expected = (
            (Decimal(sell["price"]) - Decimal(buy["price"])) * Decimal(buy["quantity"])
            - Decimal(buy["fee"]) - Decimal(sell["fee"])
        )
        self.assertEqual(Decimal(report["pnl"]), expected)

    def test_deterministic(self):
        self.assertEqual(run_demo(), run_demo())

    def test_kill_switch_refuses_before_any_order(self):
        with self.assertRaises(KillSwitchEngaged):
            run_demo(kill_switch=True)
        with mock.patch.dict(os.environ, {"OSIRIS_PAPER_KILL_SWITCH": "1"}):
            with self.assertRaises(KillSwitchEngaged):
                run_demo()
        self.assertEqual(main(["--kill-switch"]), 2)

    def test_live_request_always_refused(self):
        with self.assertRaises(KillSwitchEngaged):
            run_demo(live_requested=True)
        with mock.patch.dict(os.environ, {"OSIRIS_LIVE_TRADING_AUTHORIZED": "true"}):
            with self.assertRaises(KillSwitchEngaged):
                run_demo()
        self.assertEqual(main(["--live"]), 2)

    def test_risk_limit_blocks_order(self):
        # Buy notional (~10 x ~102) exceeds a tiny limit: risk raises first.
        with self.assertRaises(ValueError):
            run_demo(max_order_notional=Decimal("100"))

    def test_cli_happy_path_exit_zero(self):
        self.assertEqual(main([]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
