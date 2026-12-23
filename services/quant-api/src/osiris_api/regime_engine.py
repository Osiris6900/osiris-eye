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

from ._systems_a_common import PAPER_ONLY, integer, mean, series

_LABELS = ("calm", "trending_up", "trending_down", "high_vol", "stress")
_MAX_OBSERVATIONS = 50_000
# Brownian-bridge sup-norm asymptotic critical values.
_CUSUM_CRITICAL = {0.10: 1.224, 0.05: 1.358, 0.01: 1.628}


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _cusum(values: list[float]) -> dict[str, Any]:
    n = len(values)
    # fsum is exactly rounded on every Python version; plain sum()
    # drifts on <=3.11, which made a constant series look like it
    # had sigma ~1e-18 and a spurious change point at the last index.
    mu = math.fsum(values) / n
    variance = math.fsum((v - mu) ** 2 for v in values) / (n - 1)
    sigma = math.sqrt(variance)
    scale = max((abs(v) for v in values), default=0.0)
    if sigma <= 1e-12 * scale:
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
        "mean_before": mean(values[:split]),
        "mean_after": mean(values[split:]),
        "volatility_before": math.sqrt(
            sum((v - mean(values[:split])) ** 2
                for v in values[:split]) / max(split - 1, 1)),
        "volatility_after": math.sqrt(
            sum((v - mean(values[split:])) ** 2
                for v in values[split:]) / max(n - split - 1, 1)),
        "method": "cusum_mean_shift_scan_single_change_point",
    }


def evaluate_regime(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {"returns", "window"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    values = series(payload.get("returns"), "returns", min_len=60)
    n = len(values)
    if n > _MAX_OBSERVATIONS:
        raise ValueError(f"at most {_MAX_OBSERVATIONS} observations")
    if any(r < -1.0 for r in values):
        raise ValueError("returns has a return < -100%")
    window = integer(payload.get("window", 20), "window", minimum=5)
    if window > n // 3:
        raise ValueError("window must allow at least 3 blocks "
                         "(window <= len(returns) // 3)")

    blocks = [values[i:i + window] for i in range(0, n - window + 1, window)]
    block_stats = []
    for block in blocks:
        # fsum + relative-epsilon guard: see _cusum (constant blocks
        # must have vol exactly 0 on every Python version, else they
        # label themselves high_vol against their own epsilon p75).
        mu = math.fsum(block) / window
        vol = math.sqrt(
            math.fsum((v - mu) ** 2 for v in block) / (window - 1))
        if vol <= 1e-12 * max((abs(v) for v in block), default=0.0):
            vol = 0.0
        block_stats.append({"mean": mu, "volatility": vol,
                            "trend_t": (mu / (vol / math.sqrt(window))
                                        if vol > 0 else 0.0)})
    vols_sorted = sorted(s["volatility"] for s in block_stats)
    vol_p75 = _quantile(vols_sorted, 0.75)
    vol_median = _quantile(vols_sorted, 0.5)

    labels: list[str] = []
    for stats in block_stats:
        if vol_p75 > 0 and stats["volatility"] >= vol_p75 and stats["mean"] < 0:
            label = "stress"
        elif vol_p75 > 0 and stats["volatility"] >= vol_p75:
            label = "high_vol"
        elif stats["trend_t"] >= 1.0:
            label = "trending_up"
        elif stats["trend_t"] <= -1.0:
            label = "trending_down"
        else:
            label = "calm"
        labels.append(label)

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
    if all(transition_matrix[a] is not None for a in _LABELS):
        # Power iteration on the empirical chain.
        dist = {label: 1.0 / len(_LABELS) for label in _LABELS}
        for _ in range(10_000):
            nxt = {b: sum(dist[a] * transition_matrix[a][b]
                          for a in _LABELS) for b in _LABELS}
            delta = max(abs(nxt[b] - dist[b]) for b in _LABELS)
            dist = nxt
            if delta < 1e-12:
                break
        stationary = dist

    return {
        "system": 21, **PAPER_ONLY,
        "observations": n,
        "window": window,
        "blocks": len(blocks),
        "trailing_observations_unused": n - len(blocks) * window,
        "block_labels": labels,
        "current_regime": labels[-1],
        "regime_shares": {label: counts[label] / len(labels)
                          for label in _LABELS},
        "volatility_median_block": vol_median,
        "volatility_p75_block": vol_p75,
        "label_rule": "stress/high_vol if block vol >= series p75 "
                      "(stress when block mean < 0); else trending "
                      "if |trend t| >= 1; else calm (heuristic)",
        "transition_counts": transitions,
        "transition_matrix": transition_matrix,
        "expected_duration_blocks": expected_duration,
        "stationary_distribution": stationary,
        "cusum": _cusum(values),
        "calibrated_regime_model": False,
        "validated_forecast": False,
    }
