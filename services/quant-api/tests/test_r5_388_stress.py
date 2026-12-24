"""#388: reproducible named scenarios + fail-closed breach reports.

Regression core: a scenario that omits a held symbol used to treat it as
a 0% move, so a large unshocked position read as "no breach". Malformed
inputs (strings, None, non-string keys, duplicates after normalisation,
overflow to inf) likewise produced reports or raw TypeErrors.
"""
import math

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_execution import (
    initialize_paper_account,
    mark_to_market,
    submit_paper_order,
)
from osiris_api.paper_stress import stress_paper_book
from osiris_api.prod_services import stress_service
from osiris_api.research_lab import risk
from osiris_api.risk import RiskLimits

NOW = "2026-11-23T15:00:00+00:00"
FRESH = "2026-11-23T14:59:30+00:00"


# --- scenario library -------------------------------------------------------

def test_library_has_the_four_named_scenarios_and_is_unapproved():
    out = stress_service.run_scenario_library(
        {"A": 1000.0, "B": -500.0}, loss_limit=400.0)
    assert sorted(out["scenarios"]) == [
        "crash", "gap", "liquidity_freeze", "volatility_shock"]
    # crash: (1000 - 500) * -0.35; freeze: -5% marks - 15% of gross 1500.
    assert out["scenarios"]["crash"]["pnl"] == pytest.approx(-175.0)
    assert out["scenarios"]["liquidity_freeze"]["pnl"] == pytest.approx(
        -25.0 - 225.0)
    assert out["scenarios"]["liquidity_freeze"]["breach"] is False
    assert out["worst_scenario"] == "liquidity_freeze"
    assert out["gross_exposure"] == 1500.0 and out["net_exposure"] == 500.0
    # Magnitudes are provisional: never presented as signed off.
    assert out["scenario_library_approved"] is False
    assert out["requires_independent_risk_signoff"] is True
    assert out["live_trading_authorized"] is False
    assert out["live_execution"] is False


def test_library_breach_report_and_subset_selection():
    out = stress_service.run_scenario_library(
        {"A": 10_000.0}, loss_limit=1000.0, scenarios=["gap", "crash"])
    assert sorted(out["scenarios"]) == ["crash", "gap"]
    assert out["breached_scenarios"] == ["crash", "gap"]
    assert out["breach_count"] == 2 and out["worst_scenario"] == "crash"
    for bad in (["nope"], [], ["crash", "crash"], "crash", [1]):
        with pytest.raises(ValueError):
            stress_service.run_scenario_library({"A": 1.0}, scenarios=bad)


def test_report_is_reproducible_and_order_insensitive():
    a = stress_service.stress_scenarios(
        {"B": 500.0, "A": 1000.0},
        {"mild": {"B": 0.0, "A": -0.05}, "crash": {"A": -0.4, "B": -0.2}},
        loss_limit=300.0)
    b = stress_service.stress_scenarios(
        {"A": 1000.0, "B": 500.0},
        {"crash": {"B": -0.2, "A": -0.4}, "mild": {"A": -0.05, "B": 0.0}},
        loss_limit=300.0)
    assert a == b
    assert len(a["input_digest"]) == 64
    c = stress_service.stress_scenarios(
        {"A": 1000.0, "B": 500.0},
        {"crash": {"A": -0.41, "B": -0.2}, "mild": {"A": -0.05, "B": 0.0}},
        loss_limit=300.0)
    assert c["input_digest"] != a["input_digest"]


def test_worst_tie_breaks_by_name_not_insertion_order():
    out = stress_service.stress_scenarios(
        {"A": 100.0}, {"zeta": {"A": -0.1}, "alpha": {"A": -0.1}})
    assert out["worst_scenario"] == "alpha"


# --- fail-closed validation (both float services) ---------------------------

@pytest.mark.parametrize("portfolio,scenarios", [
    ({"A": 1000.0, "B": 100_000.0}, {"mild": {"A": -0.05}}),   # partial
    ({"A": 100.0}, {"x": {"A": -0.1, "ZZZ": -0.9}}),           # unheld
    ({"A": "100"}, {"x": {"A": -0.5}}),                        # string value
    ({"A": 100.0}, {"x": {"A": "-0.5"}}),
    ({"A": None}, {"x": {"A": -0.5}}),                         # was TypeError
    ({1: 100.0}, {"x": {1: -0.5}}),                           # non-str key
    ({"a": 100.0, "A": 50.0}, {"x": {"A": -0.5}}),            # dup normalised
    ({"A": 100.0}, {"x": {"a": -0.1, "A": -0.5}}),
    ({"A": 1e308}, {"x": {"A": 1e308}}),                       # overflow inf
    ({"A": True}, {"x": {"A": -0.5}}),
    ({"A": 100.0}, {"": {"A": -0.5}}),
    ({"A": 100.0}, {"x": {"A": math.nan}}),
])
def test_stress_scenarios_fail_closed(portfolio, scenarios):
    with pytest.raises(ValueError):
        stress_service.stress_scenarios(portfolio, scenarios, loss_limit=10.0)


