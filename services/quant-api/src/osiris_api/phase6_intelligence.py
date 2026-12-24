"""Phase 6 quantitative research diagnostics; no live trading or forecast guarantees.

Fail-closed input contract: booleans and numeric strings are not
measurements (``float(True)``/``float("0.5")`` coercion is rejected),
series/candidate counts are bounded, asset/strategy identities are
unique ignoring case and padding, missing candidate fields are not
defaulted to their best value, and no diagnostic publishes a
non-finite number.
"""
from __future__ import annotations

import math
from statistics import mean, pstdev

MAX_OBSERVATIONS = 100_000
MAX_ASSETS = 1_000
MAX_CANDIDATES = 1_000
MAX_PERIODS_PER_YEAR = 100_000


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def _integer(value, name, minimum):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _finite(values, name, minimum=1):
    if not isinstance(values, list) or not minimum <= len(values) <= MAX_OBSERVATIONS:
        raise ValueError(
            f"{name} must contain between {minimum} and "
            f"{MAX_OBSERVATIONS} observations")
    return [_number(x, name) for x in values]


def _check_finite_outputs(values, label):
    if not all(math.isfinite(x) for x in values):
        raise ValueError(f"{label} overflowed finite range")


def walk_forward_validation(returns, train_size, test_size, step=None):
    r = _finite(returns, "returns", 3)
    train_size = _integer(train_size, "train_size", 2)
    test_size = _integer(test_size, "test_size", 1)
    if train_size + test_size > len(r):
        raise ValueError("invalid walk-forward window sizes")
    step = test_size if step is None else _integer(step, "step", 1)
    folds, start = [], 0
    while start + train_size + test_size <= len(r):
        train = r[start:start + train_size]
        test = r[start + train_size:start + train_size + test_size]
        try:
            vol = pstdev(train)
            train_mean, test_mean = mean(train), mean(test)
        except (OverflowError, ValueError):
            raise ValueError("walk-forward fold metrics overflowed") from None
        _check_finite_outputs([vol, train_mean, test_mean], "walk-forward fold")
        folds.append({"train_start": start, "train_end": start + train_size,
                      "test_start": start + train_size, "test_end": start + train_size + test_size,
                      "train_mean": train_mean, "test_mean": test_mean,
                      "train_volatility": vol, "test_observations": len(test)})
        start += step
    return {"folds": folds, "fold_count": len(folds),
            "validation": "chronological_expanding_origin_no_shuffling",
            "untouched_final_test_set_used": False,
            "warning": "Fold summaries are diagnostics, not proof of predictive skill."}


def portfolio_risk_diagnostics(returns, weights, periods_per_year=252):
    if not isinstance(returns, dict) or not returns or len(returns) > MAX_ASSETS:
        raise ValueError("returns must be a bounded non-empty asset-to-series mapping")
    if any(not isinstance(k, str) or not k.strip() or len(k) > 128
           for k in returns):
        raise ValueError("asset names must be bounded non-empty strings")
    if len({k.strip().casefold() for k in returns}) != len(returns):
        raise ValueError("assets must be unique ignoring case and padding")
    names = sorted(returns)
    series = {k: _finite(returns[k], f"returns[{k}]", 2) for k in names}
    n = len(series[names[0]])
    if any(len(v) != n for v in series.values()):
        raise ValueError("asset return series must have equal lengths")
    if not isinstance(weights, dict) or set(weights) != set(names):
        raise ValueError("weights and return universes must match")
    w = {k: _number(weights[k], f"weights[{k}]") for k in names}
    periods_per_year = _integer(periods_per_year, "periods_per_year", 1)
    if periods_per_year > MAX_PERIODS_PER_YEAR:
        raise ValueError("periods_per_year must be a positive integer")
    try:
        port = [math.fsum(w[k] * series[k][i] for k in names) for i in range(n)]
    except (OverflowError, ValueError):
        raise ValueError("portfolio returns overflowed finite range") from None
    _check_finite_outputs(port, "portfolio returns")
    try:
        vol = pstdev(port) * math.sqrt(periods_per_year)
    except (OverflowError, ValueError):
        raise ValueError("portfolio volatility overflowed finite range") from None
    equity, peak, max_dd = 1.0, 1.0, 0.0
    for x in port:
        equity *= 1 + x
        if not math.isfinite(equity):
            raise ValueError("portfolio equity overflowed finite range")
        peak = max(peak, equity)
        max_dd = min(max_dd, equity / peak - 1)
    gross = math.fsum(abs(x) for x in w.values())
    hhi = math.fsum((x / gross) ** 2 for x in w.values()) if gross else 0
    _check_finite_outputs([vol, max_dd, gross, hhi], "portfolio risk")
    return {"portfolio_period_returns": port, "annualized_volatility": vol,
            "max_drawdown": max_dd, "gross_leverage": gross,
            "weight_concentration_hhi": hhi,
            "asset_count": len(names), "risk_status": "diagnostic_only"}


def execution_intelligence(quantity, adv, half_spread_bps, volatility, impact_coefficient=1.0, max_participation=0.1):
    quantity = _number(quantity, "quantity")
    adv = _number(adv, "adv")
    half_spread_bps = _number(half_spread_bps, "half_spread_bps")
    volatility = _number(volatility, "volatility")
    impact_coefficient = _number(impact_coefficient, "impact_coefficient")
    max_participation = _number(max_participation, "max_participation")
    if quantity < 0 or adv <= 0 or half_spread_bps < 0 or volatility < 0 or impact_coefficient < 0 or not 0 < max_participation <= 1:
        raise ValueError("invalid execution inputs")
    participation = quantity / adv
    impact = impact_coefficient * volatility * math.sqrt(participation) * 10000 if participation else 0.0
    total = 2 * half_spread_bps + impact
    _check_finite_outputs([participation, impact, total], "execution estimate")
    return {"participation_rate": participation, "estimated_impact_bps": impact,
            "estimated_round_trip_cost_bps": total,
            "capacity_status": "within_limit" if participation <= max_participation else "exceeds_participation_limit",
            "max_participation": max_participation, "execution_enabled": False,
            "model": "square_root_impact_heuristic_not_calibrated"}


