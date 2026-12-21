"""Shared Python/Rust vectors for check_order.

The CSV expected column is the exact reason string; the Rust kernel
asserts the same file against RejectReason::as_str / APPROVED_REASON.
"""
import csv
from pathlib import Path

from osiris_api.risk import RiskLimits, check_order


def test_shared_python_rust_risk_conformance_vectors():
    fixture = Path(__file__).resolve().parents[3] / "tests" / "risk_conformance.csv"
    cases = 0
    with fixture.open(newline="", encoding="utf-8") as handle:
        for row in csv.reader(line for line in handle if line.strip() and not line.startswith("#")):
            quantity, price, position, daily_pnl, max_order, max_position, max_loss = (
                float(value) for value in row[:7]
            )
            expected = row[7]
            allowed, reason = check_order(
                quantity=quantity,
                price=price,
                current_position_notional=position,
                daily_pnl=daily_pnl,
                limits=RiskLimits(max_order, max_position, max_loss),
            )
            assert reason == expected, f"vector mismatch: {row}"
            assert allowed is (expected == "approved_for_simulation_only")
            cases += 1
    assert cases >= 25


def test_python_risk_engine_rejects_bool_and_non_numeric_inputs():
    assert check_order(
        quantity=True, price=10, current_position_notional=0, daily_pnl=0
    ) == (False, "invalid_numeric_input")
    assert check_order(
        quantity=1, price=10, current_position_notional=0, daily_pnl=False
    ) == (False, "invalid_numeric_input")
    assert check_order(
        quantity="1", price=10, current_position_notional=0, daily_pnl=0
    ) == (False, "invalid_numeric_input")


def test_python_risk_engine_rejects_unrepresentable_integer():
    assert check_order(
        quantity=10**400, price=1, current_position_notional=0, daily_pnl=0
    ) == (False, "invalid_numeric_input")
