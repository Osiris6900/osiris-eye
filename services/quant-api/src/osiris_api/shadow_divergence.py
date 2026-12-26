"""System 31 (Shadow Trading Engine) deepening.

The existing shadow primitives simulate one non-routed fill at a time.
Nothing measured whether shadow fills are systematically optimistic or
pessimistic versus reference fills -- the bias that decides whether a
shadow track record means anything.  This module scores caller-supplied
paired records (shadow fill vs reference fill for the same intent):

* signed slippage in bps (positive = shadow worse than reference,
  side-aware so buys and sells are comparable);
* fee difference in bps of reference notional, and total cost bps;
* currency PnL divergence (positive = shadow would have done better);
* mean/median/p95 total cost, share within a caller tolerance, worst
  record, and per-symbol / per-side breakdowns.

Honest limits: the reference fills are caller-supplied and are *not*
verified to be live, paper, or anything else; a shadow book that looks
systematically better than its reference is flagged as unverified
optimism, not celebrated.  Thresholds are uncalibrated.  Nothing here
routes an order; paper/research only.
"""
from __future__ import annotations

import math
from typing import Any

SYSTEM_ID = 31
MAX_RECORDS = 100_000
_FIELDS = {"id", "symbol", "side", "qty", "shadow_price",
           "reference_price", "shadow_fee", "reference_fee", "latency_ms"}


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def _label(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > 128 or "\n" in value or "\r" in value:
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile (deterministic, no interpolation)."""
    rank = max(1, math.ceil(pct / 100.0 * len(sorted_values)))
    return sorted_values[rank - 1]


def _mean(values: list[float], name: str) -> float:
    try:
        out = math.fsum(values) / len(values)
    except OverflowError:
        raise ValueError(f"{name} overflow") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} overflow")
    return out


def _summary(costs: list[float]) -> dict[str, Any]:
    ordered = sorted(costs)
    return {
        "count": len(costs),
        "mean_total_cost_bps": _mean(costs, "mean_total_cost_bps"),
        "median_total_cost_bps": _percentile(ordered, 50),
        "p5_total_cost_bps": _percentile(ordered, 5),
        "p95_total_cost_bps": _percentile(ordered, 95),
        "min_total_cost_bps": ordered[0],
        "max_total_cost_bps": ordered[-1],
    }


def evaluate_shadow_divergence(records: Any, *,
                               tolerance_bps: Any = 5.0) -> dict[str, Any]:
    """Score paired shadow/reference fills. ValueError if malformed."""
    tolerance = _finite(tolerance_bps, "tolerance_bps")
    if not 0 <= tolerance <= 10_000:
        raise ValueError("tolerance_bps must be in [0, 10000]")
    if not isinstance(records, (list, tuple)) \
            or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError(f"records must be a list of 1..{MAX_RECORDS}")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for i, raw in enumerate(records):
        if not isinstance(raw, dict) or set(raw) != _FIELDS:
            raise ValueError(
                f"records[{i}] must have exactly {sorted(_FIELDS)}")
        record_id = _label(raw["id"], f"records[{i}].id")
        if record_id in seen_ids:
            raise ValueError(f"duplicate record id {record_id!r}")
        seen_ids.add(record_id)
        if raw["side"] not in ("buy", "sell"):
            raise ValueError(f"records[{i}].side must be buy or sell")
        qty = _finite(raw["qty"], f"records[{i}].qty")
        shadow = _finite(raw["shadow_price"],
                         f"records[{i}].shadow_price")
        reference = _finite(raw["reference_price"],
                            f"records[{i}].reference_price")
        shadow_fee = _finite(raw["shadow_fee"],
                             f"records[{i}].shadow_fee")
        reference_fee = _finite(raw["reference_fee"],
                                f"records[{i}].reference_fee")
        latency = _finite(raw["latency_ms"], f"records[{i}].latency_ms")
        if qty <= 0 or shadow <= 0 or reference <= 0:
            raise ValueError(
                f"records[{i}] qty and prices must be positive")
        if shadow_fee < 0 or reference_fee < 0:
            raise ValueError(f"records[{i}] fees must be >= 0")
        if not 0 <= latency <= 1e7:
            raise ValueError(f"records[{i}].latency_ms out of range")
        notional = qty * reference
        if not math.isfinite(notional) or notional <= 0:
            raise ValueError(f"records[{i}] notional overflow")
        # Positive slippage = shadow filled worse than reference.
        adverse = (shadow - reference) if raw["side"] == "buy" \
            else (reference - shadow)
        slippage_bps = adverse / reference * 1e4
        fee_bps = (shadow_fee - reference_fee) / notional * 1e4
        pnl_divergence = -qty * adverse - (shadow_fee - reference_fee)
        if not all(math.isfinite(v) for v in
                   (slippage_bps, fee_bps, pnl_divergence)):
            raise ValueError(f"records[{i}] divergence overflow")
        rows.append({
            "id": record_id,
            "symbol": _label(raw["symbol"], f"records[{i}].symbol"),
            "side": raw["side"],
            "slippage_bps": slippage_bps,
            "fee_diff_bps": fee_bps,
            "total_cost_bps": slippage_bps + fee_bps,
            "pnl_divergence": pnl_divergence,
            "latency_ms": latency,
        })

    costs = [r["total_cost_bps"] for r in rows]
    summary = _summary(costs)
    mean_cost = summary["mean_total_cost_bps"]
    mean_abs_cost = _mean([abs(c) for c in costs], "mean_abs_total_cost_bps")
    within_share = sum(1 for c in costs if abs(c) <= tolerance) / len(costs)
    # A near-zero mean can mask large offsetting divergences (half the
    # fills +1000 bps, half -1000 bps averaged to "within tolerance"
    # with 0% of records actually within tolerance). The verdict must
    # look at dispersion, not only the signed mean.
    if len(rows) < 10:
        verdict = "insufficient_data"
    elif mean_cost > tolerance:
        verdict = "shadow_systematically_worse"
    elif mean_cost < -tolerance:
        verdict = "shadow_systematically_better_unverified"
    elif mean_abs_cost > tolerance:
        verdict = "offsetting_divergence_masked_by_mean"
    else:
        verdict = "within_tolerance"
    worst = max(rows, key=lambda r: (r["total_cost_bps"], r["id"]))
    best = min(rows, key=lambda r: (r["total_cost_bps"], r["id"]))
    try:
        total_pnl = math.fsum(r["pnl_divergence"] for r in rows)
    except OverflowError:
        raise ValueError("total_pnl_divergence overflow") from None
    if not math.isfinite(total_pnl):
        raise ValueError("total_pnl_divergence overflow")
    latencies = sorted(r["latency_ms"] for r in rows)

    def breakdown(key: str) -> dict[str, Any]:
        groups: dict[str, list[float]] = {}
        for row in rows:
            groups.setdefault(row[key], []).append(row["total_cost_bps"])
        return {name: _summary(groups[name]) for name in sorted(groups)}

    return {
        "system": SYSTEM_ID,
        "primitive": "shadow_divergence",
        "records": len(rows),
        **summary,
        "mean_abs_total_cost_bps": mean_abs_cost,
        "mean_slippage_bps": _mean(
            [r["slippage_bps"] for r in rows], "mean_slippage_bps"),
        "mean_fee_diff_bps": _mean(
            [r["fee_diff_bps"] for r in rows], "mean_fee_diff_bps"),
        "total_pnl_divergence": total_pnl,
        "within_tolerance_share": within_share,
        "shadow_better_share": sum(1 for c in costs if c < 0) / len(costs),
        "shadow_worse_share": sum(1 for c in costs if c > 0) / len(costs),
        "tolerance_bps": tolerance,
        "worst_record": {"id": worst["id"], "symbol": worst["symbol"],
                         "side": worst["side"],
                         "total_cost_bps": worst["total_cost_bps"]},
        # The optimistic tail matters as much as the worst record: a
        # shadow book flattering itself shows up here first.
        "best_record": {"id": best["id"], "symbol": best["symbol"],
                        "side": best["side"],
                        "total_cost_bps": best["total_cost_bps"]},
        "by_symbol": breakdown("symbol"),
        "by_side": breakdown("side"),
        "latency_ms": {
            "mean": _mean(latencies, "latency_mean"),
            "p95": _percentile(latencies, 95),
            "max": latencies[-1],
        },
        "verdict": verdict,
        "thresholds_calibrated": False,
        "fill_realism_calibrated": False,
        "reference_fills_verified_live": False,
        "routed": False,
        "paper_only": True,
        "live_execution": False,
        "live_trading_authorized": False,
    }
