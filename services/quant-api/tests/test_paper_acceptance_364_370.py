"""Team D acceptance suite: #364 account consistency x #370 execution realism.

One end-to-end contract across the pieces that were previously only tested
in isolation: a conservative realism scenario (partial fills, fees,
slippage) is bound to ledger order terms, filled in parts, restarted in a
fresh process, reconciled, and subjected to failure injection (crash
mid-fill, duplicate/conflicting fills, kill switch, tampered cash/fills/
audit). Ledger cash/position must equal the scenario prediction exactly.

PAPER-ONLY: every path asserts live_execution / broker_order_submitted are
False. This suite is internal evidence only; it is not broker calibration,
not an authorized paper-broker reconciliation, and does not close #364 or
#370 (see docs/external-packets/370-paper-broker-reconciliation-worksheet.md).
"""
import json
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from osiris_api.paper_execution import (
    apply_paper_fill,
    cancel_paper_order,
    initialize_paper_account,
    reconcile,
    set_kill_switch,
    snapshot,
    submit_paper_order,
)
from osiris_api.paper_execution_realism import evaluate_scenario, scenario_order_terms

NOW = "2026-11-11T16:00:00+00:00"
SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "acceptance.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    return path


def submit_terms(key, symbol, terms):
    order = submit_paper_order(
        client_order_id=key, symbol=symbol, side=terms["side"],
        quantity=terms["quantity"], price=terms["price"], fee=terms["fee"],
        reference_price=terms["reference_price"], working=terms["working"],
        observed_at=NOW, now=NOW,
    )
    assert order["live_execution"] is False
    assert order["broker_order_submitted"] is False
    return order


def fill(key, fill_key, quantity, **extra):
    return apply_paper_fill(
        client_order_id=key, client_fill_id=fill_key, quantity=quantity,
        observed_at=NOW, now=NOW, **extra,
    )


def position(symbol):
    rows = [p for p in snapshot()["positions"] if p["symbol"] == symbol]
    return Decimal(rows[0]["quantity"]) if rows else Decimal(0)


def partial_buy_scenario(cash="100000"):
    return evaluate_scenario(
        asset_class="crypto", side="BUY", quantity="50", reference_price="100",
        displayed_depth_quantity="100", available_cash=cash, allow_partial=True,
    )


def test_partial_buy_scenario_binds_to_ledger_exactly(db):
    scenario = partial_buy_scenario()
    assert scenario["outcome"] == "partially_filled"
    assert Decimal(scenario["filled_quantity"]) == 10  # 10% participation cap
    assert Decimal(scenario["unfilled_quantity"]) == 40
    terms = scenario_order_terms(scenario)
    # Slippage is adverse and the fee is real; neither may be dropped.
    assert Decimal(terms["price"]) > Decimal(terms["reference_price"])
    assert Decimal(terms["fee"]) > 0

    initialize_paper_account("100000")
    order = submit_terms("d-buy", "BTC", terms)
    assert order["status"] == "accepted"  # working: unfilled 40 never ordered
    assert Decimal(order["leaves_quantity"]) == 10
    assert Decimal(snapshot()["cash"]) == Decimal(100000)

    states = [fill("d-buy", f"d-buy-{i}", q)["status"]
              for i, q in enumerate(["4", "3", "3"])]
    assert states == ["partially_filled", "partially_filled", "filled"]

    snap = snapshot()
    # Ledger equals the scenario prediction to the last digit, fees included.
    assert Decimal(snap["cash"]) == Decimal(scenario["cash_after"])
    assert position("BTC") == Decimal(scenario["position_after"]) == 10
    charged = sum(Decimal(f["fee"]) for f in snap["recent_fills"])
    assert charged == Decimal(terms["fee"])
    assert all(Decimal(f["price"]) == Decimal(terms["price"])
               for f in snap["recent_fills"])
    assert snap["live_execution"] is False and snap["broker_order_submitted"] is False
    assert reconcile() == {"initialized": True, "passed": True, "breaks": [],
                           "live_execution": False, "broker_order_submitted": False,
                           "mode": "paper_only"}


