"""System 2 (AI Signals) deepening — probability calibration diagnostics.

A signal that says "70% up" should be right about 70% of the time.
Nothing in the repo measured that.  This module scores caller-supplied
forecast probabilities against realised binary outcomes:

* Brier score and log loss (proper scoring rules);
* reliability bins (mean forecast vs observed frequency per bin),
  expected / maximum calibration error (ECE / MCE);
* Brier skill versus the climatology (base-rate) forecast, so a model
  that merely echoes the base rate scores zero skill.

Honest limits: thresholds below are uncalibrated heuristics, the sample
is caller-supplied (selection bias in what gets scored is the caller's
to disclose), and a calibrated signal is not a validated edge.
``validated_edge`` is always False; paper/research only.
"""
import math
from typing import Dict, List

MAX_OBSERVATIONS = 100_000
_EPS = 1e-15


def _probability(value, index):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"probabilities[{index}] must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"probabilities[{index}] must be finite") from None
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"probabilities[{index}] must be in [0, 1]")
    return number


def _outcome(value, index):
    # Exact int/float only: complex(1, 0) == 1 would pass a membership test
    # and then crash int() with TypeError instead of failing closed with
    # the documented ValueError. Decimal/Fraction/str are likewise rejected
    # rather than silently coerced.
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or value not in (0, 1, 0.0, 1.0):
        raise ValueError(f"outcomes[{index}] must be 0 or 1")
    return int(value)


def evaluate_calibration(probabilities, outcomes, *, bins=10) -> Dict:
    """Score forecast probabilities against binary outcomes.

    Returns proper scores, reliability bins and a conservative verdict.
    Raises ValueError on malformed input (fail-closed, never coerced).
    """
    if isinstance(bins, bool) or not isinstance(bins, int) \
            or not 2 <= bins <= 20:
        raise ValueError("bins must be an integer in [2, 20]")
    if not isinstance(probabilities, (list, tuple)) \
            or not isinstance(outcomes, (list, tuple)):
        raise ValueError("probabilities and outcomes must be sequences")
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes length mismatch")
    n = len(probabilities)
    if n == 0 or n > MAX_OBSERVATIONS:
        raise ValueError(
            f"need 1..{MAX_OBSERVATIONS} observations, got {n}")
    probs = [_probability(p, i) for i, p in enumerate(probabilities)]
    outs = [_outcome(o, i) for i, o in enumerate(outcomes)]

    base_rate = sum(outs) / n
    brier = sum((p - o) ** 2 for p, o in zip(probs, outs)) / n
    climatology = sum((base_rate - o) ** 2 for o in outs) / n
    log_loss = -sum(
        o * math.log(min(max(p, _EPS), 1.0 - _EPS))
        + (1 - o) * math.log(min(max(1.0 - p, _EPS), 1.0 - _EPS))
        for p, o in zip(probs, outs)) / n

    buckets: List[Dict] = []
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        members = [(p, o) for p, o in zip(probs, outs)
                   if lo <= p < hi or (b == bins - 1 and p == 1.0)]
        if members:
            mean_p = sum(p for p, _ in members) / len(members)
            freq = sum(o for _, o in members) / len(members)
            gap = abs(mean_p - freq)
        else:
            mean_p = freq = gap = None
        buckets.append({
            "bin_lo": lo, "bin_hi": hi, "count": len(members),
            "mean_forecast": mean_p, "observed_frequency": freq,
            "gap": gap,
        })
    populated = [b for b in buckets if b["count"]]
    ece = sum(b["count"] / n * b["gap"] for b in populated)
    mce = max(b["gap"] for b in populated)

    if n < 30:
        verdict = "insufficient_data"
    elif ece > 0.10:
        verdict = "miscalibrated"
    elif ece > 0.05:
        verdict = "watch"
    else:
        verdict = "calibrated_within_tolerance"
    return {
        "n": n,
        "base_rate": base_rate,
        "brier_score": brier,
        "climatology_brier_score": climatology,
        # 1 = perfect, 0 = no better than always forecasting base rate,
        # negative = worse than climatology.  Undefined (None) when the
        # outcome never varies, rather than a fabricated number.
        "brier_skill_score": (1.0 - brier / climatology
                              if climatology > 0 else None),
        "log_loss": log_loss,
        "expected_calibration_error": ece,
        "maximum_calibration_error": mce,
        "reliability_bins": buckets,
        "verdict": verdict,
        "thresholds_calibrated": False,
        "validated_edge": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
