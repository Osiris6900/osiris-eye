"""#413/#414/#415 expansion-next primitives: fail-closed, paper-only."""
import math

import pytest

from osiris_api.research_lab import expansion_next as X


def _paper(r):
    assert r["live_trading_authorized"] is False
    assert r["live_execution"] is False


# ---- #413 -------------------------------------------------------------
def test_purged_kfold_purges_label_overlap_and_embargo():
    r = X.purged_kfold_splits(20, 4, label_horizon=2, embargo=1)
    _paper(r)
    assert r["ok"] and len(r["splits"]) == 4
    fold = r["splits"][1]
    assert fold["test"] == [5, 6, 7, 8, 9]
    # 3,4 purged (label window reaches test), 10 embargoed.
    assert fold["train"] == [0, 1, 2] + list(range(11, 20))
    all_test = sorted(i for s in r["splits"] for i in s["test"])
    assert all_test == list(range(20))
    for s in r["splits"]:
        assert not set(s["train"]) & set(s["test"])
    assert not X.purged_kfold_splits(3, 4)["ok"]
    assert not X.purged_kfold_splits(20, 4, embargo=-1)["ok"]
    assert not X.purged_kfold_splits(4, 2, label_horizon=10)["ok"]


def test_deflated_sharpe_penalises_many_trials():
    few = X.deflated_sharpe(selected_sharpe=1.0,
                            trial_sharpes=[0.0, 0.5, 1.0],
                            n_observations=250)
    many_trials = [((i % 21) - 10) / 20 for i in range(1000)]
    many = X.deflated_sharpe(selected_sharpe=1.0,
                             trial_sharpes=many_trials,
                             n_observations=250)
    _paper(many)
    assert few["ok"] and many["ok"]
    assert many["expected_max_null_sharpe"] > \
        few["expected_max_null_sharpe"]
    assert many["deflated_sharpe"] < few["deflated_sharpe"]
    strong = X.deflated_sharpe(selected_sharpe=3.0,
                               trial_sharpes=[0.0, 0.1, -0.1],
                               n_observations=1000)
    assert strong["deflated_sharpe"] > 0.99
    assert not X.deflated_sharpe(selected_sharpe=1.0,
                                 trial_sharpes=[1.0],
                                 n_observations=250)["ok"]
    assert not X.deflated_sharpe(selected_sharpe=float("nan"),
                                 trial_sharpes=[0.0, 1.0],
                                 n_observations=250)["ok"]


def test_champion_challenger_never_promotes():
    champ = [1.0 + (i % 3) * 0.01 for i in range(60)]
    better = [c - 0.2 for c in champ]
    r = X.champion_challenger_shadow(champ, better)
    _paper(r)
    assert r["verdict"] == "challenger_eligible_for_human_review"
    assert r["promoted"] is False and r["human_approval_required"]
    worse = X.champion_challenger_shadow(champ, [c + 0.2 for c in champ])
    assert worse["verdict"] == "keep_champion_rollback_recommended"
    assert not X.champion_challenger_shadow(champ[:5], better[:5])["ok"]
    assert not X.champion_challenger_shadow(champ, better[:-1])["ok"]


def test_risk_contributions_and_non_psd_rejected():
    r = X.portfolio_risk_contributions(
        ["A", "B"], [0.5, 0.5], [[0.04, 0.0], [0.0, 0.01]])
    _paper(r)
    assert r["ok"] and r["portfolio_volatility"] == pytest.approx(
        math.sqrt(0.0125))
    assert r["risk_share"]["A"] == pytest.approx(0.8)
    assert sum(r["risk_share"].values()) == pytest.approx(1.0)
    assert r["effective_bets"] == pytest.approx(1 / 0.68)
    assert not X.portfolio_risk_contributions(
        ["A", "B"], [0.5, 0.5], [[0.04, 0.09], [0.09, 0.01]])["ok"]
    assert not X.portfolio_risk_contributions(
        ["A", "B"], [0.5, 0.4], [[0.04, 0.0], [0.0, 0.01]])["ok"]
    assert not X.portfolio_risk_contributions(
        ["A", "B"], [0.5, 0.5], [[0.04, 0.01], [0.0, 0.01]])["ok"]


