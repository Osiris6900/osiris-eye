"""System 15: calibrated joint scenarios + portfolio stress engine."""
import pytest

from osiris_api.stress_testing import calibrate_joint_scenarios, stress_portfolio

HISTORY = {"A": [0.02, -0.05, 0.01, -0.08, 0.03, 0.0, -0.02, 0.04, -0.01, 0.02],
           "B": [0.01, -0.03, 0.005, -0.06, 0.02, 0.001, -0.01, 0.03, -0.005, 0.01]}


def test_joint_scenarios_preserve_dependence_and_label_honestly():
    out = calibrate_joint_scenarios(HISTORY, tail_count=2)
    assert out["calibrated_to_supplied_history"] is True
    assert out["validated_forecast"] is False
    worst = out["scenarios"][0]
    assert worst["shocks"] == {"A": -0.08, "B": -0.06}  # same historical date
    assert out["pairwise_correlations"]["A|B"] > 0.9


def test_stress_engine_worst_expected_and_limit():
    out = stress_portfolio({
        "positions": {"A": 1000.0, "B": -500.0},
        "scenarios": [
            {"name": "crash", "shocks": {"A": -0.2, "B": -0.1}, "probability": 0.25},
            {"name": "rally", "shocks": {"A": 0.1, "B": 0.05}, "probability": 0.75}],
        "loss_limit": 100.0})
    assert out["worst_scenario"] == "crash"
    assert out["worst_pnl"] == pytest.approx(-150.0)
    assert out["loss_limit_breached"] is True
    assert out["scenarios_calibrated"] is False  # caller-invented shocks
    assert out["live_trading_authorized"] is False
    calibrated = stress_portfolio({"positions": {"A": 100.0, "B": 100.0},
                                   "returns_history": HISTORY, "tail_count": 3})
    assert calibrated["scenarios_calibrated"] is True
    assert calibrated["worst_pnl"] == pytest.approx(-14.0)


def test_stress_fails_closed():
    with pytest.raises(ValueError):  # held asset missing a shock
        stress_portfolio({"positions": {"A": 1.0, "B": 1.0},
                          "scenarios": [{"shocks": {"A": -0.1}}]})
    with pytest.raises(ValueError):  # probabilities do not sum to 1
        stress_portfolio({"positions": {"A": 1.0}, "scenarios": [
            {"shocks": {"A": -0.1}, "probability": 0.5}]})
    with pytest.raises(ValueError):  # bool position
        stress_portfolio({"positions": {"A": True},
                          "scenarios": [{"shocks": {"A": -0.1}}]})
    with pytest.raises(ValueError):  # shock below -100%
        stress_portfolio({"positions": {"A": 1.0},
                          "scenarios": [{"shocks": {"A": -1.5}}]})
