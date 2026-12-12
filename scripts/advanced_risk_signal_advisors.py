"""Paper-only stress scenario and signal conflict advisory foundations.

No order execution, broker connections, automatic approvals or predictions.

``resolve_signals`` blocks opposing directions. Paper decisions that carry
provenance, confidence, horizon and expiry go through
``resolve_paper_signal_conflicts``. That helper refuses conflicts and cannot
authorize a live order.
"""
from __future__ import annotations

import math


def finite_number(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def stress_portfolio(positions: object, shocks_bps: object, max_loss: object) -> dict:
    if (not isinstance(positions, list) or not 1 <= len(positions) <= 100
            or not isinstance(shocks_bps, dict)
            or not finite_number(max_loss) or max_loss <= 0):
        return {"status": "rejected", "reason": "invalid_stress_inputs"}
    seen = set()
    losses = []
    for p in positions:
        if not isinstance(p, dict) or set(p) != {"instrument", "signed_notional"}:
            return {"status": "rejected", "reason": "invalid_position"}
        symbol = p["instrument"]
        notional = p["signed_notional"]
        if (not isinstance(symbol, str) or not symbol or symbol in seen
                or not finite_number(notional)):
            return {"status": "rejected", "reason": "invalid_position_value"}
        seen.add(symbol)
        shock = shocks_bps.get(symbol)
        if not finite_number(shock) or abs(shock) > 10000:
            return {"status": "rejected", "reason": "missing_or_invalid_shock"}
        # Scale the bounded shock first: notional * shock can overflow even
        # when the final P&L is representable.
        losses.append(-notional * (shock / 10000))
    if set(shocks_bps) != seen:
        return {"status": "rejected", "reason": "shock_instrument_mismatch"}
    try:
        loss = math.fsum(losses)
    except (OverflowError, ValueError):
        return {"status": "rejected", "reason": "nonfinite_scenario_loss"}
    if not math.isfinite(loss):
        return {"status": "rejected", "reason": "nonfinite_scenario_loss"}
    return {"status": "stress_advisory", "scenario_loss": round(loss, 6),
            "risk_budget_breached": loss > max_loss,
            "model_validated": False, "paper_only": True,
            "live_trading_authorized": False}


def resolve_signals(signals: object) -> dict:
    if not isinstance(signals, list) or not 1 <= len(signals) <= 100:
        return {"status": "rejected", "reason": "invalid_signal_count"}
    groups = {}
    seen = set()
    for signal in signals:
        if not isinstance(signal, dict) or set(signal) != {"id", "instrument", "direction"}:
            return {"status": "rejected", "reason": "invalid_signal"}
        sid, symbol, direction = (signal[k] for k in ("id", "instrument", "direction"))
        if (not isinstance(sid, str) or not sid or sid in seen
                or not isinstance(symbol, str) or not symbol
                or direction not in ("buy", "sell", "hold")):
            return {"status": "rejected", "reason": "invalid_signal_value"}
        seen.add(sid)
        groups.setdefault(symbol, set()).add(direction)
    results = {}
    for symbol, directions in sorted(groups.items()):
        actionable = directions & {"buy", "sell"}
        results[symbol] = {"decision": "conflict_blocked" if len(actionable) > 1 else
                           "hold" if not actionable else next(iter(actionable)),
                           "has_conflict": len(actionable) > 1}
    return {"status": "advisory_only", "instruments": results,
            "orders_placed": 0, "live_trading_authorized": False}


def _closed_refusal(code: str) -> dict:
    return {
        "schema": "osiris.paper-signal-conflict.v1",
        "policy_version": "paper-signal-conflict-fail-closed-v1",
        "resolution_outcome": "refused",
        "resolution": None,
        "refusal_reasons": [{"code": code}],
        "elected_strategy_ids": [],
        "live_execution_authorized": False,
        "live_execution_enabled": False,
        "orders_placed": 0,
        "paper_only": True,
    }


def _load_signal_resolver():
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    entry = str(root / "services" / "quant-api" / "src")
    if entry not in sys.path:
        sys.path.insert(0, entry)
    from osiris_api.signal_conflict_resolver import resolve_signal_conflicts

    return resolve_signal_conflicts


def _trusted_paper_decision(decision: object) -> bool:
    if not isinstance(decision, dict):
        return False
    if decision.get("live_execution_authorized") is not False:
        return False
    if decision.get("live_execution_enabled") is not False:
        return False
    if decision.get("paper_only") is not True:
        return False
    if decision.get("orders_placed") != 0:
        return False
    outcome = decision.get("resolution_outcome")
    resolution = decision.get("resolution")
    if outcome == "refused":
        return resolution is None
    if outcome == "resolved":
        return resolution in ("buy", "sell", "hold")
    return False


def resolve_paper_signal_conflicts(request: object) -> dict:
    """Offline paper decision for one instrument. Never authorizes a live order.

    The resolver may refuse a conflict, a stale book, or a weak consensus.
    A result that claims live execution is discarded and replaced with a refusal.
    """
    try:
        decision = _load_signal_resolver()(request)
    except Exception:  # noqa: BLE001 — a broken resolver refuses; it cannot place an order
        return _closed_refusal("resolver_unavailable")
    if not _trusted_paper_decision(decision):
        return _closed_refusal("live_authorization_forbidden")
    decision["live_execution_authorized"] = False
    decision["live_execution_enabled"] = False
    decision["orders_placed"] = 0
    decision["paper_only"] = True
    return decision
