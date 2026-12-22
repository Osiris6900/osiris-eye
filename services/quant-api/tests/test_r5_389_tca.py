"""#389 TCA regressions: sign, weighting, decomposition, unknown-not-zero."""
import math
from datetime import datetime

import pytest

from osiris_api.advanced_systems import execution_sim
from osiris_api.phase10_systems import analyze_execution_quality
from osiris_api.prod_services import tca_service
from osiris_api.research_lab import tca


def test_sell_filled_above_arrival_is_improvement_not_cost():
    out = execution_sim(10, 100, [{"quantity": 10, "price": 101}],
                        fee_bps=10, side="sell")
    assert out["implementation_shortfall_bps"] == pytest.approx(-100)
    assert out["total_executed_shortfall_bps"] == pytest.approx(-89.9)  # 10bps fee on fill notional = 10.1bps vs arrival
    assert out["live_trading_authorized"] is False


def test_execution_sim_rejects_bool_str_zero_and_excess_fills():
    for args in [(True, 100, []), ("10", 100, []),
                 (10, 100, [{"quantity": 0, "price": 100}]),
                 (10, 100, [{"quantity": 11, "price": 100}]),
                 (10, 100, [{"quantity": 1, "price": "100"}]),
                 (10, 100, "fills"), (10, 100, [], 0, "hold")]:
        with pytest.raises(ValueError):
            execution_sim(*args)
    empty = execution_sim(10, 100, [])
    assert empty["implementation_shortfall_bps"] is None
    assert empty["unfilled_opportunity_cost"] is None


def _trade(**kw):
    base = {"trade_id": "t1", "instrument": "TEST", "filled_quantity": 10,
            "arrival_price": 100, "average_fill_price": 101, "side": "buy",
            "arrival_bid": 99, "arrival_ask": 101, "fees": 1}
    return {**base, **kw}


def test_execution_quality_decomposition_reconciles():
    out = analyze_execution_quality([_trade()])
    row = out["trades"][0]
    assert row["implementation_shortfall_bps"] == pytest.approx(100)
    assert row["spread_bps"] == pytest.approx(100)  # half of 200bps spread
    assert row["impact_bps"] == pytest.approx(0)
    assert row["spread_amount"] + row["impact_amount"] == \
        pytest.approx(row["slippage_amount"])
    assert row["total_cost_bps"] == pytest.approx(110)  # +10bps fees
    assert out["instruments"]["TEST"]["weighted_total_cost_bps"] == \
        pytest.approx(110)
    assert out["fee_coverage_complete"] is True
    assert out["live_trading_authorized"] is False


def test_execution_quality_weighted_not_unweighted_and_unknown_fees():
    big = _trade(trade_id="big", filled_quantity=1000,
                 average_fill_price=100.1, arrival_bid=None,
                 arrival_ask=None, fees=None)
    small = _trade(trade_id="small", filled_quantity=1,
                   average_fill_price=110, arrival_bid=None,
                   arrival_ask=None, fees=None, instrument="OTHER")
    out = analyze_execution_quality([big, small])
    assert out["mean_implementation_shortfall_bps"] == pytest.approx(505)
    assert out["weighted_implementation_shortfall_bps"] < 20
    # Missing fees/quotes are unknown, never zero-filled.
    assert out["weighted_total_cost_bps"] is None
    assert out["weighted_spread_bps"] is None
    assert out["missing_fee_trade_count"] == 2
    assert out["missing_arrival_quote_trade_count"] == 2
    assert set(out["instruments"]) == {"TEST", "OTHER"}


def test_execution_quality_fail_closed():
    assert analyze_execution_quality([])["status"] == "unknown_no_trades"
    for trades in [[_trade(), _trade()], [_trade(trade_id="")],
                   [_trade(arrival_ask=None)],
                   [_trade(arrival_bid=98, arrival_ask=101)],  # midpoint != 100
                   [_trade(fees=5, fee_bps=1)],  # do not reconcile
                   [_trade(side="hold")], "trades"]:
        with pytest.raises(ValueError):
            analyze_execution_quality(trades)


def test_research_tca_strict_types_and_decomposition():
    out = tca.estimate(1000, 100000, 0.02, 100)
    assert out["total_cost_bps"] == pytest.approx(
        out["impact_bps"] + out["half_spread_bps"] + out["commission_bps"])
    assert out["estimated_cost"] == pytest.approx(
        out["estimated_impact_cost"] + out["estimated_spread_cost"]
        + out["estimated_commission_cost"])
    assert out["calibrated"] is False
    assert tca.estimate(200000, 100000, 0.02, 100)[
        "participation_exceeds_adv"] is True
    for args in [("1000", 100000, 0.02, 100), (True, 100000, 0.02, 100),
                 (1000, 100000, math.nan, 100)]:
        with pytest.raises(ValueError):
            tca.estimate(*args)


def test_prod_tca_naive_now_and_zero_k_evidence_fail_closed():
    with pytest.raises(ValueError):
        tca_service.tca_estimate(1000, 100000, 0.02, now=datetime(2026, 1, 1))
    evidence = {"dataset_sha256": "a" * 64, "sample_count": 500,
                "fitted_k": 0, "method": "ols", "scope": "paper",
                "calibrated_at": "2026-12-01T00:00:00+00:00"}
    out = tca_service.tca_estimate(
        1000, 100000, 0.02, k=0, calibration_evidence=evidence,
        now=datetime(2026, 12, 22, tzinfo=__import__("datetime").timezone.utc))
    assert out["calibrated"] is False
    assert "fitted_k_invalid" in out["calibration_reasons"]
    assert tca_service.tca_estimate(200000, 100000, 0.02)[
        "participation_exceeds_adv"] is True


def test_canonical_tca_totals_by_side_and_coverage_flags(tmp_path, monkeypatch):
    from decimal import Decimal

    from osiris_api import paper_execution
    from osiris_api.control_plane.accounting import AttributionService
    from osiris_api.control_plane.database import Database

    ledger = tmp_path / "paper.db"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(ledger))
    paper_execution.initialize_paper_account("10000")
    observed, now = "2026-11-11T00:00:00+00:00", "2026-11-11T00:00:01+00:00"
    paper_execution.submit_paper_order(
        client_order_id="b1", symbol="TEST", side="BUY", quantity="2",
        price="103", fee="0.5", observed_at=observed, now=now, working=True)
    paper_execution.apply_paper_fill(
        client_order_id="b1", client_fill_id="f1", quantity="2", price="101",
        fee="0.5", observed_at=observed, now=now)
    # Untagged fill: excluded from TCA, counted, slippage unknown in report.
    paper_execution.submit_paper_order(
        client_order_id="b2", symbol="TEST", side="BUY", quantity="1",
        price="100", fee="0", observed_at=observed, now=now, working=False)

    service = AttributionService(Database(str(tmp_path / "control.db")))
    # Legacy tag without arrival quote: decomposition incomplete, not zero.
    service.tag_order("b1", "strategy-a", "100")
    report = service.transaction_costs(str(ledger))
    assert report["totals"]["fill_count"] == 1
    assert Decimal(report["totals"]["executed_shortfall"]) == Decimal("2.5")
    assert report["spread_impact_coverage_complete"] is False
    assert report["totals"]["spread_cost"] is None
    assert report["totals"]["missing_arrival_quote_fill_count"] == 1
    assert set(report["instruments_by_side"]) == {"TEST:BUY"}
    assert report["missing_reference_fill_count"] == 1

    attribution = service.report(str(ledger))
    assert attribution["slippage_coverage_complete"] is False
    assert attribution["strategies"]["unattributed"][
        "missing_reference_fill_count"] == 1
