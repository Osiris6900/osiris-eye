"""Phase 10 capital-protection and institutional intelligence prototypes.

All calculations use caller-supplied data. No vendor failover, autonomous execution,
model deployment, or live order routing is performed.
"""
from __future__ import annotations

from math import isfinite
from statistics import mean, pstdev
from typing import Any


def _num(value: Any, field: str, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    try:
        result = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{field} must be a finite number") from None
    if not isfinite(result):
        raise ValueError(f"{field} must be a finite number")
    if minimum is not None and result < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    return result


def monitor_portfolio_risk(positions: list[dict[str, Any]], nav: float,
                           max_gross_leverage: float = 2.0,
                           max_name_weight: float = 0.25,
                           returns: list[float] | None = None,
                           confidence: float = 0.95) -> dict[str, Any]:
    nav = _num(nav, "nav", 0)
    if nav <= 0:
        raise ValueError("nav must be positive")
    if not isinstance(positions, list):
        raise ValueError("positions must be a list")
    confidence = _num(confidence, "confidence")
    leverage = _num(max_gross_leverage, "max_gross_leverage", 0)
    name_limit = _num(max_name_weight, "max_name_weight", 0)
    if leverage <= 0 or name_limit > 1 or not 0.5 < confidence < 1:
        raise ValueError("invalid risk limits or confidence")
    by_asset: dict[str, float] = {}
    display: dict[str, str] = {}
    gross = 0.0
    for row in positions:
        if not isinstance(row, dict) or not isinstance(row.get("asset"), str) \
                or not row["asset"].strip():
            raise ValueError("each position requires an asset")
        # "A", " A" and "a" are one name, one limit: splitting a name
        # across case variants kept each slice under the single-name
        # cap while the combined name breached it.
        asset = row["asset"].strip()
        key = asset.casefold()
        display.setdefault(key, asset)
        value = _num(row.get("market_value"), "market_value")
        by_asset[key] = by_asset.get(key, 0.0) + value
        gross += abs(value)
    if not isfinite(gross) or any(not isfinite(v) for v in by_asset.values()):
        raise ValueError("exposure overflow")
    weights = {display[k]: abs(v) / nav for k, v in by_asset.items()}
    if not isfinite(gross / nav) or any(not isfinite(v)
                                        for v in weights.values()):
        raise ValueError("exposure overflow")
    breaches = []
    if gross / nav > leverage:
        breaches.append("gross_leverage")
    if any(v > name_limit for v in weights.values()):
        breaches.append("single_name_concentration")
    var_es = None
    if returns is not None:
        if not isinstance(returns, (list, tuple)):
            raise ValueError("returns must be a list")
        sample = sorted(_num(x, "returns") for x in returns)
        if len(sample) < 20 or any(x < -1 for x in sample):
            raise ValueError("returns require at least 20 observations and must be >= -1")
        index = max(0, min(len(sample)-1, int((1-confidence)*len(sample))))
        var = max(0.0, -sample[index])
        tail = [x for x in sample if x <= sample[index]]
        var_es = {"historical_var": var, "expected_shortfall": max(0.0, -mean(tail))}
    return {"status": "breach" if breaches else "pass", "gross_exposure_nav": gross/nav,
            "asset_weights": weights, "breaches": breaches, "historical_risk": var_es,
            "greeks_included": False, "new_risk_allowed": not breaches,
            "paper_only": True, "live_trading_authorized": False}


def audit_vendor_failover(feeds: list[dict[str, Any]], max_age_seconds: float = 60,
                          conflict_tolerance_bps: float = 5) -> dict[str, Any]:
    age_limit = _num(max_age_seconds, "max_age_seconds", 0)
    tolerance = _num(conflict_tolerance_bps, "conflict_tolerance_bps", 0)
    usable = []
    issues = []
    for row in feeds:
        if not isinstance(row, dict):
            raise ValueError("each feed must be an object")
        vendor = row.get("vendor")
        if not isinstance(vendor, str) or not vendor:
            raise ValueError("vendor is required")
        age = _num(row.get("age_seconds"), "age_seconds", 0)
        price = _num(row.get("price"), "price", 0)
        authorized = row.get("authorized") is True
        healthy = row.get("healthy") is True
        if authorized and healthy and age <= age_limit and price > 0:
            usable.append({"vendor": vendor, "price": price, "age_seconds": age})
        else:
            issues.append({"vendor": vendor, "reason": "unauthorized, unhealthy, stale, or invalid"})
    conflict = False
    if len(usable) >= 2:
        mid = sorted(x["price"] for x in usable)[len(usable)//2]
        conflict = any(abs(x["price"]/mid-1)*10000 > tolerance for x in usable)
    selected = min(usable, key=lambda x: x["age_seconds"]) if usable and not conflict else None
    return {"status": "pass" if selected else "blocked", "selected_vendor": selected["vendor"] if selected else None,
            "eligible_vendors": [x["vendor"] for x in usable], "issues": issues,
            "price_conflict": conflict, "new_risk_allowed": selected is not None,
            "authorization_independently_verified": False}


def score_alpha_hypotheses(experiments: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for row in experiments:
        if not isinstance(row, dict) or not isinstance(row.get("hypothesis_id"), str):
            raise ValueError("each experiment requires hypothesis_id")
        sharpe = _num(row.get("oos_sharpe"), "oos_sharpe")
        trials = _num(row.get("trials"), "trials", 1)
        holdout = row.get("untouched_holdout") is True
        reproducible = row.get("reproducible") is True
        score = sharpe / (1 + 0.1 * max(0, trials-1))
        eligible = holdout and reproducible and row.get("walk_forward_pass") is True
        rows.append({"hypothesis_id": row["hypothesis_id"], "penalized_score": score,
                     "research_eligible": eligible})
    rows.sort(key=lambda x: x["penalized_score"], reverse=True)
    return {"ranked_hypotheses": rows, "multiple_testing_adjusted_p_values": False,
            "deployment_authorized": False}


def allocate_risk_budget(strategies: list[dict[str, Any]], total_risk_budget: float,
                         max_strategy_weight: float = 0.4) -> dict[str, Any]:
    budget = _num(total_risk_budget, "total_risk_budget", 0)
    cap = _num(max_strategy_weight, "max_strategy_weight", 0)
    if budget <= 0 or cap <= 0 or cap > 1:
        raise ValueError("budget must be positive and cap in (0,1]")
    if not isinstance(strategies, (list, tuple)):
        raise ValueError("strategies must be a list")
    rows = []
    seen = set()
    for row in strategies:
        if not isinstance(row, dict) or not isinstance(row.get("strategy"), str) \
                or not row["strategy"].strip():
            raise ValueError("each strategy requires a name")
        # "s1" and " s1" are one strategy: as two rows each took the full
        # cap, handing one strategy twice its maximum weight. A repeated
        # exact name silently overwrote the earlier allocation.
        name = row["strategy"].strip()
        # Case variants are one strategy too ("S1"/"s1" each drew the
        # full cap, as in research_lab.capital).
        if name.casefold() in seen:
            raise ValueError("duplicate strategy name")
        seen.add(name.casefold())
        score = _num(row.get("risk_adjusted_score"), "risk_adjusted_score", 0)
        rows.append((name, score))
    total = sum(x[1] for x in rows)
    if not isfinite(total):
        raise ValueError("risk scores overflow")
    if total <= 0:
        return {"allocations": [], "unallocated_budget": budget, "status": "blocked",
                "paper_only": True, "live_trading_authorized": False}
    raw = [(name, score/total) for name, score in rows]
    weights = {name: min(weight, cap) for name, weight in raw}
    used = sum(weights.values())
    return {"allocations": [{"strategy": k, "weight": v, "risk_budget": v*budget}
                            for k, v in weights.items()],
            "unallocated_budget": budget * max(0, 1-used),
            "status": "pass", "execution_enabled": False,
            "paper_only": True, "live_trading_authorized": False,
            "note": "Capped weights are not redistributed; constraints may leave budget unused"}


def audit_agent_governance(agents: list[dict[str, Any]]) -> dict[str, Any]:
    required = ("agent_id", "role", "allowed_tools", "human_approval_required",
                "risk_gate_bypass", "audit_logging")
    issues = []
    if not isinstance(agents, (list, tuple)) or not agents:
        issues.append("no agents audited")
        agents = []
    dangerous_tools = {"place_live_order", "trade_live", "export_private_key",
                       "disable_risk", "disable_risk_gate", "manage_secrets",
                       "erase_audit", "approve_release"}
    for i, agent in enumerate(agents):
        if not isinstance(agent, dict):
            issues.append(f"agent {i}: must be an object")
            continue
        missing = [k for k in required if k not in agent]
        if missing:
            issues.append(f"agent {i}: missing {','.join(missing)}")
        if agent.get("risk_gate_bypass") is not False:
            issues.append(f"agent {i}: risk-gate bypass prohibited")
        if agent.get("human_approval_required") is not True:
            issues.append(f"agent {i}: human approval must be required")
        if agent.get("audit_logging") is not True:
            issues.append(f"agent {i}: audit logging required")
        tools = agent.get("allowed_tools")
        if not isinstance(tools, list) or any(
                not isinstance(tool, str) or not tool.strip() for tool in tools):
            issues.append(f"agent {i}: allowed_tools must be a list of names")
        elif {tool.strip().lower() for tool in tools} & dangerous_tools:
            issues.append(f"agent {i}: dangerous tool in allowed_tools")
    return {"status": "pass" if not issues else "blocked", "issues": issues,
            "agents_allowed_to_bypass_risk": [], "production_security_certified": False}


def analyze_execution_quality(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """#389 TCA over caller-supplied paper fills (never live execution).

    Per trade: arrival-price slippage, optional fees and optional arrival
    bid/ask spread/impact decomposition (spread = half-spread touch cost,
    impact = residual, so spread+impact == slippage exactly). Missing fees
    or quotes are reported as unknown (None) with coverage counts, never
    zero-filled. Aggregates are reference-notional weighted; the legacy
    unweighted mean is retained but labeled as such. Instrument attribution
    is complete only when every trade names its instrument.
    """
    if not isinstance(trades, list):
        raise ValueError("trades must be a list")
    rows, seen_ids = [], set()
    for trade in trades:
        if not isinstance(trade, dict):
            raise ValueError("each trade must be an object")
        trade_id = trade.get("trade_id")
        if not isinstance(trade_id, str) or not trade_id.strip():
            raise ValueError("each trade requires a non-empty trade_id")
        trade_id = trade_id.strip()
        if trade_id in seen_ids:
            raise ValueError("duplicate trade_id")
        seen_ids.add(trade_id)
        instrument = trade.get("instrument", trade.get("symbol"))
        if instrument is not None:
            if not isinstance(instrument, str) or not instrument.strip():
                raise ValueError("instrument must be a non-empty string")
            # "AAPL" and " aapl " are one instrument; splitting them would
            # fragment the per-instrument TCA attribution (#389).
            instrument = instrument.strip().upper()
        qty = _num(trade.get("filled_quantity"), "filled_quantity", 0)
        arrival = _num(trade.get("arrival_price"), "arrival_price", 0)
        fill = _num(trade.get("average_fill_price"), "average_fill_price", 0)
        side = trade.get("side")
        if isinstance(side, str):
            side = side.lower()
        if qty <= 0 or arrival <= 0 or fill <= 0 or side not in ("buy", "sell"):
            raise ValueError("trade requires positive quantity/prices and buy or sell side")
        direction = 1 if side == "buy" else -1
        reference_notional = qty * arrival
        slippage_bps = direction * (fill / arrival - 1) * 10000
        slippage_amount = direction * (fill - arrival) * qty
        # Fees: amount and/or bps; both present must reconcile.
        fees = fee_bps = None
        if trade.get("fees") is not None:
            fees = _num(trade["fees"], "fees", 0)
        if trade.get("fee_bps") is not None:
            fee_bps = _num(trade["fee_bps"], "fee_bps", 0)
        if fees is not None and fee_bps is not None:
            implied = reference_notional * fee_bps / 10000
            if abs(fees - implied) > max(1e-9, 1e-6 * max(fees, implied)):
                raise ValueError("fees and fee_bps do not reconcile")
        elif fee_bps is not None:
            fees = reference_notional * fee_bps / 10000
        elif fees is not None:
            fee_bps = fees / reference_notional * 10000
        # Arrival quote decomposition; pair required, midpoint must match.
        spread_bps = impact_bps = None
        bid, ask = trade.get("arrival_bid"), trade.get("arrival_ask")
        if (bid is None) != (ask is None):
            raise ValueError("arrival_bid and arrival_ask must be supplied together")
        if bid is not None:
            bid = _num(bid, "arrival_bid", 0)
            ask = _num(ask, "arrival_ask", 0)
            if bid <= 0 or bid >= ask:
                raise ValueError("arrival quote crossed or locked")
            if abs((bid + ask) / 2 - arrival) > 1e-9 * arrival:
                raise ValueError("arrival_price must equal arrival quote midpoint")
            spread_bps = (ask - bid) / 2 / arrival * 10000
            impact_bps = slippage_bps - spread_bps
        if not all(isfinite(v) for v in (
                reference_notional, slippage_bps, slippage_amount,
                *(v for v in (fees, fee_bps, spread_bps, impact_bps)
                  if v is not None))):
            # Finite inputs can overflow (qty*arrival) to inf and then
            # poison every weighted aggregate with nan; fail closed.
            raise ValueError("trade economics are not finite")
        rows.append({
            "trade_id": trade_id, "instrument": instrument, "side": side,
            "filled_quantity": qty, "arrival_price": arrival,
            "average_fill_price": fill, "reference_notional": reference_notional,
            "implementation_shortfall_bps": slippage_bps,
            "slippage_amount": slippage_amount,
            "fees": fees, "fee_bps": fee_bps,
            "total_cost_amount": (slippage_amount + fees) if fees is not None else None,
            "total_cost_bps": (slippage_bps + fee_bps) if fee_bps is not None else None,
            "spread_bps": spread_bps, "impact_bps": impact_bps,
            "spread_amount": (spread_bps / 10000 * reference_notional
                              if spread_bps is not None else None),
            "impact_amount": (impact_bps / 10000 * reference_notional
                              if impact_bps is not None else None),
        })

    def _weighted(key, subset):
        total = sum(r["reference_notional"] for r in subset)
        if not subset or total <= 0 or any(r[key] is None for r in subset):
            return None
        return sum(r[key] * r["reference_notional"] for r in subset) / total

    def _bucket(subset):
        return {
            "trade_count": len(subset),
            "filled_quantity": sum(r["filled_quantity"] for r in subset),
            "reference_notional": sum(r["reference_notional"] for r in subset),
            "slippage_amount": sum(r["slippage_amount"] for r in subset),
            "weighted_implementation_shortfall_bps":
                _weighted("implementation_shortfall_bps", subset),
            "fees": (sum(r["fees"] for r in subset)
                     if subset and all(r["fees"] is not None for r in subset) else None),
            "weighted_total_cost_bps": _weighted("total_cost_bps", subset),
            "weighted_spread_bps": _weighted("spread_bps", subset),
            "weighted_impact_bps": _weighted("impact_bps", subset),
        }

    for key in ("filled_quantity", "reference_notional", "slippage_amount"):
        if not isfinite(sum(r[key] for r in rows)):
            raise ValueError("tca aggregate is not finite")
    instruments: dict[str, list] = {}
    for row in rows:
        if row["instrument"] is not None:
            instruments.setdefault(row["instrument"], []).append(row)
    fee_known = sum(1 for r in rows if r["fees"] is not None)
    quote_known = sum(1 for r in rows if r["spread_bps"] is not None)
    return {
        "status": "computed_caller_supplied_paper_fills" if rows else "unknown_no_trades",
        "trades": rows,
        "trade_count": len(rows),
        "mean_implementation_shortfall_bps":
            mean(x["implementation_shortfall_bps"] for x in rows) if rows else None,
        "mean_is_unweighted": True,
        **_bucket(rows),
        "fee_coverage_complete": bool(rows) and fee_known == len(rows),
        "missing_fee_trade_count": len(rows) - fee_known,
        "spread_impact_coverage_complete": bool(rows) and quote_known == len(rows),
        "missing_arrival_quote_trade_count": len(rows) - quote_known,
        "instrument_attribution_complete":
            bool(rows) and all(r["instrument"] is not None for r in rows),
        "instruments": {k: _bucket(v) for k, v in sorted(instruments.items())},
        "cost_convention": "positive cost is adverse; negative slippage is price improvement",
        "benchmark_market_data_independently_verified": False,
        "venue_best_execution_determined": False, "calibrated_tca": False,
        "live_execution": False, "live_trading_authorized": False,
    }

def simulate_systemic_stress(exposures: list[dict[str, Any]], shocks: dict[str, float],
                             nav: float) -> dict[str, Any]:
    nav = _num(nav, "nav", 0)
    if nav <= 0:
        raise ValueError("nav must be positive")
    if not isinstance(exposures, list) or not exposures:
        raise ValueError("exposures must be a non-empty list")
    if not isinstance(shocks, dict) or not shocks:
        raise ValueError("shocks must be a non-empty object")
    shock_map: dict[str, float] = {}
    for key, value in shocks.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("shock factors must be non-empty strings")
        factor = key.strip()
        if factor in shock_map:
            raise ValueError(f"duplicate shock factor {factor!r}")
        shock_map[factor] = _num(value, f"shock.{factor}")
    pnl = 0.0
    shocked: set[str] = set()
    for row in exposures:
        if not isinstance(row, dict) or not isinstance(row.get("factor"), str) \
                or not row["factor"].strip():
            raise ValueError("each exposure requires factor")
        factor = row["factor"].strip()
        if factor not in shock_map:
            # An unshocked exposure is missing scenario data, not a 0%
            # move: treating it as zero understated stress loss (#388).
            raise ValueError(f"no shock supplied for factor {factor!r}")
        shocked.add(factor)
        amount = _num(row.get("exposure"), "exposure")
        pnl += amount * shock_map[factor]
        if not isfinite(pnl):
            raise ValueError("scenario P&L is not finite")
    unheld = sorted(set(shock_map) - shocked)
    if unheld:
        raise ValueError(f"shocks for unexposed factors {unheld}")
    if not (isfinite(pnl / nav) and isfinite(nav + pnl)):
        raise ValueError("scenario result is not finite")
    return {"scenario_pnl": pnl, "scenario_return": pnl/nav,
            "stressed_nav": nav+pnl, "liquidation_simulated": False,
            "probability_assigned": False,
            "live_trading_authorized": False}


def evaluate_strategy_approval(evidence: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    gates = ("data_lineage_pass", "backtest_integrity_pass", "walk_forward_pass",
             "untouched_holdout_pass", "multiple_testing_review_pass",
             "risk_signoff", "paper_trading_pass", "human_approval")
    missing = [key for key in gates if evidence.get(key) is not True]
    return {"status": "eligible_for_review" if not missing else "rejected",
            "failed_gates": missing, "live_deployment_authorized": False,
            "final_authorization_requires_separate_security_and_operations_review": True}
