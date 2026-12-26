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
    # Fractional-tail ES: average exactly the worst (1-confidence)
    # probability mass, splitting the boundary observation.  Averaging
    # every loss >= VaR instead lets ties at VaR inflate the tail mass
    # (e.g. 80x0, 15x0.05, 5x0.20 at 85% gave ES 0.0875 over a 20%
    # tail where the worst-15% mean is 0.10), understating ES exactly
    # when losses cluster at the quantile.
    tail_mass = (1.0 - confidence) * len(losses_sorted)
    weighted_sum = 0.0
    remaining = tail_mass
    for loss in reversed(losses_sorted):
        if remaining <= 0.0:
            break
        take = min(1.0, remaining)
        weighted_sum += take * loss
        remaining -= take
    es = weighted_sum / tail_mass if tail_mass > 0 else var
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
    # Same fractional-tail rule as the historical estimator, in
    # weight space: exactly the worst (1-confidence) of total weight,
    # splitting the boundary observation's weight.
    tail_mass = (1.0 - confidence) * total
    weighted_sum = 0.0
    remaining = tail_mass
    for loss, weight in reversed(weighted):
        if remaining <= 0.0:
            break
        take = min(weight, remaining)
        weighted_sum += take * loss
        remaining -= take
    es = weighted_sum / tail_mass if tail_mass > 0 else var
    return var, max(es, var)


def _ewma_effective_sample_size(n: int, lam: float) -> float:
    """(sum w)^2 / sum w^2 for decay weights; ~1 when lam -> 0.

    A tiny lambda makes the EWMA tail estimate rest on effectively
    the newest observation alone, which the plain observation count
    (and its tail_reliable flag) would never reveal.
    """
    weights = [lam ** (n - 1 - i) for i in range(n)]
    total = math.fsum(weights)
    squares = math.fsum(w * w for w in weights)
    return (total * total / squares) if squares > 0 else 0.0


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


def _christoffersen(exception_flags: list[bool],
                    kupiec_lr: float | None) -> dict[str, Any]:
    """Christoffersen independence + conditional-coverage LR tests.

    Kupiec alone passes a VaR whose exceptions arrive in one cluster
    (the failure mode that matters in a crisis) as long as the total
    count is right.  LR_ind tests exception-to-exception transitions
    against a single pooled rate; LR_cc = LR_uc + LR_ind is
    chi-square(2), whose survival function is exp(-lr/2) exactly.
    With no exceptions (or no non-exceptions) independence is
    untestable and reported as None, never as a pass.
    """
    n00 = n01 = n10 = n11 = 0
    for current, nxt in zip(exception_flags, exception_flags[1:]):
        if current and nxt:
            n11 += 1
        elif current:
            n10 += 1
        elif nxt:
            n01 += 1
        else:
            n00 += 1
    counts = {"no_exception_to_no_exception": n00,
              "no_exception_to_exception": n01,
              "exception_to_no_exception": n10,
              "exception_to_exception": n11}
    if n10 + n11 == 0 or n00 + n01 == 0 or kupiec_lr is None:
        return {"transition_counts": counts,
                "independence_lr_statistic": None,
                "independence_p_value": None,
                "conditional_coverage_lr_statistic": None,
                "conditional_coverage_p_value": None,
                "independence_note": "untestable_without_both_states"}
    pi01 = n01 / (n00 + n01)
    pi11 = n11 / (n10 + n11)
    pi = (n01 + n11) / (n00 + n01 + n10 + n11)

    def term(count: int, prob: float) -> float:
        return count * math.log(prob) if count else 0.0

    ll_null = term(n00 + n10, 1 - pi) + term(n01 + n11, pi)
    ll_alt = (term(n00, 1 - pi01) + term(n01, pi01)
              + term(n10, 1 - pi11) + term(n11, pi11))
    lr_ind = max(0.0, -2.0 * (ll_null - ll_alt))
    lr_cc = kupiec_lr + lr_ind
    return {"transition_counts": counts,
            "independence_lr_statistic": lr_ind,
            "independence_p_value": math.erfc(math.sqrt(lr_ind / 2.0)),
            "conditional_coverage_lr_statistic": lr_cc,
            "conditional_coverage_p_value": math.exp(-lr_cc / 2.0),
            "independence_note": "christoffersen_markov_independence"}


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
    ewma_ess = _ewma_effective_sample_size(n, lam)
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
                              "lambda": lam,
                              "effective_sample_size": ewma_ess,
                              "effective_tail_observations": (
                                  (1.0 - confidence) * ewma_ess),
                              "tail_reliable": (
                                  (1.0 - confidence) * ewma_ess >= 5)},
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
        flags = [loss > train_var for loss in losses[half:]]
        kupiec = _kupiec(sum(flags), n - half, confidence)
        backtest[f"{confidence:.4f}"] = {
            "train_var": train_var,
            **kupiec,
            **_christoffersen(flags, kupiec["lr_statistic"]),
            # The backtest is always 1-period; when the caller asked
            # for a longer horizon it does not validate that horizon.
            "backtest_horizon_days": 1,
            "backtest_matches_requested_horizon": horizon == 1,
        }

    top = confidences[-1]
    standalone = {}
    for a in assets:
        # Signed position: a short's standalone loss is the asset's
        # upside.  Using the long-side VaR for a short (the old code)
        # reported 0 standalone risk for a short into a jump-prone
        # asset and a diversification benefit of minus the whole
        # portfolio VaR.
        sign = 1.0 if weights[a] > 0 else (-1.0 if weights[a] < 0 else 0.0)
        asset_losses = sorted(-sign * r for r in history[a])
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
            "standalone_historical_var_by_asset": {
                a: standalone[a] * sqrt_h for a in assets},
            "standalone_basis": "signed_position_long_or_short",
        },
        "loss_convention": "positive_number_is_a_loss_fraction",
        "expected_shortfall_method": (
            "fractional_tail_worst_probability_mass"),
        "independent_signoff": False,
        "validated_forecast": False,
    }
    _require_finite_result(result)
    return result
