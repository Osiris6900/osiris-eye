"""#370 paper execution realism: conservative profiles + scenario tests."""
from decimal import Decimal

import pytest

from osiris_api.paper_depth_execution import execute_depth_fill
from osiris_api.paper_execution_realism import (
    assumption_floor_check,
    evaluate_scenario,
    profile_for,
)


def buy(**kw):
    base = dict(asset_class="crypto", side="BUY", quantity="1",
                reference_price="100", displayed_depth_quantity="100",
                available_cash="1000")
    return evaluate_scenario(**{**base, **kw})


def test_buy_pays_spread_impact_and_fee_above_reference():
    r = buy()
    assert r["outcome"] == "filled"
    assert Decimal(r["execution_price"]) > Decimal("100")
    assert Decimal(r["adverse_bps"]) > Decimal("15")  # half-spread floor + impact
    assert Decimal(r["fee"]) > 0
    assert Decimal(r["cash_after"]) == (
        Decimal("1000") - Decimal(r["notional"]) - Decimal(r["fee"]))
    assert Decimal(r["cash_after"]) >= 0
    assert r["margin_loan"] == "0" and r["borrow_available"] is False
    assert r["live_trading_authorized"] is False
    assert r["calibration_status"] == "uncalibrated_conservative_default"


def test_sell_receives_below_reference_and_never_negative():
    r = evaluate_scenario(asset_class="equity", side="SELL", quantity="2",
                          reference_price="50", displayed_depth_quantity="1000",
                          available_cash="10", held_quantity="2")
    assert r["outcome"] == "filled"
    assert Decimal(r["execution_price"]) < Decimal("50")
    assert Decimal(r["fee"]) >= Decimal("1")  # equity minimum fee
    assert Decimal(r["position_after"]) == 0
    assert Decimal(r["cash_after"]) > Decimal("10")


def test_larger_participation_is_never_cheaper():
    small = buy(quantity="0.1")
    large = buy(quantity="10", available_cash="100000")  # at 10% participation cap
    assert Decimal(large["adverse_bps"]) > Decimal(small["adverse_bps"])
    assert Decimal(large["execution_price"]) > Decimal(small["execution_price"])


def test_participation_cap_partial_and_rejection_paths():
    capped = buy(quantity="50")
    assert capped["outcome"] == "rejected"
    assert capped["reason"] == "participation_cap_exceeded_partial_not_allowed"
    partial = buy(quantity="50", allow_partial=True, available_cash="100000")
    assert partial["outcome"] == "partially_filled"
    assert Decimal(partial["filled_quantity"]) == Decimal("10")
    assert Decimal(partial["unfilled_quantity"]) == Decimal("40")


def test_unknown_depth_fails_closed():
    r = buy(displayed_depth_quantity=None)
    assert r["outcome"] == "rejected"
    assert r["reason"] == "displayed_depth_unknown_fail_closed"
    assert Decimal(r["cash_after"]) == Decimal("1000")


def test_insufficient_cash_including_fees_rejected_no_margin():
    # Notional alone fits; notional + adverse price + fee does not.
    r = buy(available_cash="100.50")
    assert r["outcome"] == "rejected"
    assert r["reason"] == "insufficient_cash_including_fees_no_margin"
    assert Decimal(r["cash_after"]) == Decimal("100.50")


def test_sell_beyond_holdings_rejected_borrow_unavailable():
    r = evaluate_scenario(asset_class="crypto", side="SELL", quantity="5",
                          reference_price="100", displayed_depth_quantity="1000",
                          held_quantity="1")
    assert r["outcome"] == "rejected"
    assert r["reason"] == "insufficient_position_borrow_unavailable"
    assert Decimal(r["position_after"]) == Decimal("1")


def test_fee_exceeding_sell_proceeds_rejected():
    r = evaluate_scenario(asset_class="equity", side="SELL", quantity="1",
                          reference_price="0.50", displayed_depth_quantity="1000",
                          held_quantity="1")
    assert r["outcome"] == "rejected"
    assert r["reason"] == "fee_exceeds_sell_proceeds"


@pytest.mark.parametrize("kw", [
    {"asset_class": "future"}, {"asset_class": None}, {"side": "SHORT"},
    {"quantity": "0"}, {"quantity": "-1"}, {"quantity": 1.5},
    {"reference_price": "NaN"}, {"reference_price": "0"},
    {"displayed_depth_quantity": "0"}, {"available_cash": "-5"},
    {"held_quantity": True}, {"allow_partial": "yes"},
])
def test_invalid_inputs_raise(kw):
    with pytest.raises(ValueError):
        buy(**kw)


def test_unknown_asset_class_has_no_optimistic_default():
    with pytest.raises(ValueError, match="unknown_asset_class"):
        profile_for("option")


def test_floor_check_flags_zero_fee_and_zero_slippage():
    r = assumption_floor_check(asset_class="crypto", fee="0",
                               notional="1000", slippage_bps="0")
    assert r["assumptions_below_conservative_floor"] is True
    assert set(r["below_floor"]) == {
        "fee_below_conservative_floor", "slippage_below_half_spread_floor"}
    ok = assumption_floor_check(asset_class="crypto", fee="10",
                                notional="1000", slippage_bps="25")
    assert ok["assumptions_below_conservative_floor"] is False


def test_depth_entry_caps_fail_closed():
    with pytest.raises(ValueError, match="participation_above_conservative_cap"):
        execute_depth_fill(object(), client_order_id="o", client_plan_id="p",
                           participation_bps=10000)
    with pytest.raises(ValueError, match="latency_below_conservative_floor"):
        execute_depth_fill(object(), client_order_id="o", client_plan_id="p",
                           min_latency_ms=0)
