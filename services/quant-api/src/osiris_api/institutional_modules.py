"""Deterministic, research-only foundations for OSIRIS EYE capability groups.

Fail-closed (#413/#414): numeric inputs must be real numbers (bool/str are
rejected, not coerced), alternative-data provenance requires parseable
timezone-aware point-in-time timestamps with ``available_at >= event_time``
(no lookahead), and entitlements are reported unverified. Paper-only.
"""
from datetime import datetime
from math import isfinite, sqrt


def _num(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        raise ValueError("value must be a finite number")
    return float(value)


def _series_map(mapping, what):
    if not isinstance(mapping, dict) or any(not isinstance(k, str) or not k.strip() for k in mapping):
        raise ValueError(f"{what} keys must be non-empty strings")
    rows = {}
    for k, v in mapping.items():
        if not isinstance(v, (list, tuple)):
            raise ValueError(f"{what} series must be lists")
        rows[k] = [_num(x) for x in v]
    return rows


def _parse_ts(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else None


def portfolio_risk(returns_by_asset):
    if not isinstance(returns_by_asset, dict) or len(returns_by_asset) < 2:
        raise ValueError("at least two assets required")
    rows = _series_map(returns_by_asset, "asset")
    if any(len(v) < 2 or not all(isfinite(x) and x > -1 for x in v) for v in rows.values()):
        raise ValueError("asset returns must be aligned finite values greater than -100%")
    if len({len(v) for v in rows.values()}) != 1:
        raise ValueError("all asset series must have equal length")
    n = len(rows)
    portfolio = [sum(v[i] for v in rows.values()) / n for i in range(len(next(iter(rows.values()))))]
    ordered = sorted(portfolio)
    tail = ordered[:max(1, int(len(ordered) * 0.05))]
    equity = peak = 1.0
    drawdown = 0.0
    for r in portfolio:
        equity *= 1 + r
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
    return {"method": "equal_weight_diagnostic", "weights": {k: 1/n for k in rows},
            "historical_var_95": -tail[-1], "expected_shortfall_95": -sum(tail)/len(tail),
            "max_drawdown": drawdown, "observations": len(portfolio),
            "status": "research_only"}


def options_surface_audit(points):
    if not isinstance(points, (list, tuple)) or not points:
        raise ValueError("points must not be empty")
    seen, issues, ivs = set(), [], []
    for i, p in enumerate(points):
        try:
            if not isinstance(p, dict):
                raise ValueError()
            strike, dte, iv = _num(p["strike"]), _num(p["days_to_expiry"]), _num(p["implied_volatility"])
            if strike <= 0 or dte < 0 or iv <= 0:
                raise ValueError()
            key = (dte, strike)
            if key in seen:
                # A duplicate is not a second valid point: counting it
                # inflates valid_points and skews the IV range.
                issues.append({"index": i, "code": "duplicate_expiry_strike"})
                continue
            seen.add(key)
            ivs.append(iv)
        except (KeyError, TypeError, ValueError):
            issues.append({"index": i, "code": "invalid_point"})
    return {"points_checked": len(points), "valid_points": len(ivs), "issues": issues,
            "iv_min": min(ivs) if ivs else None, "iv_max": max(ivs) if ivs else None,
            "surface_arbitrage_checked": False, "status": "diagnostic_only"}


def cross_market_correlation(series):
    if not isinstance(series, dict) or len(series) < 2:
        raise ValueError("at least two market series required")
    clean = _series_map(series, "market")
    if any(len(v) < 2 or not all(isfinite(x) for x in v) for v in clean.values()) or len({len(v) for v in clean.values()}) != 1:
        raise ValueError("market series must be aligned finite values")
    names, pairs = list(clean), []
    for i, a in enumerate(names):
        for b in names[i+1:]:
            x, y = clean[a], clean[b]
            mx, my = sum(x)/len(x), sum(y)/len(y)
            dx, dy = [v-mx for v in x], [v-my for v in y]
            den = sqrt(sum(v*v for v in dx)*sum(v*v for v in dy))
            pairs.append({"left": a, "right": b, "correlation": sum(u*v for u,v in zip(dx,dy))/den if den else None})
    return {"pairs": pairs, "alignment": "caller_supplied_order", "causality_established": False}


def alternative_data_intake(events, outcome_returns):
    if not isinstance(events, (list, tuple)):
        raise ValueError("events must be a list")
    if not isinstance(outcome_returns, (list, tuple)) or len(outcome_returns) < 2:
        raise ValueError("outcome_returns must contain at least two finite values")
    [_num(x) for x in outcome_returns]
    valid, issues, seen = 0, [], set()
    for i, e in enumerate(events):
        if not isinstance(e, dict) or not isinstance(e.get("source"), str) or not e["source"].strip():
            issues.append({"index": i, "code": "missing_provenance"})
            continue
        event_time, available_at = _parse_ts(e.get("event_time")), _parse_ts(e.get("available_at"))
        if event_time is None or available_at is None:
            issues.append({"index": i, "code": "invalid_timestamp"})
            continue
        if available_at < event_time:
            # Available before it happened = lookahead; never provenance.
            issues.append({"index": i, "code": "available_before_event"})
            continue
        key = (e["source"], e["event_time"], e["available_at"])
        if key in seen:
            issues.append({"index": i, "code": "duplicate_event"})
            continue
        seen.add(key)
        valid += 1
    return {"events_received": len(events), "events_with_provenance": valid,
            "issues": issues,
            "outcome_observations": len(outcome_returns), "finding": "not_evaluated",
            "causal_inference": False, "entitlements_verified": False,
            "licensed": False, "status": "research_intake_only"}


def agent_research_proposal(objective, roles):
    allowed = {"market_data", "macro", "options", "microstructure", "portfolio_risk", "skeptic"}
    if not isinstance(objective, str) or not objective.strip() or len(objective) > 2000:
        raise ValueError("objective must contain 1-2000 characters")
    if not isinstance(roles, (list, tuple)) or not roles or any(not isinstance(role, str) or role not in allowed for role in roles):
        raise ValueError("roles must use approved research role names")
    return {"objective": objective, "assigned_roles": list(dict.fromkeys(roles)),
            "execution": "not_started", "permissions": "read_only_research",
            "human_approval_required": True, "risk_gate_bypass": False}


def command_center_snapshot(modules):
    if not isinstance(modules, (list, tuple)) or any(not isinstance(m, dict) for m in modules):
        raise ValueError("modules must be a list of objects")
    modules = list(modules)
    return {"platform": "OSIRIS EYE", "mode": "research_only", "modules": modules,
            "module_count": len(modules), "live_market_data": False,
            "broker_connected": False, "order_routing_enabled": False, "status": "scaffold"}
