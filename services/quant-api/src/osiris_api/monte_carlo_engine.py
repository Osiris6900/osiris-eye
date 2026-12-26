"""System 22: Monte Carlo & Scenario Simulation (dedicated module).

Three honestly-labelled generators over a paper horizon:

- ``block_bootstrap``: resamples contiguous blocks of caller-
  supplied returns, preserving short-horizon autocorrelation and
  fat tails present in that history (and nothing beyond it);
- ``gaussian``: iid normal returns with caller mu/sigma;
- ``student_t``: iid scaled Student-t returns (df > 2) for fat
  tails, with the scale chosen so variance equals sigma^2.

Antithetic variates are available for the parametric generators
only; requesting them for the bootstrap fails closed rather than
silently ignoring the flag.  Every run is seed-reproducible and
reports the Monte Carlo standard error of the mean, terminal
quantiles, VaR/ES of the terminal loss, ruin probability, and the
max-drawdown distribution.  A simulation is not a forecast:
``forecast_or_guarantee`` is always False and the system stays
partial in the 70-system registry.  Paper-only.
"""
from __future__ import annotations

import math
import random
from typing import Any

from ._systems_a_common import PAPER_ONLY, finite, integer, mean, series

_MAX_PATH_PERIODS = 2_000_000
_MAX_HISTORY = 100_000
# Beyond this the Student-t is indistinguishable from the gaussian mode;
# an unbounded df only feeds absurd gamma shapes into the generator.
_MAX_DEGREES_OF_FREEDOM = 10_000.0