def test_rebalance_plan_band_and_cost_never_routes():
    r = X.rebalance_plan({"A": 0.6, "B": 0.4}, {"A": 0.5, "B": 0.5},
                         band=0.02, cost_bps=10, portfolio_value=1000)
    _paper(r)
    assert r["ok"] and r["routed"] is False
    assert r["gross_turnover"] == pytest.approx(0.2)
    assert r["estimated_cost"] == pytest.approx(0.2)
    quiet = X.rebalance_plan({"A": 0.51, "B": 0.49},
                             {"A": 0.5, "B": 0.5}, band=0.02)
    assert quiet["trades"] == {} and quiet["estimated_cost"] == 0
    assert not X.rebalance_plan({"A": 0.6}, {"A": 0.5, "B": 0.5})["ok"]


# ---- #414 -------------------------------------------------------------
CHAIN = [{"strike": 90, "call": 12, "put": 2},
         {"strike": 100, "call": 6, "put": 6},
         {"strike": 110, "call": 2, "put": 12}]


def test_options_chain_clean_and_butterfly_violation():
    r = X.options_chain_arbitrage(CHAIN, spot=100, rate=0.0, years=1.0)
    _paper(r)
    assert r["ok"] and r["executable_claim"] is False
    bad = [dict(q) for q in CHAIN]
    bad[1] = {"strike": 100, "call": 8, "put": 8}  # above chord (7)
    r2 = X.options_chain_arbitrage(bad, spot=100, rate=0.0, years=1.0)
    assert not r2["ok"]
    assert {v["kind"] for v in r2["violations"]} == {"butterfly_convexity"}
    parity = [dict(q) for q in CHAIN]
    parity[0]["put"] = 5
    kinds = {v["kind"] for v in X.options_chain_arbitrage(
        parity, spot=100, rate=0.0, years=1.0)["violations"]}
    assert "put_call_parity" in kinds
    assert not X.options_chain_arbitrage(CHAIN[:2], spot=100, rate=0,
                                         years=1)["ok"]
    assert not X.options_chain_arbitrage(
        list(reversed(CHAIN)), spot=100, rate=0, years=1)["ok"]


def test_futures_basis_roll_research_only():
    r = X.futures_basis_roll(spot=100, front_price=102, front_days=365,
                             rate=0.02, next_price=103, next_days=730)
    _paper(r)
    assert r["ok"] and r["executable_claim"] is False
    assert r["fair_value"] == pytest.approx(100 * math.exp(0.02))
    assert r["basis"] == 2
    assert r["roll_yield_annualized"] == pytest.approx(
        math.log(102 / 103))
    assert not X.futures_basis_roll(spot=100, front_price=102,
                                    front_days=365, rate=0.02,
                                    next_price=103)["ok"]
    assert not X.futures_basis_roll(spot=-1, front_price=102,
                                    front_days=365, rate=0.02)["ok"]


VENUES = [
    {"name": "live-venue", "mode": "live",
     "capabilities": {"market_data": True, "paper_orders": True}},
    {"name": "sandbox-b", "mode": "sandbox",
     "capabilities": {"market_data": True, "paper_orders": True,
                      "options_research": True}},
    {"name": "sandbox-a", "mode": "paper",
     "capabilities": {"market_data": True, "paper_orders": False}}]


