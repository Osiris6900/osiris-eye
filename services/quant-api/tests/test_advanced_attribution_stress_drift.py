"""Regression tests: #388 stress, #393 drift, #395 attribution."""
import math

import pytest

from osiris_api.prod_services import attribution_service, drift_service, stress_service
from osiris_api.research_lab import attribution, drift, risk


def test_brinson_benchmark_only_segment_reconciles():
    # Rp=0.10, Rb=0.05 -> active 0.05; old code returned 0.025.
    out = attribution.brinson({"A": 1.0}, {"A": 0.5, "B": 0.5},
                              {"A": 0.10}, {"A": 0.10, "B": 0.0})
    assert out["total_active"] == pytest.approx(0.05)
    assert out["reconciliation_residual"] == pytest.approx(0.0, abs=1e-12)
    assert out["portfolio_return"] == pytest.approx(0.10)
    assert out["benchmark_return"] == pytest.approx(0.05)


def test_brinson_identity_randomish_segments():
    wp = {"A": 0.5, "B": 0.3, "C": 0.2}
    wb = {"A": 0.4, "B": 0.4, "D": 0.2}
    rp = {"A": 0.08, "B": -0.02, "C": 0.05}
    rb = {"A": 0.06, "B": 0.01, "D": 0.03}
    out = attribution.brinson(wp, wb, rp, rb)
    assert out["total_active"] == pytest.approx(
        out["portfolio_return"] - out["benchmark_return"], abs=1e-12)


@pytest.mark.parametrize("wp,wb", [({"A": 0.5}, {"A": 1.0}), ({"A": 1.0}, {"A": 0.5}),
                                   ({}, {"A": 1.0}), ({"A": math.nan}, {"A": 1.0})])
def test_brinson_fails_closed(wp, wb):
    with pytest.raises(ValueError):
        attribution.brinson(wp, wb, {"A": 0.1}, {"A": 0.1})


def test_brinson_multi_period_reconciles_and_labels_linking():
    period = {"wp": {"A": 1.0}, "wb": {"A": 0.5, "B": 0.5},
              "rp": {"A": 0.10}, "rb": {"A": 0.10, "B": 0.0}}
    out = attribution_service.brinson_multi_period([period, period])
    assert out["periods"] == 2 and out["linking"] == "arithmetic"
    assert out["total_active"] == pytest.approx(0.10)
    assert out["reconciliation_residual"] == pytest.approx(0.0, abs=1e-12)
    with pytest.raises(ValueError):
        attribution_service.brinson_multi_period([])
    with pytest.raises(ValueError):
        attribution_service.brinson_multi_period([{"wp": {"A": 1.0}}])


def test_psi_allows_unequal_sample_sizes():
    base = [float(i % 10) for i in range(100)]
    same = [float(i % 10) for i in range(50)]
    shifted = [float(i % 10) + 5 for i in range(37)]
    assert drift.psi(base, same) < 0.01
    assert drift.psi(base, shifted) > drift.psi(base, same)
    assert drift.verdict(drift.psi(base, shifted)) == "significant"


@pytest.mark.parametrize("base,cur", [([], [1.0]), ([1.0], []),
                                      ([math.nan], [1.0]), ([1.0], [math.inf])])
def test_psi_fails_closed(base, cur):
    with pytest.raises(ValueError):
        drift.psi(base, cur)
    with pytest.raises(ValueError):
        drift_service.psi_alert(base, cur)


def test_drift_alert_quarantine_recommendation():
    calm = drift_service.psi_alert([1, 2, 3, 4, 5] * 20, [1, 2, 3, 4, 5] * 13)
    assert calm["alert"] is False and calm["quarantine_recommended"] is False
    hot = drift_service.psi_alert([1, 2, 3, 4, 5] * 20, [8, 9, 10, 11, 12] * 20)
    assert hot["alert"] is True and hot["quarantine_recommended"] is True
    assert hot["live_trading_authorized"] is False
    with pytest.raises(ValueError):
        drift.verdict(-0.1)
    with pytest.raises(ValueError):
        drift.psi([1, 2], [1, 2], bins=1)


def test_stress_breach_report():
    out = stress_service.stress_scenarios(
        {"A": 1000.0, "B": 500.0},
        # Full coverage required (#388): an omitted held symbol is not a
        # 0% move, so "mild" must shock B explicitly too.
        {"crash": {"A": -0.4, "B": -0.2}, "mild": {"A": -0.05, "B": 0.0}},
        loss_limit=300.0)
    assert out["scenarios"]["crash"]["pnl"] == pytest.approx(-500.0)
    assert out["scenarios"]["crash"]["breach"] is True
    assert out["scenarios"]["mild"]["breach"] is False
    assert out["worst_scenario"] == "crash" and out["breach_count"] == 1
    assert out["live_trading_authorized"] is False


@pytest.mark.parametrize("portfolio,scenarios", [
    ({}, {"x": {"A": -0.1}}), ({"A": 100.0}, {}),
    ({"A": math.nan}, {"x": {"A": -0.1}}),
    ({"A": 100.0}, {"x": {"A": -1.5}}),
    ({"A": 100.0}, {"x": {"A": math.inf}}),
])
def test_stress_fails_closed(portfolio, scenarios):
    with pytest.raises(ValueError):
        stress_service.stress_scenarios(portfolio, scenarios)
    with pytest.raises(ValueError):
        risk.stress(portfolio, next(iter(scenarios.values()), {}))


def test_research_stress_breach_and_var_validation():
    out = risk.stress({"A": 100.0}, {"A": -0.5}, loss_limit=10.0)
    assert out["scenario_pnl"] == -50.0 and out["breach"] is True
    with pytest.raises(ValueError):
        risk.historical_es([0.01, -0.02], confidence=1.5)
    with pytest.raises(ValueError):
        risk.historical_var([0.01, math.nan])


def test_psi_strict_numeric_types_fail_closed():
    for base, cur in [(["1", "2"], [1, 2]), ([None], [1]), ([True], [1]),
                      ([10 ** 400], [1])]:
        with pytest.raises(ValueError):
            drift.psi(base, cur)
    with pytest.raises(ValueError):
        drift.verdict("0.5")
    with pytest.raises(ValueError):
        drift_service.psi_alert([1, 2], [1, 2], threshold="0.2")
    with pytest.raises(ValueError):
        drift.psi([1, 2], [1, 2], bins=10 ** 9)


def test_psi_alert_tiny_sample_never_recommends_quarantine():
    hot = drift_service.psi_alert([1], [100])
    assert hot["alert"] is True
    assert hot["sufficient_sample"] is False
    assert hot["quarantine_recommended"] is False
    assert hot["sample_sizes"] == {"base": 1, "cur": 1}
    assert hot["live_trading_authorized"] is False
