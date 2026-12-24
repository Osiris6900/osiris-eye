"""System 14: Portfolio Risk (VaR/ES) dedicated engine.

Three estimators over caller-supplied aligned return history, all in
loss-positive convention (a VaR of 0.03 means a 3% loss):

- historical: empirical quantile / tail mean of the weighted
  portfolio return series (no distributional assumption);
- parametric normal: mean/covariance based, with Euler component
  VaR allocation that sums exactly to portfolio VaR;
- EWMA-weighted historical: exponentially decayed tail weights so
  recent observations dominate the tail estimate.

Honesty limits, labelled in every result: horizon scaling uses the
square-root-of-time rule (an iid assumption, not a fact); the
exception backtest is a split-half test *inside the supplied
series*, not independent validation; no estimator here is
independently signed off, so the system stays partial in the
70-system registry.  Paper-only: a VaR number authorizes nothing.
"""
from __future__ import annotations

import math
from statistics import NormalDist
from typing import Any

from ._systems_a_common import (
    PAPER_ONLY,
    aligned_series,
    finite,
    integer,
    mapping,
    mean,
)

_NORM = NormalDist()
_MAX_ASSETS = 64
_MAX_OBSERVATIONS = 20_000
_MAX_CONFIDENCES = 20
# Per-weight leverage cap (parity with optimizer bounds hi=2): weights
# summing to 1 at 1e6/-999999 published a VaR for absurd leverage.
_MAX_ABS_WEIGHT = 2.0


def _require_finite_result(value: Any) -> None:
    # Finite inputs can still overflow in aggregation (a 1e308 return
    # series published Infinity/NaN VaR). A non-finite risk number is
    # not a publishable estimate and breaks strict JSON consumers.
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("portfolio VaR result is not finite")
    elif isinstance(value, dict):
        for item in value.values():
            _require_finite_result(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite_result(item)


def _quantile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated empirical quantile (numpy 'linear')."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _historical_var_es(losses_sorted: list[float],
                       confidence: float) -> tuple[float, float]:
    var = _quantile(losses_sorted, confidence)
    tail = [x for x in losses_sorted if x >= var]
    es = mean(tail) if tail else var
    return var, max(es, var)


def _ewma_var_es(losses: list[float], confidence: float,
                 lam: float) -> tuple[float, float]:
    """Age-weighted quantile/tail mean; newest observation weight 1."""
    n = len(losses)
    weighted = sorted(
        ((loss, lam ** (n - 1 - i)) for i, loss in enumerate(losses)),
        key=lambda pair: pair[0])
    total = sum(w for _, w in weighted)
    target = confidence * total
    cumulative = 0.0
    var = weighted[-1][0]
    for loss, weight in weighted:
        cumulative += weight
        if cumulative >= target:
            var = loss
            break
    tail = [(loss, w) for loss, w in weighted if loss >= var]
    tail_weight = sum(w for _, w in tail)
    es = (sum(loss * w for loss, w in tail) / tail_weight
          if tail_weight > 0 else var)
    return var, max(es, var)


def _kupiec(exceptions: int, observations: int,
            confidence: float) -> dict[str, Any]:
    """Kupiec unconditional-coverage LR test (chi-square, 1 dof)."""
    p = 1.0 - confidence
    n, x = observations, exceptions
    if n == 0:
        return {"exceptions": x, "observations": n,
                "expected_rate": p, "observed_rate": None,
                "lr_statistic": None, "p_value": None}
    # Log-likelihoods with 0*log(0) treated as 0.
    def term(count: int, prob: float) -> float:
        return count * math.log(prob) if count else 0.0

    ll_null = term(n - x, 1 - p) + term(x, p)
    rate = x / n
    ll_alt = term(n - x, 1 - rate) + term(x, rate) if 0 < rate < 1 else 0.0
    lr = max(0.0, -2.0 * (ll_null - ll_alt))
    # Chi-square(1) survival function is erfc(sqrt(lr/2)) exactly.
    return {"exceptions": x, "observations": n, "expected_rate": p,
            "observed_rate": rate, "lr_statistic": lr,
            "p_value": math.erfc(math.sqrt(lr / 2.0))}


