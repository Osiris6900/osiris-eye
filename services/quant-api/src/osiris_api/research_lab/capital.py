"""#382 Capital allocation controls — paper-only budgets, hard caps.

The per-strategy cap is a ceiling on the allocated weight, full stop:
allocations are ``min(risk_share, max_weight) * total_budget`` and are
never renormalized back up (renormalizing 0.6/0.4 at a 0.4 cap used to
hand each strategy 50% of budget). Unallocated budget stays unallocated.
"""
import math
from decimal import ROUND_FLOOR, Decimal, localcontext
from typing import Dict, List


def _clean_id(value) -> bool:
    return (isinstance(value, str) and bool(value.strip())
            and len(value.strip()) <= 256
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def _finite(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # huge int is invalid input, never a crash
        return False


def risk_budget(strategies: List[Dict], total_budget: float,
                max_weight: float = 0.4) -> Dict:
    if not _finite(total_budget) or total_budget <= 0:
        raise ValueError("total_budget must be positive and finite")
    if not _finite(max_weight) or not 0 < max_weight <= 1:
        raise ValueError("max_weight must be in (0, 1]")
    if not isinstance(strategies, (list, tuple)) or not strategies:
        raise ValueError("strategies required")
    if len(strategies) > 10_000:
        raise ValueError("strategies exceeds 10000 entries")
    weights: Dict[str, float] = {}
    capped = False
    for strategy in strategies:
        if not isinstance(strategy, dict):
            raise ValueError("strategy must be an object")
        sid = strategy.get("id")
        if not _clean_id(sid):
            raise ValueError("strategy id required")
        sid = sid.strip()  # "s1" and " s1" are one strategy, one cap
        if any(sid.casefold() == known.casefold() for known in weights):
            # "S1" and "s1" are likewise one strategy: case variants
            # each drew a full capped allocation, doubling the cap.
            raise ValueError("duplicate strategy id")
        if "risk_share" not in strategy:
            raise ValueError("risk_share required for every strategy")
        share = strategy["risk_share"]
        if not _finite(share) or share < 0:
            raise ValueError("risk_share must be finite and >= 0")
        if share > max_weight:
            capped = True
        weights[sid] = min(float(share), float(max_weight))
    if sum(float(s["risk_share"]) for s in strategies) > 1.0 + 1e-9:
        raise ValueError("risk_shares exceed 1.0")
    # Floor to whole cents: round-half-up handed 200 strategies at a 0.5%
    # share of a 1.00 budget 0.01 each -- 2.00 allocated against 1.00, and
    # could lift a single allocation above its capped weight. A budget
    # control must never allocate more than the cap or the total.
    cent = Decimal("0.01")
    # Default Decimal context (28 digits) raised InvalidOperation for
    # budgets >= ~1e26 when quantizing to cents; size precision to the
    # budget so large-but-finite paper budgets floor instead of crashing.
    with localcontext() as ctx:
        ctx.prec = 400
        allocations = {
            k: float((Decimal(str(v)) * Decimal(str(total_budget)))
                     .quantize(cent, rounding=ROUND_FLOOR))
            for k, v in weights.items()}
        allocated = float(sum(Decimal(str(v)) for v in allocations.values()))
        unallocated = float(
            (Decimal(str(total_budget)) - Decimal(str(allocated)))
            .quantize(cent, rounding=ROUND_FLOOR))
    return {"allocations": allocations, "weights": weights,
            "allocated": allocated,
            "unallocated": unallocated,
            "capped": capped, "paper_only": True,
            "live_execution": False, "research_primitive": True,
            "live_trading_authorized": False}


def aggregate_exposure(positions: Dict[str, float],
                       aggregate_limit: float) -> Dict:
    """Gross (sum of absolute) paper exposure against an aggregate cap."""
    if not isinstance(positions, dict) or not positions \
            or len(positions) > 10_000 \
            or not _finite(aggregate_limit) \
            or aggregate_limit < 0 \
            or any(not _clean_id(k) for k in positions) \
            or any(not _finite(v) for v in positions.values()):
        return {"within_limit": False, "reason": "invalid_input",
                "fail_closed": True, "paper_only": True,
                "live_execution": False, "live_trading_authorized": False}
    if len({k.strip().casefold() for k in positions}) != len(positions):
        # "A", " A " and "a" are one position; counting variants as
        # separate names would invent exposure (or, netted elsewhere,
        # hide it). Refuse the book.
        return {"within_limit": False, "reason": "invalid_input",
                "fail_closed": True, "paper_only": True,
                "live_execution": False, "live_trading_authorized": False}
    gross = sum(abs(float(v)) for v in positions.values())
    if not math.isfinite(gross):
        # Overflowed gross is a breach, but inf is not a publishable total.
        return {"within_limit": False, "gross_exposure": None,
                "aggregate_limit": float(aggregate_limit),
                "reason": "aggregate_limit_breached",
                "fail_closed": True, "paper_only": True,
                "live_execution": False, "live_trading_authorized": False}
    within = gross <= aggregate_limit
    return {"within_limit": within, "gross_exposure": gross,
            "aggregate_limit": float(aggregate_limit),
            "reason": "ok" if within else "aggregate_limit_breached",
            "fail_closed": not within, "paper_only": True,
            "live_execution": False, "live_trading_authorized": False}


def drawdown_guard(equity: float, peak_equity: float,
                   max_drawdown_fraction: float) -> Dict:
    """Deterministic drawdown stop. Invalid input halts (fail-closed)."""
    if not all(_finite(v) for v in
               (equity, peak_equity, max_drawdown_fraction)) \
            or peak_equity <= 0 or equity < 0 \
            or not 0 < max_drawdown_fraction <= 1:
        return {"halt": True, "reason": "invalid_input",
                "fail_closed": True, "paper_only": True,
                "live_execution": False, "live_trading_authorized": False}
    drawdown = max(0.0, (peak_equity - equity) / peak_equity)
    halt = drawdown >= max_drawdown_fraction
    return {"halt": halt, "drawdown_fraction": drawdown,
            "reason": "drawdown_stop" if halt else "within_limit",
            "fail_closed": halt, "paper_only": True,
            "live_execution": False, "live_trading_authorized": False}
