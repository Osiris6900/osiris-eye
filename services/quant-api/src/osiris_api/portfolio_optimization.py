"""System 13: Portfolio Construction & Optimization (dedicated module).

Mean-variance optimization over caller-supplied estimates with:
- covariance estimation from aligned return history with diagonal
  shrinkage (Ledoit-Wolf-style target, fixed caller-chosen intensity),
- box constraints per asset plus a fully-invested (sum-to-one)
  constraint, projected-gradient solver (deterministic, stdlib only),
- transaction-cost awareness: an L1 turnover penalty in the objective
  and an explicit estimated cost in basis points of portfolio value.

Honest labels: expected returns and covariance are caller estimates,
not calibrated forecasts (``estimates_calibrated`` is always False; a
caller calibration evidence reference is recorded but not verified
here, so it never flips that label). Paper-only; weights are a research
proposal, never an order.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_a_common import PAPER_ONLY, aligned_series, finite, mapping, mean, name

_MAX_ASSETS = 64
_MAX_OBSERVATIONS = 20_000
# Estimate magnitudes: unbounded mu/covariance (1e308) underflowed the
# solver step to ~0 and published the starting weights as a proposal.
_MAX_ABS_EXPECTED_RETURN = 10.0
_MAX_ABS_COVARIANCE = 10.0
_MAX_ABS_CURRENT_WEIGHT = 2.0


def _require_finite_result(value: Any, label: str) -> None:
    # Finite inputs can overflow in aggregation; publishing Infinity/NaN
    # covariance or expected return is not a research proposal.
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{label} result is not finite")
    elif isinstance(value, dict):
        for item in value.values():
            _require_finite_result(item, label)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite_result(item, label)


def estimate_covariance(returns: Any, *, shrinkage: float = 0.1) -> dict[str, Any]:
    """Sample covariance shrunk toward its diagonal."""
    data = aligned_series(returns, "returns", min_len=3)
    shrink = finite(shrinkage, "shrinkage")
    if not 0.0 <= shrink <= 1.0:
        raise ValueError("shrinkage must be in [0, 1]")
    assets = sorted(data)
    if len({a.casefold() for a in assets}) != len(assets):
        raise ValueError("returns assets must be unique ignoring case")
    if len(assets) > _MAX_ASSETS:
        raise ValueError(f"at most {_MAX_ASSETS} assets")
    for asset in assets:
        if any(r < -1.0 for r in data[asset]):
            raise ValueError(f"returns.{asset} has a return < -100%")
    n = len(next(iter(data.values())))
    if n > _MAX_OBSERVATIONS:
        raise ValueError(f"at most {_MAX_OBSERVATIONS} observations")
    means = {a: mean(data[a]) for a in assets}
    cov: dict[str, dict[str, float]] = {}
    for a in assets:
        cov[a] = {}
        for b in assets:
            sample = sum(
                (data[a][t] - means[a]) * (data[b][t] - means[b]) for t in range(n)
            ) / (n - 1)
            target = sample if a == b else 0.0
            cov[a][b] = (1.0 - shrink) * sample + shrink * target
    result = {
        "system": 13, **PAPER_ONLY,
        "assets": assets, "observations": n, "shrinkage": shrink,
        "mean_returns": means, "covariance": cov,
        "covariance_source": "caller_history_diagonal_shrinkage",
        "estimates_calibrated": False,
    }
    _require_finite_result(result, "covariance")
    return result


def _validate_covariance(raw: Any, assets: list[str]) -> list[list[float]]:
    cov_map = mapping(raw, "covariance")
    if sorted(cov_map) != assets:
        raise ValueError("covariance assets must match expected_returns assets")
    matrix: list[list[float]] = []
    for a in assets:
        row_map = mapping(cov_map[a], f"covariance.{a}")
        if sorted(row_map) != assets:
            raise ValueError("covariance must be square over the same assets")
        row = [finite(row_map[b], f"covariance.{a}.{b}") for b in assets]
        if any(abs(v) > _MAX_ABS_COVARIANCE for v in row):
            raise ValueError(f"covariance.{a} entries must be within "
                             f"[-{_MAX_ABS_COVARIANCE}, {_MAX_ABS_COVARIANCE}]")
        matrix.append(row)
    for i, a in enumerate(assets):
        if matrix[i][i] < 0:
            raise ValueError(f"covariance variance for {a} must be >= 0")
        for j in range(i + 1, len(assets)):
            if abs(matrix[i][j] - matrix[j][i]) > 1e-9 * max(1.0, abs(matrix[i][j])):
                raise ValueError("covariance must be symmetric")
    _require_psd(matrix)
    return matrix


def _require_psd(matrix: list[list[float]]) -> None:
    """Cholesky check; a non-PSD covariance fails closed."""
    n = len(matrix)
    chol = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = matrix[i][j] - sum(chol[i][k] * chol[j][k] for k in range(j))
            if i == j:
                if s < -1e-12:
                    raise ValueError("covariance must be positive semidefinite")
                chol[i][j] = math.sqrt(max(s, 0.0))
            elif chol[j][j] > 0:
                chol[i][j] = s / chol[j][j]
            elif abs(s) > 1e-12:
                raise ValueError("covariance must be positive semidefinite")


def _project_capped_simplex(values: list[float], lo: list[float],
                            hi: list[float]) -> list[float]:
    """Euclidean projection onto {lo <= w <= hi, sum(w) = 1} by bisection."""
    low_t = min(values[i] - hi[i] for i in range(len(values))) - 1.0
    high_t = max(values[i] - lo[i] for i in range(len(values))) + 1.0
    for _ in range(200):
        mid = (low_t + high_t) / 2.0
        total = sum(min(hi[i], max(lo[i], values[i] - mid)) for i in range(len(values)))
        if total > 1.0:
            low_t = mid
        else:
            high_t = mid
    mid = (low_t + high_t) / 2.0
    return [min(hi[i], max(lo[i], values[i] - mid)) for i in range(len(values))]


def optimize_portfolio(payload: Any) -> dict[str, Any]:
    """Maximize mu'w - (risk_aversion/2) w'Sigma w - cost * |w - w0|_1."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {
        "expected_returns", "covariance", "returns_history", "shrinkage",
        "risk_aversion", "transaction_cost_bps", "bounds",
        "current_weights", "calibration_evidence_ref"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    if payload.get("covariance") is not None \
            and payload.get("returns_history") is not None:
        raise ValueError(
            "supply covariance or returns_history, not both "
            "(one would be silently ignored)")
    if payload.get("covariance") is not None and "shrinkage" in payload:
        raise ValueError("shrinkage requires returns_history")
    mu_map = mapping(payload.get("expected_returns"), "expected_returns")
    assets = sorted(mu_map)
    if len({a.casefold() for a in assets}) != len(assets):
        raise ValueError(
            "expected_returns assets must be unique ignoring case")
    if len(assets) > _MAX_ASSETS:
        raise ValueError(f"at most {_MAX_ASSETS} assets")
    mu = [finite(mu_map[a], f"expected_returns.{a}") for a in assets]
    if any(abs(v) > _MAX_ABS_EXPECTED_RETURN for v in mu):
        raise ValueError("expected_returns entries must be within "
                         f"[-{_MAX_ABS_EXPECTED_RETURN}, {_MAX_ABS_EXPECTED_RETURN}]")
    if payload.get("covariance") is not None:
        cov = _validate_covariance(payload["covariance"], assets)
        cov_source = "caller_supplied"
    elif payload.get("returns_history") is not None:
        est = estimate_covariance(payload["returns_history"],
                                  shrinkage=payload.get("shrinkage", 0.1))
        if est["assets"] != assets:
            raise ValueError("returns_history assets must match expected_returns")
        cov = _validate_covariance(est["covariance"], assets)
        cov_source = est["covariance_source"]
    else:
        raise ValueError("supply covariance or returns_history")

    risk_aversion = finite(payload.get("risk_aversion", 1.0), "risk_aversion")
    if risk_aversion <= 0:
        raise ValueError("risk_aversion must be > 0")
    cost_bps = finite(payload.get("transaction_cost_bps", 0.0), "transaction_cost_bps")
    if not 0.0 <= cost_bps <= 10_000.0:
        raise ValueError("transaction_cost_bps must be in [0, 10000]")

    # Only an absent/null bounds means "no bounds". A falsy non-object
    # ([], 0, False, "") is a malformed constraint the caller supplied;
    # `or {}` silently dropped it and published an unconstrained proposal.
    bounds_raw = payload.get("bounds")
    if bounds_raw is None:
        bounds_raw = {}
    if not isinstance(bounds_raw, dict):
        raise ValueError("bounds must be an object")
    unknown_bounds = set(bounds_raw) - set(assets)
    if unknown_bounds:
        # A bound for an unheld/typo'd asset was silently dropped, so the
        # proposal could violate the constraint the caller asked for.
        raise ValueError(f"bounds has unknown assets: {sorted(unknown_bounds)}")
    lo, hi = [], []
    for a in assets:
        pair = bounds_raw.get(a, [0.0, 1.0])
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"bounds.{a} must be [min, max]")
        low = finite(pair[0], f"bounds.{a}[0]")
        high = finite(pair[1], f"bounds.{a}[1]")
        if low > high or low < -1.0 or high > 2.0:
            raise ValueError(f"bounds.{a} must satisfy -1 <= min <= max <= 2")
        lo.append(low)
        hi.append(high)
    if sum(lo) > 1.0 + 1e-12 or sum(hi) < 1.0 - 1e-12:
        raise ValueError("bounds are infeasible for a fully-invested portfolio")

    # Same rule as bounds: a falsy non-object current_weights must not be
    # silently read as "holding nothing", understating turnover/cost.
    current_raw = payload.get("current_weights")
    if current_raw is None:
        current_raw = {}
    if not isinstance(current_raw, dict):
        raise ValueError("current_weights must be an object")
    unknown = set(current_raw) - set(assets)
    if unknown:
        raise ValueError(f"current_weights has unknown assets: {sorted(unknown)}")
    w0 = [finite(current_raw.get(a, 0.0), f"current_weights.{a}") for a in assets]
    if any(abs(v) > _MAX_ABS_CURRENT_WEIGHT for v in w0):
        raise ValueError("current_weights entries must be within "
                         f"[-{_MAX_ABS_CURRENT_WEIGHT}, {_MAX_ABS_CURRENT_WEIGHT}]")

    n = len(assets)
    # Lipschitz bound for the smooth part via Gershgorin row sums.
    lipschitz = risk_aversion * max(
        sum(abs(cov[i][j]) for j in range(n)) for i in range(n)) or 1.0
    step = 1.0 / lipschitz
    cost_rate = cost_bps / 10_000.0
    w = _project_capped_simplex(w0 if any(w0) else [1.0 / n] * n, lo, hi)
    for _ in range(2000):
        grad = []
        for i in range(n):
            marginal_var = sum(cov[i][j] * w[j] for j in range(n))
            sign = 1.0 if w[i] > w0[i] else (-1.0 if w[i] < w0[i] else 0.0)
            grad.append(mu[i] - risk_aversion * marginal_var - cost_rate * sign)
        nxt = _project_capped_simplex([w[i] + step * grad[i] for i in range(n)], lo, hi)
        delta = max(abs(nxt[i] - w[i]) for i in range(n))
        w = nxt
        if delta < 1e-12:
            break

    variance = sum(w[i] * cov[i][j] * w[j] for i in range(n) for j in range(n))
    turnover = sum(abs(w[i] - w0[i]) for i in range(n))
    evidence = payload.get("calibration_evidence_ref")
    # A bare caller-supplied reference string is recorded, never verified
    # here, so it cannot launder estimates into "calibrated" (the TCA
    # module applies the same rule to its evidence).
    evidence_ref = None if evidence is None else name(
        evidence, "calibration_evidence_ref")
    result = {
        "system": 13, **PAPER_ONLY,
        "weights": {a: w[i] for i, a in enumerate(assets)},
        "expected_return": sum(mu[i] * w[i] for i in range(n)),
        "portfolio_volatility": math.sqrt(max(variance, 0.0)),
        "turnover": turnover,
        "estimated_transaction_cost_bps": turnover * cost_bps,
        "risk_aversion": risk_aversion,
        "covariance_source": cov_source,
        "constraints_satisfied": (
            abs(sum(w) - 1.0) < 1e-9
            and all(lo[i] - 1e-12 <= w[i] <= hi[i] + 1e-12 for i in range(n))),
        "estimates_calibrated": False,
        "calibration_evidence_ref": evidence_ref,
        "calibration_evidence_independently_verified": False,
        "proposal_only": True,
    }
    _require_finite_result(result, "portfolio optimization")
    if not result["constraints_satisfied"]:
        # Solver overflow (e.g. 1e308 expected returns) produced weights
        # summing to 0; an infeasible proposal must fail closed, not be
        # published with a flag a consumer may not check.
        raise ValueError("portfolio optimization did not satisfy constraints")
    return result