def test_sell_round_trip_partial_fills_realized_pnl_identity(db):
    initialize_paper_account("10000")
    submit_paper_order(client_order_id="d-seed", symbol="BTC", side="BUY",
                       quantity="2", price="100", fee="1",
                       observed_at=NOW, now=NOW)
    scenario = evaluate_scenario(
        asset_class="crypto", side="SELL", quantity="2", reference_price="110",
        displayed_depth_quantity="100", available_cash=snapshot()["cash"],
        held_quantity="2",
    )
    terms = scenario_order_terms(scenario)
    assert Decimal(terms["price"]) < Decimal(110)  # adverse sell slippage
    submit_terms("d-sell", "BTC", terms)
    assert fill("d-sell", "d-sell-1", "1")["status"] == "partially_filled"
    assert position("BTC") == 1
    assert reconcile()["passed"] is True
    assert fill("d-sell", "d-sell-2", "1")["status"] == "filled"

    snap = snapshot()
    assert Decimal(snap["cash"]) == Decimal(scenario["cash_after"])
    assert position("BTC") == 0
    # Flat book: every cent of cash change is realized P&L, fees included.
    assert Decimal(snap["cash"]) - Decimal(10000) == Decimal(snap["realized_pnl"])
    assert reconcile()["passed"] is True


