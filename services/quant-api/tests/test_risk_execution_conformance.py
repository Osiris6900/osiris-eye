"""Shared Python/Rust vectors for the paper execution gate.

The CSV expected column is the exact reason string; the Rust kernel
asserts the same file against RejectReason::as_str / APPROVED_REASON.
Clock/timestamp gate inputs are bound through the same context vars the
paper submission path uses.
"""
import csv
from pathlib import Path

from osiris_api.risk import (
    RiskLimits,
    bind_paper_clock_gate,
    check_execution,
    pretrade_gate,
    reset_paper_clock_gate,
)


PRETRADE = {
    "clock_degraded",
    "timestamp_untrusted",
    "risk_service_unavailable",
    "kill_switch_active",
    "stale_market_data",
}

FAVORABLE = {
    "side": "BUY",
    "quantity": 1,
    "price": 100,
    "current_position_notional": 0,
    "current_gross_exposure": 0,
    "daily_pnl": 0,
    "kill_switch_active": False,
    "market_data_fresh": True,
    "risk_service_available": True,
}


def test_shared_python_rust_execution_conformance_vectors():
    fixture = Path(__file__).resolve().parents[3] / "tests" / "risk_execution_conformance.csv"
    cases = 0
    with fixture.open(newline="", encoding="utf-8") as handle:
        rows = csv.reader(line for line in handle if line.strip() and not line.startswith("#"))
        for row in rows:
            (
                side, quantity, price, position, gross, daily_pnl, max_order, max_position,
                max_loss, max_gross, kill, fresh, risk_up, clock, ts_untrusted, expected,
            ) = row
            tokens = bind_paper_clock_gate(
                clock_healthy=clock == "1",
                timestamp_verdict="timestamp_untrusted" if ts_untrusted == "1" else None,
            )
            try:
                approved, reason, limits_evaluated = check_execution(
                    side=side,
                    quantity=float(quantity),
                    price=float(price),
                    current_position_notional=float(position),
                    current_gross_exposure=float(gross),
                    daily_pnl=float(daily_pnl),
                    limits=RiskLimits(
                        max_order_notional=float(max_order),
                        max_position_notional=float(max_position),
                        max_daily_loss=float(max_loss),
                        max_gross_exposure=float(max_gross),
                    ),
                    kill_switch_active=kill == "1",
                    market_data_fresh=fresh == "1",
                    risk_service_available=risk_up == "1",
                )
            finally:
                reset_paper_clock_gate(tokens)
            assert reason == expected, row
            assert approved is (expected == "approved_for_simulation_only")
            assert limits_evaluated is (expected not in PRETRADE)
            cases += 1
    assert cases >= 40


def test_pretrade_gate_defaults_are_closed():
    assert pretrade_gate() == (False, "risk_service_unavailable")
    assert check_execution(**{**FAVORABLE, "kill_switch_active": True})[1] == "kill_switch_active"


def test_python_gate_rejects_non_bool_gate_inputs():
    # Truthy/falsy non-bools must not open the gate (identity checks).
    assert check_execution(**{**FAVORABLE, "kill_switch_active": 0})[1] == "kill_switch_active"
    assert check_execution(**{**FAVORABLE, "market_data_fresh": 1})[1] == "stale_market_data"
    assert check_execution(**{**FAVORABLE, "risk_service_available": 1})[1] == (
        "risk_service_unavailable"
    )


def test_python_execution_rejects_invalid_side_and_bool_numerics():
    for side in ("HOLD", "", None, 1, b"BUY"):
        assert check_execution(**{**FAVORABLE, "side": side}) == (
            False, "invalid_order_or_position", True,
        )
    assert check_execution(**{**FAVORABLE, "quantity": True}) == (
        False, "invalid_numeric_input", True,
    )
    # Case-insensitive sides stay approved, matching side.upper() semantics.
    assert check_execution(**{**FAVORABLE, "side": "buy"})[0] is True
