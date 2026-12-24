"""Phase 3 institutional workflow foundations. Research and simulation only."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from statistics import mean, pstdev
from typing import Any


def _finite(value: Any, name: str) -> float:
    if isinstance(value, (bool, str, bytes)):
        raise ValueError(f"{name} must be finite")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be finite") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _dict_rows(value: Any, name: str) -> list:
    if not isinstance(value, (list, tuple)) or any(
            not isinstance(row, dict) for row in value):
        raise ValueError(f"{name} must be a list of objects")
    return list(value)


def connector_contract(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("connector contract must be an object")
    required = ("provider", "dataset", "timestamp", "license_status")
    # Truthy junk (provider=123, dataset=True, timestamp="junk") is not
    # provenance: identity fields must be non-empty strings and the
    # timestamp must parse timezone-aware before anything is accepted.
    missing = [key for key in required
               if not isinstance(payload.get(key), str)
               or not payload[key].strip()]
    if "timestamp" not in missing:
        try:
            stamp = datetime.fromisoformat(
                payload["timestamp"].strip().replace("Z", "+00:00"))
        except ValueError:
            stamp = None
        if stamp is None or stamp.tzinfo is None:
            missing.append("timestamp")
    licensed = payload.get("license_status") == "authorized"
    return {"accepted": not missing and licensed, "missing_fields": missing,
            "license_authorized": licensed, "entitlements_verified": False,
            "adapter_connected": False,
            "new_risk_allowed": False,
            "reason": "contract_only_no_vendor_connection"}


def market_replay(events: list[dict[str, Any]]) -> dict[str, Any]:
    events = _dict_rows(events, "events")
    parsed = []
    for index, event in enumerate(events):
        if "timestamp" not in event:
            raise ValueError("replay events require a timestamp")
        try:
            stamp = datetime.fromisoformat(
                str(event["timestamp"]).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("replay timestamps must be ISO-8601") from None
        if stamp.tzinfo is None:
            raise ValueError("replay timestamps must include timezone")
        parsed.append((stamp, index, event))
    ordered = sorted(parsed, key=lambda row: (row[0], row[1]))
    return {"event_count": len(ordered), "events": [row[2] for row in ordered],
            "chronological": True, "replay_mode": "deterministic_event_order",
            "execution_or_market_data_connection": False}


def portfolio_optimizer(volatilities: list[float], max_weight: float = 1.0) -> dict[str, Any]:
    from .portfolio_construction import MAX_ASSETS, capped_inverse_volatility_weights, finite_number

    max_weight = finite_number(max_weight, "max_weight")
    if not isinstance(volatilities, list) or not 1 <= len(volatilities) <= MAX_ASSETS or not 0 < max_weight <= 1:
        raise ValueError("volatilities required and max_weight must be in (0, 1]")
    if len(volatilities) * max_weight < 1 - 1e-12:
        raise ValueError("volatilities must be positive and cap must permit full investment")
    weights = capped_inverse_volatility_weights(volatilities, [max_weight] * len(volatilities))
    return {"weights": weights, "weight_sum": math.fsum(weights),
            "method": "capped_inverse_volatility_baseline",
            "optimality_claim": False}


def paper_order_lifecycle(order: dict[str, Any]) -> dict[str, Any]:
    qty = _finite(order.get("quantity", 0), "quantity")
    filled = _finite(order.get("filled_quantity", 0), "filled_quantity")
    if qty <= 0 or filled < 0 or filled > qty:
        raise ValueError("invalid order or fill quantity")
    status = "filled" if filled == qty else ("partially_filled" if filled else "accepted_simulation")
    return {"order_id": str(order.get("order_id", "SIM-UNASSIGNED")),
            "status": status, "remaining_quantity": qty - filled,
            "live_order": False, "broker_connected": False}


def factor_diagnostics(asset_returns: dict[str, list[float]],
                       factor_returns: dict[str, list[float]]) -> dict[str, Any]:
    results = {}
    for name, factor in factor_returns.items():
        f = [_finite(x, "factor return") for x in factor]
        if len(f) < 2 or pstdev(f) == 0:
            raise ValueError("each factor needs at least two non-constant observations")
        exposures = {}
        for asset, values in asset_returns.items():
            a = [_finite(x, "asset return") for x in values]
            if len(a) != len(f):
                raise ValueError("asset and factor series must be aligned")
            fm, am = mean(f), mean(a)
            exposures[asset] = sum((x-fm)*(y-am) for x,y in zip(f,a)) / sum((x-fm)**2 for x in f)
        results[name] = exposures
    return {"factor_exposures": results, "method": "historical_OLS_single_factor",
            "causal_interpretation": False, "point_in_time_validation": False}


def derivatives_risk(positions: list[dict[str, Any]]) -> dict[str, Any]:
    positions = _dict_rows(positions, "positions")
    totals = {key: 0.0 for key in ("delta", "gamma", "vega", "theta")}
    for p in positions:
        qty = _finite(p.get("quantity", 0), "quantity")
        multiplier = _finite(p.get("multiplier", 1), "multiplier")
        for key in totals:
            totals[key] += _finite(p.get(key, 0), key) * qty * multiplier
    return {"aggregate_greeks": totals, "position_count": len(positions),
            "valuation_model": "not_supplied", "live_options_data": False}


def event_calendar_audit(events: list[dict[str, Any]]) -> dict[str, Any]:
    events = _dict_rows(events, "events")
    if len(events) > 10000:
        raise ValueError("events must contain at most 10000 rows")
    issues = []
    seen_ids = set()
    for i, event in enumerate(events):
        for key in ("event_id", "event_time", "source", "event_type"):
            # Bool/number provenance is not provenance; an audit must
            # report it, never pass it clean or crash on it.
            if not isinstance(event.get(key), str) or not event[key].strip():
                issues.append({"index": i, "code": "missing_" + key})
        event_id = event.get("event_id")
        if isinstance(event_id, str) and event_id.strip():
            if event_id in seen_ids:
                issues.append({"index": i, "code": "duplicate_event_id"})
            seen_ids.add(event_id)
        raw_time = event.get("event_time")
        if isinstance(raw_time, str) and raw_time.strip():
            try:
                dt = datetime.fromisoformat(
                    raw_time.strip().replace("Z", "+00:00"))
            except ValueError:
                issues.append({"index": i, "code": "invalid_event_time"})
            else:
                if dt.tzinfo is None:
                    issues.append({"index": i, "code": "timezone_missing"})
    return {"event_count": len(events), "issues": issues,
            "calendar_feed_connected": False, "event_trade_recommendation": False}


def experiment_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    required = ("dataset_version", "code_version", "parameters", "seed", "as_of")
    missing = [key for key in required if key not in payload]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {"reproducible_manifest": not missing, "missing_fields": missing,
            "manifest_sha256": sha256(canonical.encode()).hexdigest(),
            "immutable_registry_write": False}


def portfolio_stress(returns: dict[str, list[float]], weights: dict[str, float],
                     shocks: dict[str, float]) -> dict[str, Any]:
    if set(weights) != set(returns):
        raise ValueError("weights and return assets must match")
    if abs(sum(weights.values()) - 1) > 1e-6:
        raise ValueError("weights must sum to one")
    contributions = {}
    for asset, series in returns.items():
        if not series:
            raise ValueError("stress return series cannot be empty")
        contributions[asset] = weights[asset] * _finite(shocks.get(asset, 0), "shock")
    return {"asset_contributions": contributions,
            "portfolio_shock_return": sum(contributions.values()),
            "scenario_type": "user_supplied_deterministic_shock",
            "probability_estimated": False}


def sre_health(services: list[dict[str, Any]]) -> dict[str, Any]:
    services = _dict_rows(services, "services")
    if not services or len(services) > 1000:
        raise ValueError("between 1 and 1000 service checks are required")
    # A nameless/blank or duplicated check must never read as healthy:
    # new_risk_allowed is earned only by identified, unique services
    # (same rule incident_assessment already enforces for components).
    names = [s.get("service") for s in services]
    if any(not isinstance(name, str) or not name.strip() for name in names):
        raise ValueError("service names must be non-empty strings")
    if len(set(names)) != len(names):
        raise ValueError("service names must be unique")
    unhealthy = [s["service"] for s in services
                 if s.get("status") != "healthy"]
    return {"healthy": not unhealthy, "unhealthy_services": unhealthy,
            "new_risk_allowed": not unhealthy, "automated_remediation": False}


def rbac_audit(grants: list[dict[str, Any]]) -> dict[str, Any]:
    privileged = {"trade_live", "approve_release", "manage_secrets", "disable_risk"}
    findings = []
    if not isinstance(grants, (list, tuple)) or not grants:
        findings.append({"principal": "unknown",
                         "privileged_permissions": [],
                         "code": "no_grants_audited"})
        grants = []
    for grant in grants:
        if not isinstance(grant, dict):
            findings.append({"principal": "unknown",
                             "privileged_permissions": [],
                             "code": "invalid_grant"})
            continue
        raw = grant.get("permissions", [])
        if isinstance(raw, (str, bytes)) or not isinstance(
                raw, (list, tuple, set, frozenset)):
            # set("trade_live") is a set of characters and matched nothing.
            findings.append({"principal": grant.get("principal", "unknown"),
                             "privileged_permissions": [],
                             "code": "invalid_permissions"})
            continue
        perms = set(raw)
        risky = sorted(perms & privileged)
        if risky:
            findings.append({"principal": grant.get("principal", "unknown"),
                             "privileged_permissions": risky})
    return {"findings": findings, "status": "review_required" if findings else "no_privileged_grants_detected",
            "policy_enforced": False, "live_trading_enabled": False}


def workflow_gate(state: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(state, dict):
        state = {}
    checks = {
        "data_quality_passed": state.get("data_quality_passed") is True,
        "walk_forward_passed": state.get("walk_forward_passed") is True,
        "untouched_oos_passed": state.get("untouched_oos_passed") is True,
        "paper_trading_passed": state.get("paper_trading_passed") is True,
        "risk_approval": state.get("risk_approval") is True,
        "human_approval": state.get("human_approval") is True,
    }
    ready = all(checks.values())
    return {"checks": checks, "research_workflow_ready_for_review": ready,
            "live_order_routing_enabled": False,
            "decision": "eligible_for_separate_governance_review" if ready else "blocked",
            "risk_gate_bypass": False}
