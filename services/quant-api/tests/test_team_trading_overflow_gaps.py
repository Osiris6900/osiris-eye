"""Team Trading audit (#370 #388 #389 #395 #396 #377 #386 #382 #383).

Regression: huge ints (JSON numbers parse to Python int) crashed several
paper-trading modules with OverflowError instead of failing closed, TCA
and multi-period attribution could publish inf, capital allocation
crashed on large finite budgets (Decimal context precision), the seeded
calendar raised TypeError on a datetime, and scenario_order_terms
accepted internally inconsistent (tampered) economics. Paper-only;
no vendor/licence/sign-off is claimed by any of these checks.
"""
from datetime import date, datetime, timezone

import pytest

from osiris_api.paper_execution_realism import (
    evaluate_scenario, scenario_order_terms)
from osiris_api.prod_services.attribution_service import brinson_multi_period
from osiris_api.prod_services.calendar_service import (
    next_open_day, next_open_day_seeded)
from osiris_api.prod_services.liquidity_service import amihud_with_cache
from osiris_api.prod_services.stress_service import (
    run_scenario_library, stress_scenarios)
from osiris_api.prod_services.tca_service import tca_estimate
from osiris_api.research_lab.attribution import brinson
from osiris_api.research_lab.capital import (
    aggregate_exposure, drawdown_guard, risk_budget)
from osiris_api.research_lab.compliance import review
from osiris_api.research_lab.quality import score

HUGE = 10 ** 400


# #389 TCA
@pytest.mark.parametrize("args", [(HUGE, 1, 0.1), (1, HUGE, 0.1),
                                  (1, 1, HUGE), (1, 1, 0.1, HUGE)])
def test_tca_huge_int_fails_closed(args):
    with pytest.raises(ValueError):
        tca_estimate(*args)


def test_tca_overflow_result_not_inf():
    with pytest.raises(ValueError):
        tca_estimate(1e308, 1e-308, 1e308)


def test_tca_huge_fitted_k_evidence_not_calibrated():
    out = tca_estimate(10, 1000, 0.02, calibration_evidence={
        "dataset_sha256": "a" * 64, "sample_count": 500,
        "fitted_k": HUGE, "method": "ols", "scope": "paper",
        "calibrated_at": datetime.now(timezone.utc).isoformat()})
    assert out["calibrated"] is False
    assert out["live_trading_authorized"] is False


# #388 stress
def test_stress_huge_int_fails_closed():
    with pytest.raises(ValueError):
        stress_scenarios({"A": HUGE}, {"s": {"A": -0.1}})
    with pytest.raises(ValueError):
        run_scenario_library({"A": HUGE})
    with pytest.raises(ValueError):
        stress_scenarios({"A": 100}, {"s": {"A": -0.1}}, loss_limit=HUGE)


# #382 capital
def test_capital_huge_int_fails_closed():
    with pytest.raises(ValueError):
        risk_budget([{"id": "a", "risk_share": 0.5}], HUGE)
    with pytest.raises(ValueError):
        risk_budget([{"id": "a", "risk_share": HUGE}], 100)
    assert aggregate_exposure({"A": HUGE}, 100)["within_limit"] is False
    assert drawdown_guard(HUGE, HUGE, 0.1)["halt"] is True


def test_capital_large_finite_budget_floors_not_crashes():
    out = risk_budget([{"id": "a", "risk_share": 0.4},
                       {"id": "b", "risk_share": 0.4}], 1e30)
    assert out["allocated"] <= 1e30
    assert out["allocations"]["a"] == pytest.approx(4e29)
    assert out["live_trading_authorized"] is False


# #395 attribution
def test_brinson_huge_and_inf_fail_closed():
    with pytest.raises(ValueError):
        brinson({"A": 1}, {"A": 1}, {"A": HUGE}, {"A": 0})
    with pytest.raises(ValueError):
        brinson({"A": 1}, {"A": 1}, {"A": 1.7e308}, {"A": -1.7e308})
    period = {"wp": {"A": 1}, "wb": {"A": 1},
              "rp": {"A": 1e308}, "rb": {"A": 0}}
    with pytest.raises(ValueError):
        brinson_multi_period([period, period])


# #383 compliance: invalid evidence flags, never crashes, never clear
def test_compliance_huge_int_flags_not_crash():
    out = review([{"type": "order", "ts": HUGE}], jurisdiction="IN")
    assert out["determination"] == "review_required"
    out = review([{"type": "order", "ts": 1}],
                 cancel_ratio_threshold=HUGE, jurisdiction="IN")
    assert "invalid_input" in out["flags"]
    assert out["legal_review_required"] is True


# #396 liquidity ttl
def test_liquidity_huge_ttl_fails_closed():
    with pytest.raises(ValueError):
        amihud_with_cache([0.01], [100], ttl=HUGE)


# #386 calendar
def test_calendar_datetime_and_max_date_fail_closed():
    with pytest.raises(ValueError):
        next_open_day(datetime(2026, 12, 22, 10), set(), "NSE")
    with pytest.raises(ValueError):
        next_open_day_seeded(datetime(2026, 12, 22, 10), "NSE")
    with pytest.raises(ValueError):
        next_open_day(date(9999, 12, 31), set(), "NSE")


# #377 data quality already failed closed; lock it in
def test_quality_huge_value_rejected_not_crash():
    out = score([{"value": HUGE, "source": "s", "symbol": "X",
                  "event_time": "2026-12-22T00:00:00Z"}],
                as_of="2026-12-22T00:01:00Z")
    assert out["pass"] is False


# #370 scenario terms internal consistency
def _scenario():
    return evaluate_scenario(
        asset_class="equity", side="BUY", quantity="1",
        reference_price="100", displayed_depth_quantity="1000",
        available_cash="100000")


def test_scenario_terms_accept_genuine_scenario():
    terms = scenario_order_terms(_scenario())
    assert terms["live_trading_authorized"] is False
    assert terms["broker_order_submitted"] is False


@pytest.mark.parametrize("field,value", [
    ("filled_quantity", "999999"),   # stale notional no longer matches
    ("notional", "1"),
    ("adverse_bps", "9999"),
    ("participation_bps", "9999"),   # above profile cap
])
def test_scenario_terms_reject_inconsistent_tamper(field, value):
    tampered = dict(_scenario())
    tampered[field] = value
    with pytest.raises(ValueError):
        scenario_order_terms(tampered)