def test_sandbox_negotiation_denies_live_billing_unknown():
    r = X.sandbox_capability_negotiation(
        VENUES, ["market_data", "options_research"])
    _paper(r)
    assert r["ok"] and r["selected"] == "sandbox-b"
    assert r["routed"] is False and r["connected"] is False
    for req in (["live_orders"], ["billing"], ["withdrawals"],
                ["teleport"]):
        denied = X.sandbox_capability_negotiation(VENUES, req)
        assert not denied["ok"] and denied["selected"] is None
    none = X.sandbox_capability_negotiation(VENUES, ["futures_research"])
    assert not none["ok"] and none["selected"] is None


# ---- #415 -------------------------------------------------------------
def test_dp_budget_and_gaussian_sigma():
    r = X.dp_budget_accountant(
        [{"epsilon": 0.4, "delta": 1e-5}, {"epsilon": 0.4}],
        epsilon_budget=1.0, delta_budget=1e-4)
    _paper(r)
    assert r["ok"] and r["epsilon_remaining"] == pytest.approx(0.2)
    over = X.dp_budget_accountant([{"epsilon": 0.6}, {"epsilon": 0.6}],
                                  epsilon_budget=1.0, delta_budget=1e-4)
    assert not over["ok"] and over["further_rounds_allowed"] is False
    assert not X.dp_budget_accountant([{"epsilon": -1}],
                                      epsilon_budget=1.0,
                                      delta_budget=1e-4)["ok"]
    s = X.gaussian_mechanism_sigma(sensitivity=1.0, epsilon=0.5,
                                   delta=1e-5)
    assert s["ok"] and s["sigma"] == pytest.approx(
        math.sqrt(2 * math.log(1.25e5)) / 0.5)
    assert not X.gaussian_mechanism_sigma(sensitivity=1.0, epsilon=2.0,
                                          delta=1e-5)["ok"]


def test_secure_aggregation_masks_cancel_dropout_unmasked():
    parts = [{"id": "p1", "plain": [1, 2], "masked": [6, -1]},
             {"id": "p2", "plain": [3, 4], "masked": [-2, 7]}]
    r = X.secure_aggregation_check(parts, expected_ids=["p1", "p2"])
    _paper(r)
    assert r["ok"] and r["aggregate"] == [4.0, 6.0]
    drop = X.secure_aggregation_check(parts[:1],
                                      expected_ids=["p1", "p2"])
    assert not drop["ok"] and drop["missing"] == ["p2"]
    unmasked = [dict(parts[0], masked=[1, 2]), parts[1]]
    assert not X.secure_aggregation_check(
        unmasked, expected_ids=["p1", "p2"])["ok"]
    stranger = parts + [{"id": "px", "plain": [0, 0], "masked": [1, 1]}]
    assert not X.secure_aggregation_check(
        stranger, expected_ids=["p1", "p2"])["ok"]


def test_causal_evalue():
    r = X.causal_sensitivity_evalue(2.0, ci_limit=1.5)
    _paper(r)
    assert r["evalue"] == pytest.approx(2 + math.sqrt(2))
    assert r["evalue_ci_limit"] == pytest.approx(1.5 + math.sqrt(0.75))
    protective = X.causal_sensitivity_evalue(0.5)
    assert protective["evalue"] == pytest.approx(2 + math.sqrt(2))
    crossed = X.causal_sensitivity_evalue(2.0, ci_limit=0.9)
    assert crossed["evalue_ci_limit"] == 1.0
    assert not X.causal_sensitivity_evalue(0)["ok"]
    assert not X.causal_sensitivity_evalue(float("inf"))["ok"]


def test_adversarial_trace_fuzz_oracle_properties():
    r = X.adversarial_trace_fuzz(seed=7, trials=300)
    _paper(r)
    assert r["ok"] and r["live_order_traces"] > 0
    assert r["traces_flagged"] >= r["live_order_traces"]
    again = X.adversarial_trace_fuzz(seed=7, trials=300)
    assert again == r  # deterministic
    assert not X.adversarial_trace_fuzz(trials=0)["ok"]
    assert not X.adversarial_trace_fuzz(trials=10 ** 9)["ok"]
