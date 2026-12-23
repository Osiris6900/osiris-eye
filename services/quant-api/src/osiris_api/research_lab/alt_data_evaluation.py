"""System 24 (Alternative Data Lab) deepening — honest signal evaluation.

The watch modules collect experimental series; nothing judged whether
an alternative-data series may even be *looked at* as a predictor.
This evaluator is deliberately a gate, not a claim:

* point-in-time audit — a value available after the decision time is
  lookahead; any violation rejects the whole evaluation (fail-closed);
* coverage / missingness against the expected observation count;
* information coefficient (Spearman rank correlation between the
  series value and the subsequent forward return) computed only on
  point-in-time-clean, present observations, with sign hit-rate;
* staleness (decision time minus available time) summary.

Honest limits: caller-supplied records, in-sample IC, no transaction
costs, no multiple-testing correction across series (see
discovery_multiple_testing).  ``predictive_value_proven`` is always
False.  Paper/research only.
"""
import math
import statistics
from datetime import datetime, timezone
from typing import Dict, List, Optional

MAX_RECORDS = 100_000
MIN_CLEAN_FOR_IC = 20


def _parse(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _ranks(values: List[float]) -> List[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) \
                and values[order[j + 1]] == values[order[i]]:
            j += 1
        average = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = average
        i = j + 1
    return ranks


def _correlation(xs: List[float], ys: List[float]) -> Optional[float]:
    if len(xs) < 2:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) \
        / math.sqrt(sxx * syy)


def evaluate_alt_series(records, *, expected_observations=None) -> Dict:
    """Audit + score one alternative-data series.

    records: [{"available_at", "decision_at", "value"|None,
               "forward_return"}, ...] with timezone-aware timestamps.
    Malformed records are violations, never silently skipped.
    """
    if not isinstance(records, (list, tuple)) or not records:
        raise ValueError("records must be a non-empty sequence")
    if len(records) > MAX_RECORDS:
        raise ValueError(f"at most {MAX_RECORDS} records")
    if expected_observations is not None and (
            isinstance(expected_observations, bool)
            or not isinstance(expected_observations, int)
            or not len(records) <= expected_observations
            <= 10 * MAX_RECORDS):
        raise ValueError(
            "expected_observations must be an integer in"
            f" [len(records), {10 * MAX_RECORDS}]")

    violations: List[str] = []
    clean_values: List[float] = []
    clean_returns: List[float] = []
    ages_hours: List[float] = []
    missing = 0
    for i, record in enumerate(records):
        if not isinstance(record, dict) or set(record) != {
                "available_at", "decision_at", "value",
                "forward_return"}:
            violations.append(
                f"record {i} must have exactly available_at/"
                "decision_at/value/forward_return")
            continue
        available = _parse(record.get("available_at"))
        decision = _parse(record.get("decision_at"))
        if available is None or decision is None:
            violations.append(
                f"record {i} needs timezone-aware available_at/"
                "decision_at")
            continue
        if available > decision:
            violations.append(
                f"record {i} available after decision (lookahead)")
            continue
        forward = _finite(record.get("forward_return"))
        if forward is None:
            violations.append(f"record {i} forward_return must be finite")
            continue
        if record.get("value") is None:
            missing += 1
            continue
        value = _finite(record.get("value"))
        if value is None:
            violations.append(f"record {i} value must be finite or null")
            continue
        clean_values.append(value)
        clean_returns.append(forward)
        ages_hours.append((decision - available).total_seconds() / 3600.0)

    n_clean = len(clean_values)
    ic = hit_rate = None
    if n_clean >= MIN_CLEAN_FOR_IC:
        ic = _correlation(_ranks(clean_values), _ranks(clean_returns))
        directional = [(v, r) for v, r in zip(clean_values, clean_returns)
                       if v != 0 and r != 0]
        if directional:
            hit_rate = sum(1 for v, r in directional
                           if (v > 0) == (r > 0)) / len(directional)

    if ic is not None and not math.isfinite(ic):
        ic = None  # overflowed correlation is degenerate, never NaN out
    if violations:
        verdict = "rejected_violations"
    elif n_clean < MIN_CLEAN_FOR_IC:
        verdict = "insufficient_clean_data"
    elif ic is None:
        verdict = "degenerate_series"
    else:
        verdict = "evaluated_in_sample_only"
    return {
        "records": len(records),
        "clean_observations": n_clean,
        "missing_values": missing,
        "coverage": (len(records) / expected_observations
                     if expected_observations else None),
        "violations": violations,
        "information_coefficient_spearman": ic,
        "sign_hit_rate": hit_rate,
        "median_age_hours": (statistics.median(ages_hours)
                             if ages_hours else None),
        "max_age_hours": max(ages_hours) if ages_hours else None,
        "verdict": verdict,
        "predictive_value_proven": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
