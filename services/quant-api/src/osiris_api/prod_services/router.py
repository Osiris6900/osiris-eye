"""Prod-services HTTP surface.

Required inputs (including operator / strategy attribution) must be
supplied explicitly: defaults used to fabricate operator="test" and
converged empty-state reconciliations. Missing/invalid input is a 422.
"""
from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from typing import Any
from . import (experiment_service, command_service, reconcile_service,
               liquidity_service, attribution_service, shadow_service,
               drift_service, lineage_service, signal_service, tca_service,
               stress_service, calendar_service)

router = APIRouter(prefix="/prod-services", tags=["prod-services"])

def _require_research_read(request: Request) -> dict:
    """Control-plane RBAC principal for ``research-read`` (fail closed).

    Mirrors ``paper_pipeline_status._require_research_read``: imported
    lazily so this router does not couple to the control plane at
    import time. ``principal`` raises 503 when the control plane /
    admin identity is not configured, 401 for a missing or invalid
    credential (including the shared API token, which is not a role),
    and 403 for a role without the scope (a viewer has only ``read``,
    never ``research-read``). Rejections carry ``Cache-Control:
    no-store`` so a denial is never cached by an intermediary.
    ``main.py`` exempts these exact GET paths from the shared-token
    middleware so this per-role check is the single gate; POST routes
    under the same prefixes keep the shared-token contract.
    Paper-only: no route here submits orders or enables live trading.
    """
    from ..control_plane.api import database, principal

    try:
        return principal(request, database(), "research-read")
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail,
                            headers=headers) from None



def _require(p: dict, *fields: str) -> None:
    missing = [f for f in fields if f not in p]
    if missing:
        raise HTTPException(status_code=422,
                            detail="missing_fields:" + ",".join(missing))


def _guarded(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (ValueError, TypeError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/experiments/record")
def r_exp(p: dict[str, Any] = Body(...)):
    _require(p, "config", "metrics", "operator")
    return _guarded(
        experiment_service.ProductionExperimentRegistry().record,
        p["config"], p["metrics"], p["operator"])


@router.get("/command/health")
def r_cmd(actor=Depends(_require_research_read)):
    # There is no live service registry behind this router, so a GET cannot
    # honestly report health. It used to aggregate two hardcoded
    # {"status": "ok"} entries and always answer "healthy". Fail closed:
    # unknown, until a real registry is wired. Callers who have actual
    # checks can aggregate them explicitly via POST.
    return JSONResponse(status_code=503, content={
        "overall_status": "unknown",
        "reason": "service_health_registry_not_configured",
        "healthy": None, "degraded": None, "total": None,
        "live_trading_authorized": False})


@router.post("/command/health")
def r_cmd_aggregate(p: dict[str, Any] = Body(...)):
    _require(p, "services")
    result = _guarded(command_service.aggregate_health, p["services"])
    # Caller-supplied statuses are aggregated, not verified.
    return {**result, "source": "caller_supplied",
            "independently_verified": False}


@router.post("/reconcile/run")
def r_rec(p: dict[str, Any] = Body(...)):
    _require(p, "a", "b", "operator")
    return _guarded(reconcile_service.reconcile, p["a"], p["b"], p["operator"])


@router.post("/liquidity/amihud")
def r_liq(p: dict[str, Any] = Body(...)):
    _require(p, "returns", "volumes")
    return _guarded(liquidity_service.amihud_with_cache,
                    p["returns"], p["volumes"])


@router.post("/portfolio/attribution/multi")
def r_attr(p: dict[str, Any] = Body(...)):
    _require(p, "periods")
    return _guarded(attribution_service.brinson_multi_period, p["periods"])


@router.post("/shadow/fill/book")
def r_shadow(p: dict[str, Any] = Body(...)):
    _require(p, "side", "qty", "book")
    return _guarded(shadow_service.shadow_with_book,
                    p["side"], p["qty"], p["book"])


@router.post("/drift/alert")
def r_drift(p: dict[str, Any] = Body(...)):
    _require(p, "base", "cur")
    return _guarded(drift_service.psi_alert, p["base"], p["cur"],
                    p.get("threshold", 0.2))


@router.post("/lineage/hash")
def r_lin(p: dict[str, Any] = Body(...)):
    _require(p, "name", "inputs", "transform")
    return _guarded(lineage_service.feature_lineage, p["name"], p["inputs"],
                    p["transform"], p.get("version", 1))


@router.post("/signals/route")
def r_sig(p: dict[str, Any] = Body(...)):
    _require(p, "signals", "strategy_id")
    return _guarded(signal_service.route_signals, p["signals"],
                    p["strategy_id"])


@router.post("/execution/tca/estimate")
@router.post("/execution/tca/calibrated")  # legacy path; label is evidence-gated
def r_tca(p: dict[str, Any] = Body(...)):
    _require(p, "qty", "adv", "sigma")
    return _guarded(tca_service.tca_estimate, p["qty"], p["adv"], p["sigma"],
                    p.get("k", 0.5),
                    calibration_evidence=p.get("calibration_evidence"))


@router.post("/stress/scenarios")
def r_stress(p: dict[str, Any] = Body(...)):
    _require(p, "portfolio", "scenarios")
    return _guarded(stress_service.stress_scenarios, p["portfolio"],
                    p["scenarios"], p.get("loss_limit"))


@router.get("/calendar/next-open")
def r_cal(exchange: str = Query(default="XNYS", min_length=1, max_length=16),
          on: str | None = Query(default=None, max_length=10),
          actor=Depends(_require_research_read)):
    # Seeded holiday calendar, venue-local today, fail closed outside
    # coverage. This used to assume an empty holiday set (every weekday
    # open, including Christmas) in the server's local timezone.
    try:
        start = date.fromisoformat(on) if on is not None \
            else calendar_service.venue_today(exchange)
        return calendar_service.next_open_day_seeded(start, exchange)
    except ValueError as exc:
        code = str(exc)
        status = 503 if code in ("exchange_calendar_unavailable",
                                 "exchange_calendar_out_of_range") else 422
        raise HTTPException(status_code=status, detail=code) from exc