def model_validation(reference, current, reference_accuracy, current_accuracy, psi_threshold=0.2, max_accuracy_drop=0.05):
    a, b = _finite(reference, "reference", 2), _finite(current, "current", 2)
    reference_accuracy = _number(reference_accuracy, "reference_accuracy")
    current_accuracy = _number(current_accuracy, "current_accuracy")
    psi_threshold = _number(psi_threshold, "psi_threshold")
    max_accuracy_drop = _number(max_accuracy_drop, "max_accuracy_drop")
    if not 0 <= reference_accuracy <= 1 or not 0 <= current_accuracy <= 1 or psi_threshold <= 0 or not 0 <= max_accuracy_drop <= 1:
        raise ValueError("invalid accuracy or threshold")
    lo, hi = min(a), max(a)
    if hi == lo:
        psi = 0.0 if all(x == lo for x in b) else 13.815510557964274
    else:
        if not math.isfinite(hi - lo):
            raise ValueError("reference range overflowed finite range")
        edges = [lo + (hi - lo) * i / 10 for i in range(11)]
        def counts(xs):
            c = [0] * 10
            for x in xs:
                idx = min(9, max(0, next((i for i in range(10) if x <= edges[i + 1]), 9)))
                c[idx] += 1
            return [max(v / len(xs), 1e-6) for v in c]
        p, q = counts(a), counts(b)
        psi = sum((y - x) * math.log(y / x) for x, y in zip(p, q))
    _check_finite_outputs([psi], "model validation psi")
    drop = reference_accuracy - current_accuracy
    alerts = []
    if psi > psi_threshold: alerts.append("feature_distribution_drift")
    if drop > max_accuracy_drop: alerts.append("performance_degradation")
    return {"psi": psi, "accuracy_drop": drop, "alerts": alerts,
            "deployment_authorized": False, "status": "review_required" if alerts else "no_threshold_breach_detected",
            "note": "Threshold checks do not authorize deployment; evaluate labels, calibration and untouched OOS data."}


def macro_intelligence(inflation_change, rates_change, growth_change, volatility_change):
    inflation, rates, growth, vol = [
        _number(x, name) for x, name in zip(
            [inflation_change, rates_change, growth_change, volatility_change],
            ["inflation_change", "rates_change", "growth_change",
             "volatility_change"])]
    if vol < 0:
        raise ValueError("volatility_change cannot be negative")
    if growth < 0 and inflation > 0: regime = "stagflationary_pressure"
    elif growth < 0: regime = "growth_contraction"
    elif inflation > 0 and rates > 0: regime = "inflation_and_tightening"
    elif growth > 0 and inflation <= 0: regime = "disinflationary_growth"
    else: regime = "mixed_or_transition"
    return {"regime": regime, "inputs": {"inflation_change": inflation, "rates_change": rates,
            "growth_change": growth, "volatility_change": vol},
            "confidence": "not_estimated", "source_data_connected": False,
            "interpretation": "Rule-based label only; inputs require timestamped, point-in-time macro data."}


def rank_strategies(candidates, multiple_testing_penalty=0.01):
    if not isinstance(candidates, list) or not candidates \
            or len(candidates) > MAX_CANDIDATES:
        raise ValueError("candidates must be a bounded non-empty list")
    penalty_rate = _number(multiple_testing_penalty, "multiple_testing_penalty")
    if penalty_rate < 0:
        raise ValueError("multiple_testing_penalty must be finite and non-negative")
    out = []
    seen = set()
    for item in candidates:
        if not isinstance(item, dict):
            raise ValueError("invalid strategy candidate fields")
        # Missing metrics used to default to 0 -- the best possible
        # drawdown/turnover -- so an empty candidate ranked as clean.
        if not {"name", "oos_sharpe", "max_drawdown", "turnover"} <= set(item):
            raise ValueError("invalid strategy candidate fields")
        raw_name = item["name"]
        if not isinstance(raw_name, str) or not raw_name.strip() \
                or len(raw_name.strip()) > 128:
            raise ValueError("invalid strategy candidate fields")
        name = raw_name.strip()
        if name.casefold() in seen:
            raise ValueError("strategy names must be unique ignoring case")
        seen.add(name.casefold())
        sharpe = _number(item["oos_sharpe"], "oos_sharpe")
        dd = _number(item["max_drawdown"], "max_drawdown")
        turnover = _number(item["turnover"], "turnover")
        trials = _integer(item.get("trials_tested", 1), "trials_tested", 1)
        if trials > 1_000_000_000:
            raise ValueError("trials_tested out of bounds")
        if dd > 0 or turnover < 0:
            raise ValueError("invalid strategy candidate fields")
        penalty = penalty_rate * math.log1p(trials - 1)
        score = sharpe + dd - 0.001 * turnover - penalty
        _check_finite_outputs([penalty, score], "strategy score")
        out.append({"name": name, "score": score, "multiple_testing_penalty": penalty,
                    "oos_sharpe_input": sharpe, "max_drawdown_input": dd, "turnover_input": turnover})
    out.sort(key=lambda x: x["score"], reverse=True)
    return {"ranked_candidates": out, "ranking_method": "oos_sharpe_plus_drawdown_minus_turnover_and_trial_penalty",
            "validated_alpha": False, "recommendation": "research_triage_only"}
