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
from .delivery_metrics import SCHEMA as _DELIVERY_SCHEMA
from .delivery_metrics import evaluate_operational_alerts
from .event_correlation import KIND_AFFINITY, cluster_events
from .experiment_registry_durable import evaluate_experiment_registry
from .factor_alpha_research import evaluate_factor_alpha
from .feature_store_online import evaluate_feature_store
from .feed_quality_gate import FeedObservation, validate_observation
from .keyless_stream_validation import parse_keyless_symbol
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


# --- Safe test-only pure functions, now wired (test-only re-audit) ---
# Only the pure/stateless slice of each module is exposed. The
# store/scheduler-bound remainders stay unwired: delivery collect/health
# (durable outbox/ledger/scheduler), correlation_report (store scan) and
# keyless seed/audit/validator (InstrumentMasterStore). Every input is a
# caller-supplied snapshot, validated strictly here because the pure
# functions assume well-formed shapes; nothing reads a store, persists,
# delivers an alert, retransmits, relays data or authorizes trading.
_MAX_COUNT = 10_000_000


def _count(value: Any, field: str, maximum: int = _MAX_COUNT) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise HTTPException(422, f"{field} must be an integer in "
                                 f"[0, {maximum}]")
    return value


def _section(report: dict[str, Any], name: str) -> dict[str, Any]:
    section = report[name]
    if not isinstance(section, dict) or type(section.get("configured")) is not bool:
        raise HTTPException(422, f"report.{name} must be an object with a "
                                 "boolean configured flag")
    return section


def _validate_delivery_report(report: Any) -> dict[str, Any]:
    if not isinstance(report, dict):
        raise HTTPException(422, "report must be an object")
    _strict(report, {"schema", "generated_at", "outbox", "receipt_ledger",
                     "retry_scheduler"}, {"notes"})
    if report["schema"] != _DELIVERY_SCHEMA:
        raise HTTPException(422, "report.schema is not a delivery metrics schema")
    _count(report["generated_at"], "report.generated_at", 4_102_444_800)
    if "notes" in report and (not isinstance(report["notes"], list)
                              or len(report["notes"]) > 20
                              or any(not isinstance(n, str) or len(n) > 200
                                     for n in report["notes"])):
        raise HTTPException(422, "report.notes must be at most 20 short strings")

    outbox = _section(report, "outbox")
    if outbox["configured"]:
        _strict(outbox, {"configured", "pending", "quarantined"})
        _count(outbox["pending"], "report.outbox.pending")
        _count(outbox["quarantined"], "report.outbox.quarantined")
    else:
        _strict(outbox, {"configured"})

    ledger = _section(report, "receipt_ledger")
    if ledger["configured"]:
        _strict(ledger, {"configured", "pending", "acknowledged",
                         "unconfirmed", "outstanding_examined",
                         "oldest_outstanding_age_seconds"})
        for field in ("pending", "acknowledged", "unconfirmed"):
            _count(ledger[field], f"report.receipt_ledger.{field}")
        _count(ledger["outstanding_examined"],
               "report.receipt_ledger.outstanding_examined", 10_000)
        if ledger["oldest_outstanding_age_seconds"] is not None:
            _count(ledger["oldest_outstanding_age_seconds"],
                   "report.receipt_ledger.oldest_outstanding_age_seconds",
                   31_536_000)
    else:
        _strict(ledger, {"configured"})

    scheduler = _section(report, "retry_scheduler")
    if not scheduler["configured"]:
        _strict(scheduler, {"configured"})
    elif type(scheduler.get("enabled")) is not bool:
        raise HTTPException(422, "report.retry_scheduler.enabled must be boolean")
    elif not scheduler["enabled"]:
        _strict(scheduler, {"configured", "enabled"})
    else:
        _strict(scheduler, {"configured", "enabled", "counts", "dead_letter"})
        counts = scheduler["counts"]
        if not isinstance(counts, dict) or len(counts) > 32 or any(
                not isinstance(k, str) or not 1 <= len(k) <= 64 for k in counts):
            raise HTTPException(422, "report.retry_scheduler.counts must be "
                                     "an object of at most 32 short state names")
        for state, value in counts.items():
            _count(value, f"report.retry_scheduler.counts.{state}")
        _count(scheduler["dead_letter"], "report.retry_scheduler.dead_letter")
        if scheduler["dead_letter"] != sum(
                counts.get(state, 0) for state in ("held", "denied", "expired")):
            raise HTTPException(422, "report.retry_scheduler.dead_letter must "
                                     "equal held+denied+expired counts")
    return report


