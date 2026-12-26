"""Offline out-of-sample model eligibility gate.

This predicate does not measure profitability, retain a strategy report, or
authorize execution. ``live_execution_enabled`` is always false.
"""
import math

_MAX_BPS = 1_000_000.0  # 10,000%: beyond this is malformed, not edge


def _is_time_index(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) \
        and 0 <= value <= 10**15


def _finite_bps(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        # Huge ints are malformed input (the route maps ValueError to
        # 422), not merely ineligible; never an uncaught OverflowError.
        raise ValueError("invalid_cost_or_edge") from None
    if not math.isfinite(number):
        return None
    if abs(number) > _MAX_BPS:
        raise ValueError("invalid_cost_or_edge")
    return number


def evaluate_model(
    *,
    train_end,
    test_start,
    observations,
    leakage_checks_passed,
    estimated_cost_bps,
    gross_edge_bps,
    model_approved,
):
    reasons = []
    if (
        not _is_time_index(train_end)
        or not _is_time_index(test_start)
        or train_end >= test_start
    ):
        reasons.append("invalid_temporal_split")
    if not isinstance(observations, int) or isinstance(observations, bool) \
            or observations < 100 or observations > 10**12:
        reasons.append("insufficient_oos_samples")
    if leakage_checks_passed is not True:
        reasons.append("leakage_checks_missing")
    if model_approved is not True:
        reasons.append("model_not_approved")
    cost = _finite_bps(estimated_cost_bps)
    edge = _finite_bps(gross_edge_bps)
    if cost is None or edge is None:
        reasons.append("invalid_cost_or_edge")
    elif cost < 0 or edge <= cost:
        reasons.append("no_positive_net_edge")
    return {
        "paper_research_eligible": not reasons,
        "live_execution_enabled": False,
        "reasons": reasons,
    }
