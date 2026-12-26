"""System 21: Regime & Change-Point Engine (dedicated module).

Replaces the two-window heuristic in ``advanced_systems`` with:

- a CUSUM change-point scan over the whole supplied return series
  (standardized cumulative deviations; the argmax is the single
  most likely mean-shift point, with an asymptotic Brownian-bridge
  significance approximation, labelled as such);
- non-overlapping block regime labels (calm / trending_up /
  trending_down / high_vol / stress) from block volatility relative
  to the supplied series' own volatility distribution and a trend
  t-statistic -- heuristic thresholds, stated in the result;
- the empirical Markov transition matrix between block labels,
  expected regime durations, and the stationary distribution when
  every label was observed with an outgoing transition.

Honesty limits: labels are descriptive of the supplied history,
not a calibrated regime model; ``calibrated_regime_model`` and
``validated_forecast`` are always False, so the system stays
partial in the 70-system registry.  Paper-only.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_a_common import PAPER_ONLY, integer, series

_LABELS = ("calm", "trending_up", "trending_down", "high_vol", "stress")
_MAX_OBSERVATIONS = 50_000
# Brownian-bridge sup-norm asymptotic critical values.
_CUSUM_CRITICAL = {0.10: 1.224, 0.05: 1.358, 0.01: 1.628}


def _mean(values: list[float]) -> float:
    # math.fsum is exactly rounded on every Python version.  The
    # built-in sum() gained compensated (Neumaier) summation only in
    # 3.12, so on 3.11 sum([0.001] * 90) / 90 != 0.001 and a constant
    # series acquired a spurious ~1e-18 sigma, a fake CUSUM change
    # point, and high_vol block labels.  fsum keeps the constant
    # series exactly constant everywhere.
    return math.fsum(values) / len(values)


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _cusum(values: list[float]) -> dict[str, Any]:
    n = len(values)
    mu = _mean(values)
    variance = math.fsum((v - mu) ** 2 for v in values) / (n - 1)
    sigma = math.sqrt(variance)
    if sigma == 0.0 or min(values) == max(values):
        return {"change_point_index": None, "statistic": 0.0,
                "significant_at_5pct_asymptotic": False,
                "mean_before": mu, "mean_after": mu,
                "note": "constant_series_no_change_point"}
    cumulative = 0.0
    best_index, best_abs, best_signed = 0, -1.0, 0.0
    for i, value in enumerate(values[:-1]):
        cumulative += value - mu
        if abs(cumulative) > best_abs:
            best_index, best_abs, best_signed = i, abs(cumulative), cumulative
    # Standardized sup statistic, compared with Brownian-bridge
    # critical values (asymptotic approximation only).
    statistic = best_abs / (sigma * math.sqrt(n))
    split = best_index + 1
    return {
        "change_point_index": split,
        "statistic": statistic,
        "signed_cusum_at_change_point": best_signed,
        "critical_values_asymptotic": {
            str(level): crit for level, crit in _CUSUM_CRITICAL.items()},
        "significant_at_5pct_asymptotic": statistic > _CUSUM_CRITICAL[0.05],
        "mean_before": _mean(values[:split]),
        "mean_after": _mean(values[split:]),
        "volatility_before": math.sqrt(
            math.fsum((v - _mean(values[:split])) ** 2
                      for v in values[:split]) / max(split - 1, 1)),
        "volatility_after": math.sqrt(
            math.fsum((v - _mean(values[split:])) ** 2
                      for v in values[split:]) / max(n - split - 1, 1)),
        "method": "cusum_mean_shift_scan_single_change_point",
    }


def evaluate_regime(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {"returns", "window"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    raw_values = series(payload.get("returns"), "returns", min_len=60)
    n = len(raw_values)
    # Rescale extreme magnitudes before any squaring: a finite return
    # of 1e308 overflowed fsum((v-mu)**2) into an OverflowError crash
    # (not a fail-closed ValueError), and 1e-200-scale returns
    # underflowed to a fake constant series.  Labels, trend t and the
    # CUSUM statistic are scale-invariant; reported means/vols are
    # multiplied back by `scale` below.
    scale = max(abs(v) for v in raw_values)
    if scale == 0.0 or 1e-50 <= scale <= 1e50:
        scale = 1.0
        values = raw_values
    else:
        values = [v / scale for v in raw_values]
    if n > _MAX_OBSERVATIONS:
        raise ValueError(f"at most {_MAX_OBSERVATIONS} observations")
    if any(r < -1.0 for r in raw_values):
        raise ValueError("returns has a return < -100%")
    window = integer(payload.get("window", 20), "window", minimum=5)
    if window > n // 3:
        raise ValueError("window must allow at least 3 blocks "
                         "(window <= len(returns) // 3)")

    blocks = [values[i:i + window] for i in range(0, n - window + 1, window)]
    block_stats = []
    for block in blocks:
        mu = _mean(block)
        vol = math.sqrt(math.fsum((v - mu) ** 2 for v in block)
                        / (window - 1))
        block_stats.append({"mean": mu, "volatility": vol,
                            "trend_t": (mu / (vol / math.sqrt(window))
                                        if vol > 0 else 0.0)})
    vols_sorted = sorted(s["volatility"] for s in block_stats)
    vol_p75 = _quantile(vols_sorted, 0.75)
    vol_median = _quantile(vols_sorted, 0.5)

    def label_for(stats: dict[str, float], vol_threshold: float) -> str:
        # Strictly above p75: with >=, a series whose blocks all have
        # identical volatility labelled every block high_vol/stress
        # (vol == p75 everywhere) and never calm.
        if vol_threshold > 0 and stats["volatility"] > vol_threshold:
            return "stress" if stats["mean"] < 0 else "high_vol"
        if stats["trend_t"] >= 1.0:
            return "trending_up"
        if stats["trend_t"] <= -1.0:
            return "trending_down"
        return "calm"

    labels = [label_for(stats, vol_p75) for stats in block_stats]
    # Causal labels: block i judged against the p75 of blocks before
    # it only (needs >= 3 prior blocks, else None).  The headline
    # block_labels use the full-series p75, so a past label can change
    # when future data arrives -- descriptive, not usable live; the
    # causal series is the no-lookahead counterpart.
    causal_labels: list[str | None] = []
    for i, stats in enumerate(block_stats):
        if i < 3:
            causal_labels.append(None)
        else:
            prior_p75 = _quantile(
                sorted(s["volatility"] for s in block_stats[:i]), 0.75)
            causal_labels.append(label_for(stats, prior_p75))
    label_changes = sum(1 for a, b in zip(labels, labels[1:]) if a != b)
    runs: list[int] = []
    previous: str | None = None
    for label in labels:
        if runs and label == previous:
            runs[-1] += 1
        else:
            runs.append(1)
        previous = label

    counts = {label: labels.count(label) for label in _LABELS}
    transitions = {a: {b: 0 for b in _LABELS} for a in _LABELS}
    for current, nxt in zip(labels, labels[1:]):
        transitions[current][nxt] += 1
    transition_matrix: dict[str, Any] = {}
    expected_duration: dict[str, Any] = {}
    for a in _LABELS:
        row_total = sum(transitions[a].values())
        if row_total == 0:
            transition_matrix[a] = None  # never observed leaving: unknown
            expected_duration[a] = None
            continue
        transition_matrix[a] = {
            b: transitions[a][b] / row_total for b in _LABELS}
        stay = transition_matrix[a][a]
        expected_duration[a] = (1.0 / (1.0 - stay)) if stay < 1.0 else None

    stationary = None
    stationary_converged: bool | None = None
    stationary_iterations = 0
    if all(transition_matrix[a] is not None for a in _LABELS):
        # Power iteration on the empirical chain.  A periodic chain
        # never converges; publishing the last iterate as "the"
        # stationary distribution would be a fabricated equilibrium,
        # so non-convergence reports None plus the flag.
        dist = {label: 1.0 / len(_LABELS) for label in _LABELS}
        stationary_converged = False
        for stationary_iterations in range(1, 10_001):
            nxt = {b: math.fsum(dist[a] * transition_matrix[a][b]
                          for a in _LABELS) for b in _LABELS}
            delta = max(abs(nxt[b] - dist[b]) for b in _LABELS)
            dist = nxt
            if delta < 1e-12:
                stationary_converged = True
                break
        stationary = dist if stationary_converged else None

    cusum = _cusum(values)
    if scale != 1.0:
        for key in ("mean_before", "mean_after", "volatility_before",
                    "volatility_after", "signed_cusum_at_change_point"):
            if isinstance(cusum.get(key), float):
                cusum[key] = cusum[key] * scale

    return {
        "system": 21, **PAPER_ONLY,
        "observations": n,
        "window": window,
        "blocks": len(blocks),
        "trailing_observations_unused": n - len(blocks) * window,
        "block_labels": labels,
        "block_labels_scope": "full_series_volatility_p75_lookahead_"
                              "descriptive_only",
        "causal_block_labels": causal_labels,
        "causal_current_regime": causal_labels[-1],
        "causal_label_rule": "same rule, volatility p75 from prior "
                             "blocks only; null until 3 prior blocks",
        "current_regime": labels[-1],
        # current_regime describes the last *complete* block; up to
        # window-1 newer observations may already exist beyond it.
        "observations_after_current_block": n - len(blocks) * window,
        "label_changes": label_changes,
        "longest_label_run_blocks": max(runs) if runs else 0,
        "mean_label_run_blocks": (len(labels) / len(runs)
                                  if runs else 0.0),
        "regime_shares": {label: counts[label] / len(labels)
                          for label in _LABELS},
        "volatility_median_block": vol_median * scale,
        "volatility_p75_block": vol_p75 * scale,
        "label_rule": "stress/high_vol if block vol > series p75 "
                      "(stress when block mean < 0); else trending "
                      "if |trend t| >= 1; else calm (heuristic)",
        "transition_counts": transitions,
        "transition_matrix": transition_matrix,
        "expected_duration_blocks": expected_duration,
        "stationary_distribution": stationary,
        "stationary_converged": stationary_converged,
        "stationary_iterations": stationary_iterations,
        "cusum": cusum,
        "calibrated_regime_model": False,
        "validated_forecast": False,
    }