def test_restart_fresh_process_preserves_partial_order_then_completes(db):
    scenario = partial_buy_scenario()
    terms = scenario_order_terms(scenario)
    initialize_paper_account("100000")
    submit_terms("d-restart", "BTC", terms)
    fill("d-restart", "d-restart-1", "4")
    before = snapshot()

    child = subprocess.run(
        [sys.executable, "-c", (
            "import json;"
            "from osiris_api.paper_execution import snapshot, reconcile, recover;"
            "print(json.dumps({'cash': snapshot()['cash'],"
            " 'open': snapshot()['open_orders'],"
            " 'recon': reconcile(), 'recover_passed': recover()['passed']}))"
        )],
        env={**os.environ, "PYTHONPATH": str(SRC)},
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert child.returncode == 0, child.stderr
    restarted = json.loads(child.stdout)
    assert restarted["cash"] == before["cash"]
    assert restarted["recon"]["passed"] is True
    assert restarted["recover_passed"] is True
    assert restarted["open"][0]["client_order_id"] == "d-restart"
    assert Decimal(restarted["open"][0]["leaves_quantity"]) == 6

    # The restarted account is still actionable and lands on the prediction.
    fill("d-restart", "d-restart-2", "6")
    assert Decimal(snapshot()["cash"]) == Decimal(scenario["cash_after"])
    assert reconcile()["passed"] is True


def test_failure_injection_crash_duplicate_and_conflicting_fill(db):
    terms = scenario_order_terms(partial_buy_scenario())
    initialize_paper_account("100000")
    submit_terms("d-crash", "BTC", terms)

    with pytest.raises(RuntimeError, match="simulated_crash_before_commit"):
        fill("d-crash", "d-crash-1", "4", simulate_crash=True)
    snap = snapshot()
    assert Decimal(snap["cash"]) == Decimal(100000)  # rolled back whole
    assert snap["fill_count"] == 0 and position("BTC") == 0
    assert reconcile()["passed"] is True

    assert fill("d-crash", "d-crash-1", "4")["status"] == "partially_filled"
    cash_after_fill = snapshot()["cash"]
    replay = fill("d-crash", "d-crash-1", "4")  # duplicate: no double charge
    assert replay["status"] == "idempotent_replay"
    assert replay["original_status"] == "partially_filled"
    assert snapshot()["cash"] == cash_after_fill
    assert snapshot()["fill_count"] == 1
    with pytest.raises(ValueError, match="idempotency_key_conflict"):
        fill("d-crash", "d-crash-1", "5")
    assert snapshot()["cash"] == cash_after_fill
    assert reconcile()["passed"] is True


def test_failure_injection_overfill_worse_price_and_kill_switch(db):
    terms = scenario_order_terms(partial_buy_scenario())
    initialize_paper_account("100000")
    submit_terms("d-guard", "BTC", terms)
    fill("d-guard", "d-guard-1", "4")
    cash = snapshot()["cash"]

    with pytest.raises(ValueError, match="invalid_fill_quantity"):
        fill("d-guard", "d-guard-over", "7")  # leaves is 6
    worse = str(Decimal(terms["price"]) + 1)
    with pytest.raises(ValueError, match="fill_price_exceeds_limit"):
        fill("d-guard", "d-guard-worse", "1", price=worse)
    assert snapshot()["cash"] == cash and snapshot()["fill_count"] == 1

    set_kill_switch(True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        fill("d-guard", "d-guard-killed", "1")
    assert snapshot()["cash"] == cash
    cancelled = cancel_paper_order(client_order_id="d-guard", now=NOW)
    assert cancelled["status"] == "cancelled"  # cancel still releases risk
    assert reconcile()["passed"] is True


def test_cancel_after_partial_charges_only_allocated_fee(db):
    scenario = partial_buy_scenario()
    terms = scenario_order_terms(scenario)
    initialize_paper_account("100000")
    submit_terms("d-cancel", "BTC", terms)
    fill("d-cancel", "d-cancel-1", "4")
    assert cancel_paper_order(client_order_id="d-cancel", now=NOW)["status"] == "cancelled"
    replay = cancel_paper_order(client_order_id="d-cancel", now=NOW)
    assert replay["status"] == "idempotent_replay"
    assert replay["original_status"] == "cancelled"

    snap = snapshot()
    charged = sum(Decimal(f["fee"]) for f in snap["recent_fills"])
    assert Decimal(0) < charged < Decimal(terms["fee"])  # remainder uncharged
    expected_cash = (Decimal(100000) - Decimal(4) * Decimal(terms["price"])
                     - charged)
    assert Decimal(snap["cash"]) == expected_cash
    assert position("BTC") == 4
    assert reconcile()["passed"] is True


@pytest.mark.parametrize("tamper", ["cash", "fill_fee", "audit_payload"])
def test_failure_injection_tamper_breaks_reconciliation(db, tamper):
    terms = scenario_order_terms(partial_buy_scenario())
    initialize_paper_account("100000")
    submit_terms("d-tamper", "BTC", terms)
    fill("d-tamper", "d-tamper-1", "4")
    assert reconcile()["passed"] is True

    with sqlite3.connect(db) as conn:
        if tamper == "cash":
            conn.execute("UPDATE paper_exec_meta SET cash='99999'")
        elif tamper == "fill_fee":
            conn.execute("UPDATE paper_exec_fills SET fee='0'")
        else:
            conn.execute("UPDATE paper_exec_audit SET payload='{}' WHERE seq=2")
    report = reconcile()
    assert report["passed"] is False
    assert report["breaks"], tamper
    if tamper == "audit_payload":
        assert report["breaks"] == ["audit_chain_corrupt"]


def test_rejected_or_tampered_scenario_never_produces_order_terms(db):
    rejected = evaluate_scenario(
        asset_class="crypto", side="BUY", quantity="1", reference_price="100",
        displayed_depth_quantity=None, available_cash="1000",
    )
    assert rejected["outcome"] == "rejected"
    with pytest.raises(ValueError, match="scenario_not_executable"):
        scenario_order_terms(rejected)

    scenario = partial_buy_scenario()
    for tampered in (
        {**scenario, "fee": "0"},  # fee quietly dropped
        {**scenario, "execution_price": "100"},  # slippage quietly dropped
        {**scenario, "execution_price": "99"},  # favourable, not adverse
        {**scenario, "live_trading_authorized": True},
        {**scenario, "margin_loan": "500"},
        {**scenario, "calibration_status": "venue_calibrated"},
    ):
        with pytest.raises(ValueError):
            scenario_order_terms(tampered)

    # Insufficient cash including fees rejects before any order exists.
    broke = evaluate_scenario(
        asset_class="crypto", side="BUY", quantity="1", reference_price="100",
        displayed_depth_quantity="100", available_cash="100.50",
    )
    assert broke["reason"] == "insufficient_cash_including_fees_no_margin"
    initialize_paper_account("100.50")
    assert snapshot()["order_count"] == 0
    assert Decimal(snapshot()["cash"]) == Decimal("100.50")
    assert reconcile()["passed"] is True