def evaluate_portfolio_var(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    allowed = {"returns_history", "weights", "confidences",
               "horizon_days", "ewma_lambda", "portfolio_value"}
    unknown = set(payload) - allowed
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")

    history = aligned_series(payload.get("returns_history"),
                             "returns_history", min_len=20)
    assets = sorted(history)
    if len({a.casefold() for a in assets}) != len(assets):
        raise ValueError("returns_history assets must be unique ignoring case")
    if len(assets) > _MAX_ASSETS:
        raise ValueError(f"at most {_MAX_ASSETS} assets")
    n = len(history[assets[0]])
    if n > _MAX_OBSERVATIONS:
        raise ValueError(f"at most {_MAX_OBSERVATIONS} observations")
    for asset in assets:
        if any(r < -1.0 for r in history[asset]):
            raise ValueError(f"returns_history.{asset} has a return < -100%")

    weight_map = mapping(payload.get("weights"), "weights")
    if sorted(weight_map) != assets:
        raise ValueError("weights assets must match returns_history assets")
    weights = {a: finite(weight_map[a], f"weights.{a}") for a in assets}
    if any(abs(w) > _MAX_ABS_WEIGHT for w in weights.values()):
        raise ValueError(f"weights entries must be within "
                         f"[-{_MAX_ABS_WEIGHT}, {_MAX_ABS_WEIGHT}]")
    weight_sum = sum(weights.values())
    if abs(weight_sum - 1.0) > 1e-6:
        raise ValueError("weights must sum to 1 (shorts allowed, "
                         "gross exposure is reported separately)")

    raw_conf = payload.get("confidences", [0.95, 0.99])
    if not isinstance(raw_conf, (list, tuple)) or not raw_conf \
            or len(raw_conf) > _MAX_CONFIDENCES:
        raise ValueError(
            f"confidences must be a list of 1 to {_MAX_CONFIDENCES} values")
    confidences = sorted({finite(c, "confidences[]") for c in raw_conf})
    if any(not 0.5 < c < 0.999 for c in confidences):
        raise ValueError("each confidence must be in (0.5, 0.999)")
    # Results are keyed at 4 decimal places; two distinct confidences
    # rounding to the same key (0.95001 and 0.95004) silently overwrote
    # each other, dropping a requested risk level from the report.
    if len({f"{c:.4f}" for c in confidences}) != len(confidences):
        raise ValueError(
            "confidences must be distinct at 4 decimal places")

    horizon = integer(payload.get("horizon_days", 1), "horizon_days",
                      minimum=1)
    if horizon > 60:
        raise ValueError("horizon_days must be <= 60")
    lam = finite(payload.get("ewma_lambda", 0.94), "ewma_lambda")
    if not 0.0 < lam < 1.0:
        raise ValueError("ewma_lambda must be in (0, 1)")
    portfolio_value = payload.get("portfolio_value")
    if portfolio_value is not None:
        portfolio_value = finite(portfolio_value, "portfolio_value")
        if portfolio_value <= 0:
            raise ValueError("portfolio_value must be > 0")

    portfolio_returns = [
        sum(weights[a] * history[a][t] for a in assets) for t in range(n)]
    losses = [-r for r in portfolio_returns]
    losses_sorted = sorted(losses)
    mu = {a: mean(history[a]) for a in assets}
    mu_p = mean(portfolio_returns)
    # Sample covariance (ddof=1) for the parametric estimator.
    cov = {a: {b: sum((history[a][t] - mu[a]) * (history[b][t] - mu[b])
                       for t in range(n)) / (n - 1) for b in assets}
           for a in assets}
    sigma_w = {a: sum(cov[a][b] * weights[b] for b in assets)
               for a in assets}
    variance_p = sum(weights[a] * sigma_w[a] for a in assets)
    sigma_p = math.sqrt(max(variance_p, 0.0))

    sqrt_h = math.sqrt(horizon)
    by_confidence: dict[str, Any] = {}
    for confidence in confidences:
        z = _NORM.inv_cdf(confidence)
        hist_var, hist_es = _historical_var_es(losses_sorted, confidence)
        ewma_var, ewma_es = _ewma_var_es(losses, confidence, lam)
        # Parametric normal, horizon-scaled: drift linear, vol sqrt.
        param_var = -(mu_p * horizon - z * sigma_p * sqrt_h)
        # ES for a normal loss L ~ N(-mu, sigma): E[L | L >= VaR].
        param_es = (-mu_p * horizon
                    + sigma_p * sqrt_h
                    * _NORM.pdf(z) / (1.0 - confidence))
        entry: dict[str, Any] = {
            "confidence": confidence,
            "historical": {"var": hist_var * sqrt_h,
                           "expected_shortfall": hist_es * sqrt_h},
            "ewma_weighted": {"var": ewma_var * sqrt_h,
                              "expected_shortfall": ewma_es * sqrt_h,
                              "lambda": lam},
            "parametric_normal": {
                "var": param_var,
                "expected_shortfall": max(param_es, param_var)},
            "effective_tail_observations": (1.0 - confidence) * n,
            "tail_reliable": (1.0 - confidence) * n >= 5,
        }
        if sigma_p > 0:
            # Euler allocation: component_i = w_i * dVaR/dw_i and the
            # components sum to parametric VaR by construction.
            components = {}
            for a in assets:
                marginal = (-mu[a] * horizon
                            + z * sqrt_h * sigma_w[a] / sigma_p)
                components[a] = {
                    "marginal_var": marginal,
                    "component_var": weights[a] * marginal,
                }
            entry["component_var_parametric"] = components
            entry["component_var_sum"] = sum(
                c["component_var"] for c in components.values())
        else:
            entry["component_var_parametric"] = None
            entry["component_var_sum"] = None
        if portfolio_value is not None:
            entry["historical"]["var_amount"] = (
                entry["historical"]["var"] * portfolio_value)
            entry["historical"]["expected_shortfall_amount"] = (
                entry["historical"]["expected_shortfall"]
                * portfolio_value)
        by_confidence[f"{confidence:.4f}"] = entry

    # Split-half exception backtest: estimate historical VaR on the
    # first half, count breaches in the second half.  This is
    # out-of-sample only within the supplied series.
    half = n // 2
    train_sorted = sorted(losses[:half])
    backtest: dict[str, Any] = {}
    for confidence in confidences:
        train_var, _ = _historical_var_es(train_sorted, confidence)
        exceptions = sum(1 for loss in losses[half:] if loss > train_var)
        backtest[f"{confidence:.4f}"] = {
            "train_var": train_var,
            **_kupiec(exceptions, n - half, confidence),
        }

    top = confidences[-1]
    standalone = {}
    for a in assets:
        asset_losses = sorted(-r for r in history[a])
        standalone[a], _ = _historical_var_es(asset_losses, top)
    weighted_standalone = sum(abs(weights[a]) * standalone[a]
                              for a in assets)
    portfolio_hist_var = by_confidence[f"{top:.4f}"]["historical"]["var"]

    result = {
        "system": 14, **PAPER_ONLY,
        "assets": assets,
        "observations": n,
        "weights": weights,
        "gross_exposure": sum(abs(w) for w in weights.values()),
        "portfolio_mean_return": mu_p,
        "portfolio_volatility": sigma_p,
        "horizon_days": horizon,
        "horizon_scaling": "sqrt_of_time_iid_assumption",
        "by_confidence": by_confidence,
        "split_half_backtest": backtest,
        "backtest_scope": "split_half_within_supplied_series_not_"
                          "independent_validation",
        "diversification": {
            "confidence": top,
            "weighted_standalone_historical_var": (
                weighted_standalone * sqrt_h),
            "portfolio_historical_var": portfolio_hist_var,
            "diversification_benefit": (
                weighted_standalone * sqrt_h - portfolio_hist_var),
        },
        "loss_convention": "positive_number_is_a_loss_fraction",
        "independent_signoff": False,
        "validated_forecast": False,
    }
    _require_finite_result(result)
    return result