@pytest.mark.parametrize("limit", ["10", True, math.inf, -1.0, [1]])
def test_loss_limit_must_be_a_real_number(limit):
    with pytest.raises(ValueError):
        stress_service.stress_scenarios(
            {"A": 100.0}, {"x": {"A": -0.5}}, loss_limit=limit)
    with pytest.raises(ValueError):
        risk.stress({"A": 100.0}, {"A": -0.5}, loss_limit=limit)


def test_research_stress_full_coverage_and_contributions():
    with pytest.raises(ValueError, match="missing held"):
        risk.stress({"A": 100.0, "B": 100_000.0}, {"A": -0.05},
                    loss_limit=10.0)
    with pytest.raises(ValueError, match="unheld"):
        risk.stress({"A": 100.0}, {"A": -0.05, "B": -0.5})
    with pytest.raises(ValueError):
        risk.stress({"A": 1e308}, {"A": 1e308})
    out = risk.stress({"b": -200.0, "A": 100.0}, {"A": -0.5, "B": -0.25},
                      loss_limit=10.0)
    assert out["contributions"] == {"A": -50.0, "B": 50.0}
    assert out["scenario_pnl"] == 0.0 and out["breach"] is False
    assert out["complete"] is True and out["gross_exposure"] == 300.0
    assert out["live_trading_authorized"] is False


# --- canonical paper book ----------------------------------------------------

@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB",
                       str(tmp_path / "paper.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH",
                       str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", RiskLimits(
        max_order_notional=100_000, max_position_notional=100_000,
        max_daily_loss=100_000, max_gross_exposure=100_000))
    assert submit_paper_order(
        client_order_id="buy", symbol="BTC", side="BUY", quantity="1",
        price="100", fee="0", observed_at=FRESH, now=NOW,
        risk_service_available=True, kill_switch_active=False,
    )["status"] == "filled"
    mark_to_market({"BTC": "110"}, observed_at=FRESH, now=NOW)


def test_paper_book_breach_report(book):
    report = stress_paper_book(NOW, {"BTC": "-0.10"}, loss_limit="5")
    assert report["pnl_change"] == "-11"
    assert report["loss_limit"] == "5"
    assert report["breach"] is True and report["breach_evaluable"] is True
    assert report["held_count"] == 1
    assert report["live_trading_authorized"] is False
    assert len(report["input_digest"]) == 64
    calm = stress_paper_book(NOW, {"BTC": "-0.10"}, loss_limit="50")
    assert calm["breach"] is False
    assert calm["input_digest"] != report["input_digest"]
    no_limit = stress_paper_book(NOW, {"BTC": "-0.10"})
    assert no_limit["breach"] is None
    assert no_limit["breach_evaluable"] is False


def test_paper_book_rejects_duplicate_and_bad_limit(book):
    with pytest.raises(ValueError, match="duplicate_stress_shock"):
        stress_paper_book(NOW, {"btc": "-0.1", "BTC": "-0.9"})
    with pytest.raises(ValueError, match="duplicate_stress_shock"):
        stress_paper_book(NOW, {"*": "-0.1", " * ": "-0.9"})
    for bad in ("-1", "nan", "inf", 5, True):
        with pytest.raises(ValueError, match="invalid_stress_loss_limit"):
            stress_paper_book(NOW, {"BTC": "-0.1"}, loss_limit=bad)


def test_paper_stress_route_accepts_loss_limit_only(book):
    client = TestClient(app)
    ok = client.post("/paper/execution/stress", json={
        "as_of": NOW, "shocks": {"BTC": "-0.10"}, "loss_limit": "5"})
    assert ok.status_code == 200 and ok.json()["breach"] is True
    bad = client.post("/paper/execution/stress", json={
        "as_of": NOW, "shocks": {"BTC": "-0.10"}, "loss_limit": "5",
        "positions": []})
    assert bad.status_code == 422


def test_zero_probability_losing_scenario_shortfall_is_undefined_not_crash():
    from osiris_api import stress_testing
    out = stress_testing.stress_portfolio({
        "positions": {"A": 100},
        "scenarios": [
            {"name": "bad", "shocks": {"A": -0.5}, "probability": 0},
            {"name": "good", "shocks": {"A": 0.1}, "probability": 1}]})
    assert out["expected_shortfall_losing_scenarios"] is None
    assert out["worst_pnl"] == -50.0


def test_case_variant_assets_rejected_and_correlation_never_nan():
    from osiris_api import stress_testing
    with pytest.raises(ValueError, match="unique ignoring case"):
        stress_testing.stress_portfolio({
            "positions": {"AAPL": 100, "aapl": -100},
            "scenarios": [{"name": "x",
                           "shocks": {"AAPL": -0.1, "aapl": -0.1}}]})
    out = stress_testing.calibrate_joint_scenarios(
        {"A": [1e308, -0.5] * 5, "B": [-0.5, 1e308] * 5})
    assert out["pairwise_correlations"] == {"A|B": None}


def test_expected_shortfall_and_scenario_names_stay_finite_and_unique():
    assert math.isfinite(risk.historical_es([-1e308] * 10, 0.5))
    with pytest.raises(ValueError, match="duplicate scenario"):
        stress_service.stress_scenarios(
            {"A": 100}, {"Crash": {"A": -0.1}, "crash": {"A": -0.2}})
