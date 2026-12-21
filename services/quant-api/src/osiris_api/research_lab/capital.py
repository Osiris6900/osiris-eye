"""#382 Capital allocation controls — paper-only budgets, hard caps.

The per-strategy cap is a ceiling on the allocated weight, full stop:
allocations are ``min(risk_share, max_weight) * total_budget`` and are
never renormalized back up (renormalizing 0.6/0.4 at a 0.4 cap used to
hand each strategy 50% of budget). Unallocated budget stays unallocated.
"""
import math
from typing import Dict, List


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def risk_budget(strategies: List[Dict], total_budget: float,
                max_weight: float = 0.4) -> Dict:
    if not _finite(total_budget) or total_budget <= 0:
        raise ValueError("total_budget must be positive and finite")
    if not _finite(max_weight) or not 0 < max_weight <= 1:
        raise ValueError("max_weight must be in (0, 1]")
    if not isinstance(strategies, (list, tuple)) or not strategies:
        raise ValueError("strategies required")
    weights: Dict[str, float] = {}
    capped = False
    for strategy in strategies:
        if not isinstance(strategy, dict):
            raise ValueError("strategy must be an object")
        sid = strategy.get("id")
        if not isinstance(sid, str) or not sid.strip():
            raise ValueError("strategy id required")
        sid = sid.strip()  # "s1" and " s1" are one strategy, one cap
        if sid in weights:
            raise ValueError("duplicate strategy id")
        share = strategy.get("risk_share", 0.0)
        if not _finite(share) or share < 0:
            raise ValueError("risk_share must be finite and >= 0")
        if share > max_weight:
            capped = True
        weights[sid] = min(float(share), float(max_weight))
    if sum(s.get("risk_share", 0.0) for s in strategies) > 1.0 + 1e-9:
        raise ValueError("risk_shares exceed 1.0")
    allocations = {k: round(v * total_budget, 2) for k, v in weights.items()}
    allocated = round(sum(allocations.values()), 2)
    return {"allocations": allocations, "weights": weights,
            "allocated": allocated,
            "unallocated": round(total_budget - allocated, 2),
            "capped": capped, "paper_only": True,
            "live_execution": False, "research_primitive": True,
            "live_trading_authorized": False}


def aggregate_exposure(positions: Dict[str, float],
                       aggregate_limit: float) -> Dict:
    """Gross (sum of absolute) paper exposure against an aggregate cap."""
    if not isinstance(positions, dict) or not _finite(aggregate_limit) \
            or aggregate_limit < 0 \
            or any(not _finite(v) for v in positions.values()):
        return {"within_limit": False, "reason": "invalid_input",
                "fail_closed": True, "paper_only": True,
                "live_execution": False, "live_trading_authorized": False}
    gross = sum(abs(float(v)) for v in positions.values())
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
