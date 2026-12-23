"""RBAC-gated evaluation routes for systems 13/15/20/26/28/29/30
plus previously test-only pure gates (feed quality, model release,
receipt replay, operator health, paper convergence, point-in-time
provenance) wired by the full-repo unwired-module scan.

Mounted under ``/api/v1/intelligence/systems-a/`` so the shared-token
middleware exemption and control-plane role gate apply exactly as for
the systems-status dashboard: ``research-read`` is required, a
``viewer`` token gets 403 (before any payload validation, since the
auth dependency runs before the handler), anonymous 401, unconfigured
RBAC 503. All evaluations are over caller-supplied snapshots and are
paper/research only; nothing routes an order or deploys a model.
"""
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from .advanced_intelligence import require_research_read
from .experiment_registry_durable import evaluate_experiment_registry
from .factor_alpha_research import evaluate_factor_alpha
from .feature_store_online import evaluate_feature_store
from .feed_quality_gate import FeedObservation, validate_observation
from .model_drift_monitor import evaluate_drift
from .model_release_gate import evaluate_model
from .operator_health_gate import project_health
from .paper_convergence import classify_audit_replay
from .point_in_time_provenance import admit_point_in_time_batch
from .portfolio_optimization import optimize_portfolio
from .receipt_replay_gate import check_receipt
from .research_agent_runtime import run_research_plan
from .stress_testing import stress_portfolio

router = APIRouter(prefix="/api/v1/intelligence/systems-a",
                   tags=["Systems A research evaluations"])