@router.post("/delivery-metrics/evaluate-alerts")
def post_delivery_metrics_alerts(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    thresholds = {"pending_receipt_age_seconds", "unconfirmed_threshold",
                  "dead_letter_threshold", "quarantine_threshold",
                  "outbox_pending_threshold"}
    _strict(payload, {"report"}, thresholds)
    kwargs = {}
    for field in thresholds & set(payload):
        maximum = 604_800 if field == "pending_receipt_age_seconds" else _MAX_COUNT
        kwargs[field] = _count(payload[field], field, maximum)
    alerts = evaluate_operational_alerts(
        _validate_delivery_report(payload["report"]), **kwargs)
    return _respond({
        "alerts": alerts, "alert_count": len(alerts),
        "metrics_caller_asserted": True, "store_read": False,
        "alert_delivery_authorized": False,
        "retransmission_authorized": False, "persisted": False,
    }, actor)


_KNOWN_EVENT_KINDS = frozenset(
    kind for kinds in KIND_AFFINITY.values() for kind in kinds)


def _validate_event(event: Any, index: int) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise HTTPException(422, f"events[{index}] must be an object")
    _strict(event, {"kind", "event_time"},
            {"source", "place", "title", "city", "latitude", "longitude"})
    kind = event["kind"]
    if not isinstance(kind, str) or kind.strip().lower() not in _KNOWN_EVENT_KINDS:
        raise HTTPException(422, f"events[{index}].kind is not a known "
                                 "correlation kind")
    when = _instant(event["event_time"], f"events[{index}].event_time")
    if when.tzinfo is None or when.utcoffset() is None:
        raise HTTPException(422, f"events[{index}].event_time must carry a "
                                 "timezone offset")
    for field, maximum in (("source", 120), ("place", 240),
                           ("title", 240), ("city", 240)):
        if field in event and (not isinstance(event[field], str)
                               or not 1 <= len(event[field]) <= maximum):
            raise HTTPException(422, f"events[{index}].{field} must be a "
                                     f"string of 1..{maximum} characters")
    lat, lon = event.get("latitude"), event.get("longitude")
    if (lat is None) != (lon is None):
        raise HTTPException(422, f"events[{index}] latitude/longitude must "
                                 "be supplied together or not at all")
    if lat is not None:
        for field, value, bound in (("latitude", lat, 90),
                                    ("longitude", lon, 180)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not -bound <= value <= bound:
                raise HTTPException(422, f"events[{index}].{field} must be "
                                         f"in [-{bound}, {bound}]")
    return event


@router.post("/event-correlation/cluster")
def post_event_correlation(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"events"}, {"window_hours"})
    window = payload.get("window_hours", 24)
    if type(window) is not int or not 1 <= window <= 168:
        raise HTTPException(422, "window_hours must be an integer in [1, 168]")
    events = payload["events"]
    if not isinstance(events, list) or not 1 <= len(events) <= 200:
        raise HTTPException(422, "events must be a list of 1 to 200 events")
    clusters = cluster_events(
        [_validate_event(event, i) for i, event in enumerate(events)],
        window_hours=window)
    return _respond({
        "clusters": clusters, "cluster_count": len(clusters),
        "multi_sense_clusters": sum(1 for c in clusters if c["multi_sense"]),
        "events_submitted": len(events), "window_hours": window,
        "events_caller_asserted": True, "store_scanned": False,
        "market_impact_proven": False, "persisted": False,
    }, actor)


@router.post("/keyless-symbol/parse")
def post_keyless_symbol_parse(
    actor: Annotated[dict, Depends(require_research_read)],
    payload: dict[str, Any] = Body(...),
):
    _strict(payload, {"provider", "provider_symbol"})
    for field in ("provider", "provider_symbol"):
        if not isinstance(payload[field], str) \
                or not 1 <= len(payload[field]) <= 64:
            raise HTTPException(422, f"{field} must be a string of "
                                     "1..64 characters")
    try:
        parsed = parse_keyless_symbol(payload["provider"],
                                      payload["provider_symbol"])
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return _respond({
        "provider": parsed.provider, "provider_symbol": parsed.provider_symbol,
        "asset_class": parsed.asset_class, "base": parsed.base,
        "quote": parsed.quote, "quote_currency_proven": parsed.quote is not None,
        "licensed": False, "redistribution_authorized": False,
        "relay_to_peers_authorized": False,
        "instrument_master_checked": False, "mapping_persisted": False,
        "persisted": False,
    }, actor)
