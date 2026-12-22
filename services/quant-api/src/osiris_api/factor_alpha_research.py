"""System 20: Factor & Alpha Research (dedicated factor-analysis module).

This is the dedicated module the 70-system registry flagged as missing.
It provides, over caller-supplied research data only:
- time-series factor regression (OLS via normal equations, stdlib):
  alpha, betas, residual volatility, R-squared, coefficient t-stats;
- cross-sectional factor evaluation: Pearson IC, Spearman rank IC,
  and a cost-aware long-short quintile spread (paper only).

Honest labels: in-sample alpha is not a validated edge
(``validated_alpha`` is always False); t-stats assume i.i.d. residuals
and are labelled as such. Nothing here trades.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_a_common import (
    PAPER_ONLY,
    aligned_series,
    correlation,
    finite,
    mapping,
    mean,
    series,
    variance,
)


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting; singular fails closed."""
    n = len(vector)
    aug = [row[:] + [vector[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-14:
            raise ValueError("factor design matrix is singular / collinear")
        aug[col], aug[pivot] = aug[pivot], aug[col]
        for row in range(n):
            if row != col:
                factor = aug[row][col] / aug[col][col]
                for k in range(col, n + 1):
                    aug[row][k] -= factor * aug[col][k]
    return [aug[i][n] / aug[i][i] for i in range(n)]


def _invert(matrix: list[list[float]]) -> list[list[float]]:
    n = len(matrix)
    columns = []
    for i in range(n):
        unit = [1.0 if j == i else 0.0 for j in range(n)]
        columns.append(_solve(matrix, unit))
    return [[columns[j][i] for j in range(n)] for i in range(n)]


def factor_regression(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    y = series(payload.get("asset_returns"), "asset_returns", min_len=5)
    factors = aligned_series(payload.get("factor_returns"), "factor_returns", min_len=5)
    factor_names = sorted(factors)
    if any(len(factors[f]) != len(y) for f in factor_names):
        raise ValueError("asset_returns and factor_returns must align")
    n, k = len(y), len(factor_names)
    if n <= k + 2:
        raise ValueError("need more observations than factors + 2")
    # Design matrix with intercept.
    design = [[1.0] + [factors[f][t] for f in factor_names] for t in range(n)]
    p = k + 1
    xtx = [[sum(design[t][i] * design[t][j] for t in range(n))
            for j in range(p)] for i in range(p)]
    xty = [sum(design[t][i] * y[t] for t in range(n)) for i in range(p)]
    coef = _solve(xtx, xty)
    fitted = [sum(design[t][i] * coef[i] for i in range(p)) for t in range(n)]
    residuals = [y[t] - fitted[t] for t in range(n)]
    ss_res = sum(r * r for r in residuals)
    ss_tot = sum((v - mean(y)) ** 2 for v in y)
    if ss_tot == 0.0:
        raise ValueError("asset_returns is constant; regression is meaningless")
    dof = n - p
    sigma2 = ss_res / dof
    xtx_inv = _invert(xtx)
    t_stats = []
    for i in range(p):
        se = math.sqrt(max(sigma2 * xtx_inv[i][i], 0.0))
        t_stats.append(coef[i] / se if se > 0 else None)
    return {
        "system": 20, **PAPER_ONLY,
        "observations": n, "factors": factor_names,
        "alpha_per_period": coef[0],
        "alpha_t_stat": t_stats[0],
        "betas": {f: coef[i + 1] for i, f in enumerate(factor_names)},
        "beta_t_stats": {f: t_stats[i + 1] for i, f in enumerate(factor_names)},
        "r_squared": 1.0 - ss_res / ss_tot,
        "residual_volatility": math.sqrt(sigma2),
        "factor_ic": {f: _safe_correlation(factors[f], y) for f in factor_names},
        "in_sample": True, "validated_alpha": False,
        "t_stat_assumption": "iid_residuals_uncorrected",
    }


def _safe_correlation(xs: list[float], ys: list[float]) -> float | None:
    try:
        return correlation(xs, ys)
    except ValueError:
        return None


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        average = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = average
        i = j + 1
    return ranks


def cross_sectional_factor(payload: Any) -> dict[str, Any]:
    """IC / rank-IC / quintile long-short spread for one factor snapshot."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    exposures_map = mapping(payload.get("exposures"), "exposures")
    forward_map = mapping(payload.get("forward_returns"), "forward_returns")
    if sorted(exposures_map) != sorted(forward_map):
        raise ValueError("exposures and forward_returns must cover the same assets")
    assets = sorted(exposures_map)
    if len(assets) < 10:
        raise ValueError("cross-sectional evaluation needs at least 10 assets")
    exposures = [finite(exposures_map[a], f"exposures.{a}") for a in assets]
    forward = [finite(forward_map[a], f"forward_returns.{a}") for a in assets]
    if variance(exposures) == 0.0 or variance(forward) == 0.0:
        raise ValueError("exposures and forward_returns must not be constant")
    cost_bps = finite(payload.get("transaction_cost_bps", 0.0), "transaction_cost_bps")
    if not 0.0 <= cost_bps <= 10_000.0:
        raise ValueError("transaction_cost_bps must be in [0, 10000]")
    ranked = sorted(zip(exposures, forward, assets))
    bucket = max(1, len(assets) // 5)
    bottom, top = ranked[:bucket], ranked[-bucket:]
    gross_spread = mean([r[1] for r in top]) - mean([r[1] for r in bottom])
    # Round-trip cost on both legs of the paper long-short.
    net_spread = gross_spread - 2.0 * cost_bps / 10_000.0
    return {
        "system": 20, **PAPER_ONLY,
        "assets": len(assets),
        "information_coefficient": correlation(exposures, forward),
        "rank_information_coefficient": correlation(_ranks(exposures), _ranks(forward)),
        "top_quintile_assets": [r[2] for r in top],
        "bottom_quintile_assets": [r[2] for r in bottom],
        "quintile_long_short_gross": gross_spread,
        "quintile_long_short_net_of_costs": net_spread,
        "transaction_cost_bps": cost_bps,
        "in_sample": True, "validated_alpha": False,
        "lookahead_warning": "forward_returns are caller-supplied; "
                             "point-in-time correctness is the caller's evidence",
    }


def evaluate_factor_alpha(payload: Any) -> dict[str, Any]:
    """Route a payload to regression and/or cross-sectional evaluation."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    result: dict[str, Any] = {"system": 20, **PAPER_ONLY, "validated_alpha": False}
    if payload.get("asset_returns") is not None:
        result["regression"] = factor_regression(payload)
    if payload.get("exposures") is not None:
        result["cross_sectional"] = cross_sectional_factor(payload)
    if "regression" not in result and "cross_sectional" not in result:
        raise ValueError("supply asset_returns+factor_returns and/or exposures")
    return result