def _evaluate(fn: Callable[[Any], dict], payload: Any, actor: dict) -> JSONResponse:
    try:
        result = fn(payload)
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(content={**result, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


@router.post("/portfolio-optimization")  # system 13
def post_portfolio_optimization(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(optimize_portfolio, payload, actor)


@router.post("/stress-testing")  # system 15
def post_stress_testing(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(stress_portfolio, payload, actor)


@router.post("/factor-alpha")  # system 20
def post_factor_alpha(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_factor_alpha, payload, actor)


@router.post("/research-agents/run")  # system 26
def post_research_agents(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(run_research_plan, payload, actor)


@router.post("/feature-store/evaluate")  # system 28
def post_feature_store(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_feature_store, payload, actor)


@router.post("/model-drift/evaluate")  # system 29
def post_model_drift(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_drift, payload, actor)


@router.post("/experiment-registry/evaluate")  # system 30
def post_experiment_registry(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    return _evaluate(evaluate_experiment_registry, payload, actor)


# --- Previously test-only pure gates, now wired (full-repo scan slice A) ---
# Each evaluation is over a caller-supplied snapshot. Trust-shaped inputs
# (entitlement, approval, signature verification, revocation, kill switch)
# are caller assertions, never verified here, and every response says so;
# nothing persists state, routes an order, or authorizes live trading.
_PAPER_ONLY = {"paper_only": True, "live_trading_authorized": False}


def _strict(payload: dict[str, Any], required: set[str],
            optional: set[str] = frozenset()) -> None:
    keys = set(payload)
    if keys - required - set(optional):
        raise HTTPException(422, f"unknown fields: {sorted(keys - required - set(optional))}")
    if required - keys:
        raise HTTPException(422, f"missing fields: {sorted(required - keys)}")


def _respond(result: dict[str, Any], actor: dict) -> JSONResponse:
    return JSONResponse(content={**result, **_PAPER_ONLY, "role": actor["role"]},
                        headers={"Cache-Control": "no-store"})


def _instant(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise HTTPException(422, f"{field} must be an ISO-8601 string")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(422, f"{field} must be an ISO-8601 string") from exc


@router.post("/feed-quality/evaluate")
def post_feed_quality(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"source", "instrument", "event_time", "available_time",
                      "price", "entitled", "authenticated"},
            {"previous_event_time", "max_age_seconds"})
    max_age = payload.get("max_age_seconds", 5.0)
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) \
            or not 0 < max_age <= 300:
        raise HTTPException(422, "max_age_seconds must be in (0, 300]")
    now = datetime.now(timezone.utc)  # server clock: caller cannot freshen stale data
    decision = validate_observation(
        FeedObservation(
            source=payload["source"], instrument=payload["instrument"],
            event_time=_instant(payload["event_time"], "event_time"),
            available_time=_instant(payload["available_time"], "available_time"),
            price=payload["price"], entitled=payload["entitled"],
            authenticated=payload["authenticated"]),
        now=now,
        previous_event_time=(_instant(payload["previous_event_time"],
                                      "previous_event_time")
                             if "previous_event_time" in payload else None),
        max_age_seconds=float(max_age))
    return _respond({
        "accepted": decision.accepted, "reason": decision.reason,
        "evaluated_at": now.isoformat(), "caller_asserted_trust": True,
        "entitlement_verified": False, "authentication_verified": False,
    }, actor)


@router.post("/model-release/evaluate")
def post_model_release(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    fields = {"train_end", "test_start", "observations",
              "leakage_checks_passed", "estimated_cost_bps",
              "gross_edge_bps", "model_approved"}
    _strict(payload, fields)
    try:
        result = evaluate_model(**{k: payload[k] for k in fields})
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _respond({**result, "caller_asserted_approval": True,
                     "approval_verified": False,
                     "leakage_checks_verified": False}, actor)


@router.post("/receipt-replay/evaluate")
def post_receipt_replay(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"receipt_id", "signature_verified", "revoked",
                      "previously_accepted"})
    previous = payload["previously_accepted"]
    if not isinstance(previous, list) or len(previous) > 10_000 \
            or any(not isinstance(item, str) for item in previous):
        raise HTTPException(422, "previously_accepted must be a list of "
                                 "at most 10000 strings")
    decision = check_receipt(
        payload["receipt_id"],
        signature_verified=payload["signature_verified"],
        revoked=payload["revoked"],
        previously_accepted=set(previous))
    return _respond({
        "accepted": decision.accepted, "reason": decision.reason,
        "signature_verification_performed": False,
        "revocation_checked": False, "persisted": False,
        "cross_process_replay_boundary": False,
    }, actor)


@router.post("/operator-health/evaluate")
def post_operator_health(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    # authenticated/authorized_role are derived from the RBAC dependency
    # that already passed, never from the payload.
    _strict(payload, {"feed_age_seconds", "peer_count", "kill_switch"},
            {"max_feed_age_seconds"})
    max_age = payload.get("max_feed_age_seconds", 30)
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) \
            or not 0 < max_age <= 86_400:
        raise HTTPException(422, "max_feed_age_seconds must be in (0, 86400]")
    try:
        projection = project_health(
            authenticated=True, authorized_role=True,
            feed_age_seconds=payload["feed_age_seconds"],
            peer_count=payload["peer_count"],
            kill_switch=payload["kill_switch"],
            max_feed_age_seconds=float(max_age))
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _respond({"status": projection.status,
                     "alerts": list(projection.alerts),
                     "kill_switch_caller_asserted": True,
                     "snapshot_caller_supplied": True}, actor)


@router.post("/paper-convergence/evaluate")
def post_paper_convergence(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"local", "remote"})
    for field in ("local", "remote"):
        if not isinstance(payload[field], list) or len(payload[field]) > 10_000:
            raise HTTPException(422, f"{field} must be a list of at most "
                                     "10000 audit rows")
    try:
        result = classify_audit_replay(payload["local"], payload["remote"])
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _respond(result, actor)


@router.post("/point-in-time-provenance/evaluate")
def post_point_in_time_provenance(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"records"})
    if not isinstance(payload["records"], list) \
            or not 1 <= len(payload["records"]) <= 1_000:
        raise HTTPException(422, "records must be a list of 1 to 1000 records")
    try:
        result = admit_point_in_time_batch(
            payload["records"], now=datetime.now(timezone.utc))
    except (ValueError, TypeError, OverflowError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return _respond(result, actor)
