"""System 15: Stress Testing (dedicated module).

Two honest modes:
- ``calibrate_joint_scenarios``: empirical joint scenarios taken from
  the worst dates of caller-supplied aligned history. Because each
  scenario is an actual historical joint return vector, cross-asset
  dependence is preserved rather than assumed independent. This is
  calibrated *to the supplied history only* -- it is not a validated
  forecast and says so.
- ``stress_portfolio``: apply joint shocks to position values. A held
  asset missing from a scenario fails closed (never silently shocked
  by zero). Caller-invented shocks are labelled uncalibrated.

Unknown fields, supplying both caller scenarios and a returns history
(the history silently won), shocks for unheld assets, duplicate
scenario names, and non-finite gross/P&L results all fail closed: an
overflowing book must never report ``worst_pnl=inf`` with
``loss_limit_breached=False``.

Paper-only: a stress loss is a research number, not a margin call,
liquidation, or live risk authorization.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_a_common import (
    PAPER_ONLY,
    aligned_series,
    correlation,
    finite,
    integer,
    mapping,
    name,
)


def calibrate_joint_scenarios(returns: Any, *, tail_count: int = 5) -> dict[str, Any]:
    if isinstance(returns, dict) and len(returns) > 1000:
        raise ValueError("at most 1000 assets per calibration")
    data = aligned_series(returns, "returns", min_len=10)
    if len(next(iter(data.values()))) > 100_000:
        raise ValueError("at most 100000 observations per asset")
    for asset, values in data.items():
        if any(v < -1.0 for v in values):
            raise ValueError(
                f"returns.{asset} below -100% cannot be a price return")
    if len({a.casefold() for a in data}) != len(data):
        raise ValueError("returns assets must be unique ignoring case")
    assets = sorted(data)
    n = len(next(iter(data.values())))
    tail = integer(tail_count, "tail_count", minimum=1)
    if tail > n:
        raise ValueError("tail_count must not exceed observations")
    # Scaled mean: sum() of huge-but-finite returns overflowed to inf,
    # making every date tie as "worst" and the tail arbitrary.
    equal_weight = [sum(data[a][t] / len(assets) for a in assets)
                    for t in range(n)]
    worst = sorted(range(n), key=lambda t: equal_weight[t])[:tail]
    scenarios = [
        {"name": f"historical_joint_t{t}",
         "shocks": {a: data[a][t] for a in assets},
         "probability": 1.0 / tail,
         "source_observation_index": t}
        for t in worst
    ]
    correlations = {}
    for i, a in enumerate(assets):
        for b in assets[i + 1:]:
            try:
                value = correlation(data[a], data[b])
            except ValueError:
                value = None  # constant series: honestly unknown
            # Overflow in the correlation sums yields nan; publishing
            # nan as a measured dependence is not honest either.
            correlations[f"{a}|{b}"] = value if value is not None \
                and math.isfinite(value) else None
    return {
        "system": 15, **PAPER_ONLY,
        "assets": assets, "observations": n, "scenarios": scenarios,
        "pairwise_correlations": correlations,
        "calibration": "empirical_joint_tail_of_supplied_history",
        "calibrated_to_supplied_history": True,
        "validated_forecast": False,
    }


def _scenario(raw: Any, index: int, held: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"scenarios[{index}] must be an object")
    extra = set(raw) - {"name", "shocks", "probability",
                        "source_observation_index"}
    if extra:
        raise ValueError(f"scenarios[{index}] unknown fields: {sorted(extra)}")
    shocks_map = mapping(raw.get("shocks"), f"scenarios[{index}].shocks")
    if len({a.casefold() for a in shocks_map}) != len(shocks_map):
        raise ValueError(
            f"scenarios[{index}].shocks assets must be unique ignoring case")
    shocks = {a: finite(v, f"scenarios[{index}].shocks.{a}")
              for a, v in shocks_map.items()}
    for a, shock in shocks.items():
        if shock < -1.0:
            raise ValueError(f"shock for {a} must be >= -1 (cannot lose more than held)")
    missing = held - set(shocks)
    if missing:
        raise ValueError(
            f"scenarios[{index}] missing shocks for held assets: {sorted(missing)}")
    unheld = set(shocks) - held
    if unheld:
        raise ValueError(
            f"scenarios[{index}] shocks for unheld assets: {sorted(unheld)}")
    probability = raw.get("probability")
    return {
        "name": name(raw.get("name", f"scenario_{index}"), f"scenarios[{index}].name"),
        "shocks": shocks,
        "probability": None if probability is None
        else finite(probability, f"scenarios[{index}].probability"),
    }


def stress_portfolio(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {"positions", "scenarios", "returns_history",
                              "tail_count", "loss_limit"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    if payload.get("returns_history") is not None \
            and payload.get("scenarios") is not None:
        raise ValueError(
            "supply scenarios or returns_history, not both "
            "(one would be silently ignored)")
    if payload.get("returns_history") is None and "tail_count" in payload:
        raise ValueError("tail_count requires returns_history")
    positions_map = mapping(payload.get("positions"), "positions")
    if len(positions_map) > 10_000:
        raise ValueError("at most 10000 positions per evaluation")
    if len({a.casefold() for a in positions_map}) != len(positions_map):
        # "AAPL"/"aapl" are one held asset; as two rows each could take
        # a different shock and fabricate or hide the stressed P&L.
        raise ValueError("positions assets must be unique ignoring case")
    positions = {a: finite(v, f"positions.{a}") for a, v in positions_map.items()}
    if any(v == 0.0 for v in positions.values()):
        raise ValueError("positions must be non-zero (drop zero holdings)")
    gross = sum(abs(v) for v in positions.values())
    net = sum(positions.values())
    if not (math.isfinite(gross) and math.isfinite(net)):
        raise ValueError("gross/net exposure is not finite (overflow)")

    calibrated = False
    if payload.get("returns_history") is not None:
        calibrated_scenarios = calibrate_joint_scenarios(
            payload["returns_history"],
            tail_count=payload.get("tail_count", 5))
        raw_scenarios: Any = calibrated_scenarios["scenarios"]
        calibrated = True
    else:
        raw_scenarios = payload.get("scenarios")
    if not isinstance(raw_scenarios, (list, tuple)) or not raw_scenarios:
        raise ValueError("supply scenarios or returns_history")
    if len(raw_scenarios) > 500:
        raise ValueError("at most 500 scenarios per evaluation")
    scenarios = [_scenario(s, i, set(positions)) for i, s in enumerate(raw_scenarios)]
    names = [s["name"] for s in scenarios]
    if len({n.casefold() for n in names}) != len(names):
        # "Crash"/"crash" would make worst_scenario ambiguous.
        raise ValueError("scenario names must be unique ignoring case")

    probabilities = [s["probability"] for s in scenarios]
    if any(p is not None for p in probabilities):
        if any(p is None or p < 0 for p in probabilities):
            raise ValueError("scenario probabilities must all be present and >= 0")
        if abs(sum(probabilities) - 1.0) > 1e-9:
            raise ValueError("scenario probabilities must sum to 1")

    results = []
    for scenario in scenarios:
        contributions = {a: positions[a] * scenario["shocks"][a] for a in positions}
        pnl = sum(contributions.values())
        if not math.isfinite(pnl) or not all(
                math.isfinite(v) for v in contributions.values()):
            raise ValueError(
                f"scenario {scenario['name']!r} P&L is not finite (overflow)")
        results.append({
            "name": scenario["name"], "pnl": pnl,
            "pnl_fraction_of_gross": pnl / gross,
            "contributions": contributions,
            "probability": scenario["probability"],
        })
    worst = min(results, key=lambda r: r["pnl"])
    expected_pnl = None
    expected_shortfall = None
    if probabilities[0] is not None:
        expected_pnl = sum(r["probability"] * r["pnl"] for r in results)
        if not math.isfinite(expected_pnl):
            raise ValueError("expected P&L is not finite (overflow)")
        # Probability-weighted mean of losing scenarios only.
        losing = [(r["probability"], r["pnl"]) for r in results if r["pnl"] < 0]
        losing_mass = sum(p for p, _ in losing)
        if losing and losing_mass > 0:
            # Zero-probability losing scenarios have no probability-
            # weighted mean; dividing by their zero mass crashed.
            expected_shortfall = (
                sum(p * pnl for p, pnl in losing) / losing_mass)
    loss_limit = payload.get("loss_limit")
    limit = None if loss_limit is None else finite(loss_limit, "loss_limit")
    if limit is not None and limit < 0:
        raise ValueError("loss_limit must be >= 0")
    return {
        "system": 15, **PAPER_ONLY,
        "gross_exposure": gross, "net_exposure": net,
        "scenarios": results,
        "worst_scenario": worst["name"], "worst_pnl": worst["pnl"],
        "worst_loss_fraction_of_gross": max(0.0, -worst["pnl"]) / gross,
        "expected_pnl": expected_pnl,
        "expected_shortfall_losing_scenarios": expected_shortfall,
        "loss_limit": limit,
        "loss_limit_breached": None if limit is None else worst["pnl"] < -limit,
        "calibrated_to_supplied_history": calibrated,
        "scenarios_calibrated": calibrated,
        "validated_forecast": False,
        "finite_check": math.isfinite(worst["pnl"]),
    }