def _require_finite_result(value: Any) -> None:
    # Huge-but-finite mu/sigma/history overflowed wealth to Infinity and
    # published NaN standard errors; that is not a simulation result.
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("monte carlo result is not finite")
    elif isinstance(value, dict):
        for item in value.values():
            _require_finite_result(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite_result(item)
_MODES = ("block_bootstrap", "gaussian", "student_t")


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def evaluate_monte_carlo(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    allowed = {"mode", "returns_history", "mu", "sigma", "degrees_of_freedom",
               "block_length", "periods", "paths", "seed", "antithetic",
               "drawdown_threshold"}
    unknown = set(payload) - allowed
    if unknown:
        # Non-string keys must refuse, not crash sorted() on mixed types.
        if all(isinstance(key, str) for key in unknown):
            raise ValueError(f"unknown fields: {sorted(unknown)}")
        raise ValueError(
            f"unknown fields: {sorted(repr(key) for key in unknown)}")
    mode = payload.get("mode", "block_bootstrap")
    if mode not in _MODES:
        raise ValueError(f"mode must be one of {_MODES}")
    periods = integer(payload.get("periods", 20), "periods", minimum=1)
    paths = integer(payload.get("paths", 2000), "paths", minimum=100)
    if periods > 252 or paths > 20_000:
        raise ValueError("periods must be <= 252 and paths <= 20000")
    if paths * periods > _MAX_PATH_PERIODS:
        raise ValueError(f"paths * periods must be <= {_MAX_PATH_PERIODS}")
    seed = integer(payload.get("seed", 7), "seed")
    if abs(seed) > 2**63 - 1:
        raise ValueError("seed must fit in a signed 64-bit integer")
    antithetic = payload.get("antithetic", False)
    if not isinstance(antithetic, bool):
        raise ValueError("antithetic must be a boolean")
    if antithetic and mode == "block_bootstrap":
        raise ValueError("antithetic variates are not defined for "
                         "block_bootstrap; use a parametric mode")
    if antithetic and paths % 2:
        raise ValueError("antithetic requires an even path count")
    threshold = finite(payload.get("drawdown_threshold", 0.20),
                       "drawdown_threshold")
    if not 0.0 < threshold < 1.0:
        raise ValueError("drawdown_threshold must be in (0, 1)")

    # Mode-irrelevant inputs must not be silently ignored: a caller who
    # supplied mu/sigma for a bootstrap (or history for a gaussian run)
    # would otherwise read results computed from other assumptions.
    irrelevant = {
        "block_bootstrap": ("mu", "sigma", "degrees_of_freedom"),
        "gaussian": ("returns_history", "block_length",
                     "degrees_of_freedom"),
        "student_t": ("returns_history", "block_length"),
    }[mode]
    supplied = [f for f in irrelevant if payload.get(f) is not None]
    if supplied:
        raise ValueError(
            f"fields not used by mode {mode}: {sorted(supplied)}")
    history: list[float] = []
    mu = sigma = df = 0.0
    block_length = 1
    if mode == "block_bootstrap":
        history = series(payload.get("returns_history"),
                         "returns_history", min_len=20,
                         max_len=_MAX_HISTORY)
        if any(r < -1.0 for r in history):
            raise ValueError("returns_history has a return < -100%")
        block_length = integer(payload.get("block_length", 5),
                               "block_length", minimum=1)
        if block_length > len(history):
            raise ValueError("block_length must not exceed history length")
    else:
        mu = finite(payload.get("mu", 0.0), "mu")
        sigma = finite(payload.get("sigma"), "sigma")
        if sigma <= 0:
            raise ValueError("sigma must be > 0")
        if mode == "student_t":
            df = finite(payload.get("degrees_of_freedom", 5.0),
                        "degrees_of_freedom")
            if df <= 2.0 or df > _MAX_DEGREES_OF_FREEDOM:
                raise ValueError("degrees_of_freedom must be > 2 "
                                 "(finite variance) and <= "
                                 f"{int(_MAX_DEGREES_OF_FREEDOM)}")

    rng = random.Random(seed)

    def parametric_returns(sign: float,
                           shocks: list[tuple[float, float]]) -> list[float]:
        out = []
        for z, chi in shocks:
            if mode == "gaussian":
                out.append(mu + sign * sigma * z)
            else:
                # t = z / sqrt(chi2/df); scale so Var = sigma^2.
                t = sign * z / math.sqrt(chi / df)
                out.append(mu + sigma * math.sqrt((df - 2.0) / df) * t)
        return out

    def bootstrap_returns() -> list[float]:
        # Circular blocks: start anywhere and wrap.  The old
        # non-circular start range [0, n-block] put the first/last
        # observations in far fewer blocks than interior ones,
        # silently down-weighting exactly the most recent data.
        out: list[float] = []
        n_hist = len(history)
        while len(out) < periods:
            start = rng.randint(0, n_hist - 1)
            out.extend(history[(start + j) % n_hist]
                       for j in range(block_length))
        return out[:periods]

    terminal: list[float] = []
    drawdowns: list[float] = []
    ruined_flags: list[float] = []
    floored_paths = 0

    def run_path(returns: list[float]) -> None:
        nonlocal floored_paths
        wealth = peak = 1.0
        max_dd = 0.0
        floored = False
        for r in returns:
            if r < -1.0:
                # Wealth is floored at 0 below; a parametric return
                # under -100% is truncated, which breaks antithetic
                # symmetry and biases the mean up.  Count it so the
                # truncation is reported, not hidden.
                floored = True
            wealth *= max(0.0, 1.0 + r)
            if wealth == 0.0:
                max_dd = 1.0
                break
            peak = max(peak, wealth)
            max_dd = max(max_dd, 1.0 - wealth / peak)
        if floored:
            floored_paths += 1
        ruined_flags.append(1.0 if wealth == 0.0 else 0.0)
        terminal.append(wealth - 1.0)
        drawdowns.append(max_dd)

    if antithetic:
        for _ in range(paths // 2):
            shocks = [(rng.gauss(0.0, 1.0),
                       rng.gammavariate(df / 2.0, 2.0)
                       if mode == "student_t" else 1.0)
                      for _ in range(periods)]
            run_path(parametric_returns(1.0, shocks))
            run_path(parametric_returns(-1.0, shocks))
    else:
        for _ in range(paths):
            if mode == "block_bootstrap":
                run_path(bootstrap_returns())
            else:
                shocks = [(rng.gauss(0.0, 1.0),
                           rng.gammavariate(df / 2.0, 2.0)
                           if mode == "student_t" else 1.0)
                          for _ in range(periods)]
                run_path(parametric_returns(1.0, shocks))

    terminal_sorted = sorted(terminal)
    losses_sorted = sorted(-r for r in terminal)
    drawdowns_sorted = sorted(drawdowns)
    mean_terminal = math.fsum(terminal) / paths
    variance = (math.fsum((r - mean_terminal) ** 2 for r in terminal)
                / (paths - 1))

    def mean_se(values: list[float]) -> float:
        """Standard error of the mean, antithetic-pair aware.

        Antithetic paths come in negatively correlated consecutive
        pairs; sqrt(var/paths) treats them as independent and
        overstates the error (one-period antithetic mean is exactly
        mu, yet the old formula reported SE > 0).  Pair means are
        independent, so their spread is the honest basis.
        """
        if antithetic:
            pair_means = [(values[i] + values[i + 1]) / 2.0
                          for i in range(0, paths, 2)]
            pair_mean = math.fsum(pair_means) / len(pair_means)
            pair_var = (math.fsum((v - pair_mean) ** 2
                                  for v in pair_means)
                        / (len(pair_means) - 1))
            return math.sqrt(pair_var / len(pair_means))
        m = math.fsum(values) / paths
        var = math.fsum((v - m) ** 2 for v in values) / (paths - 1)
        return math.sqrt(var / paths)

    def var_es(confidence: float) -> dict[str, float]:
        var = _quantile(losses_sorted, confidence)
        # Fractional tail (worst (1-confidence) mass, boundary split)
        # so ties at VaR -- e.g. a mass of ruined paths at loss 1.0 --
        # cannot inflate the ES tail beyond its stated probability.
        tail_mass = (1.0 - confidence) * paths
        weighted_sum = 0.0
        remaining = tail_mass
        for loss in reversed(losses_sorted):
            if remaining <= 0.0:
                break
            take = min(1.0, remaining)
            weighted_sum += take * loss
            remaining -= take
        es = weighted_sum / tail_mass if tail_mass > 0 else var
        return {"var": var, "expected_shortfall": max(es, var)}

    loss_flags = [1.0 if r < 0 else 0.0 for r in terminal]
    exceed_flags = [1.0 if d > threshold else 0.0 for d in drawdowns]
    warnings: list[str] = []
    if variance == 0.0:
        warnings.append("degenerate_zero_variance_terminal_return")
    if floored_paths:
        warnings.append("returns_below_minus_100pct_floored_at_ruin")
    if mode == "student_t" and df <= 4.0:
        warnings.append("student_t_df_le_4_infinite_kurtosis_"
                        "variance_estimate_unreliable")

    result = {
        "system": 22, **PAPER_ONLY,
        "mode": mode,
        "paths": paths,
        "periods": periods,
        "seed": seed,
        "antithetic": antithetic,
        "block_length": block_length if mode == "block_bootstrap" else None,
        "history_observations": (len(history)
                                 if mode == "block_bootstrap" else None),
        "bootstrap_method": ("circular_block_bootstrap"
                             if mode == "block_bootstrap" else None),
        "floored_path_fraction": floored_paths / paths,
        "simulation_warnings": warnings,
        "terminal_return": {
            "mean": mean_terminal,
            "mean_standard_error": mean_se(terminal),
            "mean_standard_error_method": (
                "antithetic_pair_means" if antithetic
                else "independent_paths"),
            "stdev": math.sqrt(variance),
            "p01": _quantile(terminal_sorted, 0.01),
            "p05": _quantile(terminal_sorted, 0.05),
            "p25": _quantile(terminal_sorted, 0.25),
            "median": _quantile(terminal_sorted, 0.50),
            "p75": _quantile(terminal_sorted, 0.75),
            "p95": _quantile(terminal_sorted, 0.95),
            "p99": _quantile(terminal_sorted, 0.99),
            "probability_of_loss": (
                sum(1 for r in terminal if r < 0) / paths),
            "probability_of_loss_standard_error": mean_se(loss_flags),
        },
        "terminal_loss_var_es": {"0.9500": var_es(0.95),
                                 "0.9900": var_es(0.99)},
        "max_drawdown": {
            "median": _quantile(drawdowns_sorted, 0.50),
            "p95": _quantile(drawdowns_sorted, 0.95),
            "p99": _quantile(drawdowns_sorted, 0.99),
            "threshold": threshold,
            "probability_exceeding_threshold": (
                sum(1 for d in drawdowns if d > threshold) / paths),
            "probability_exceeding_threshold_standard_error": (
                mean_se(exceed_flags)),
        },
        "ruin_probability": math.fsum(ruined_flags) / paths,
        "ruin_probability_standard_error": mean_se(ruined_flags),
        "assumption": {
            "block_bootstrap": "future blocks resemble supplied history",
            "gaussian": "iid_normal_returns",
            "student_t": "iid_scaled_student_t_returns",
        }[mode],
        "forecast_or_guarantee": False,
        "calibrated_to_live_market": False,
    }
    _require_finite_result(result)
    return result
