"""Fail-closed RBAC/MFA APIs for the persistent research control plane."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse

from ..admin_centre import AdminAuth
from ..auth_throttle import (
    SHARED_AUTH_THROTTLE, credential_presented, request_peer,
)
from ..env_policy import is_development_env
from .agents import ResearchAgents
from .coordination import Coordinator
from .connections import Connections
from .database import Database, canonical
from .experiments import ExperimentRegistry
from .features import FeatureStore
from .identity import ROLE_DENIALS, IdentityService
from .models import ModelService
from .observability import Observability
from .replication import Replicator
from .secrets import KeyConfigurationError, open_identity_store

router = APIRouter(prefix="/control-plane", tags=["platform-control-plane"])
SCOPES = {
    "viewer": {"read"},
    "analyst": {"read", "research-read", "research"},
    "risk_officer": {"read", "research-read", "research", "review"},
    "operator": {"read", "research-read", "research", "review", "operations"},
    "security_admin": {"read", "research-read", "research", "review", "operations", "security"},
}


def database() -> Database:
    path = os.getenv("OSIRIS_CONTROL_DB", "")
    if not path:
        raise HTTPException(503, "control_plane_not_configured")
    try:
        return Database(path)
    except (ValueError, OSError, sqlite3.Error):
        raise HTTPException(503, "control_storage_unavailable") from None


def identities(db: Database) -> IdentityService:
    try:
        return IdentityService(open_identity_store(db))
    except KeyConfigurationError as exc:
        raise HTTPException(503, exc.code) from None
    except ValueError:
        raise HTTPException(503, "external_control_master_key_required") from None


def principal(
    request: Request, db: Database, scope: str = "read", *, bootstrap: bool = False
) -> dict:
    auth = AdminAuth.from_environment()
    if not auth.configured:
        raise HTTPException(503, "admin_identity_not_configured")
    # Failed role/session guesses count toward the shared per-peer
    # lockout (#373); a locked peer is refused even with a correct
    # credential so the lockout cannot serve as a validity oracle.
    peer = request_peer(request)
    supplied = request.headers.get("authorization", "")
    presented = credential_presented(supplied)
    retry_after = SHARED_AUTH_THROTTLE.retry_after(
        peer, now=time.time()) if presented else None
    if retry_after is not None:
        raise HTTPException(
            429, "authentication_throttled",
            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
        )
    config_digest = hashlib.sha256(os.getenv("OSIRIS_ADMIN_TOKENS", "").encode()).hexdigest()
    if supplied.startswith("Session "):
        try:
            actor = identities(db).session(supplied[8:], config_digest)
            SHARED_AUTH_THROTTLE.record_success(peer)
        except ValueError:
            SHARED_AUTH_THROTTLE.record_failure(peer, now=time.time())
            raise HTTPException(401, "invalid_session") from None
    else:
        role = auth.resolve(supplied)
        if role is None:
            if presented:
                SHARED_AUTH_THROTTLE.record_failure(peer, now=time.time())
            raise HTTPException(401, "authentication_required")
        # Credential is valid; scope/MFA denials below are not guesses.
        SHARED_AUTH_THROTTLE.record_success(peer)
        actor = {
            "role": role,
            "actor": hashlib.sha256(("osiris-role:" + role).encode()).hexdigest(),
            "config_digest": config_digest,
        }
        if not bootstrap and scope not in {"read", "research-read"}:
            raise HTTPException(403, "mfa_session_required")
    if scope not in SCOPES.get(actor["role"], set()):
        raise HTTPException(403, "permission_denied")
    return actor


def _require_authenticated(request: Request) -> None:
    """Reject unauthenticated calls before query/body validation (#373).

    Every control-plane route already calls ``principal`` for its scope;
    without this dependency FastAPI answered 422 (validation) to
    unauthenticated callers on routes with required query parameters,
    leaking the parameter contract and breaking deny-by-default status
    semantics.  Scope/MFA checks remain in ``principal``.

    Errors raised here bypass handlers that set ``Cache-Control: no-store``
    themselves (e.g. the incident-record routes), so the dependency carries
    that header on its own rejections instead of dropping it.
    """
    try:
        principal(request, database())
    except HTTPException as exc:
        headers = dict(exc.headers or {})
        headers.setdefault("Cache-Control", "no-store")
        raise HTTPException(exc.status_code, exc.detail, headers=headers) from None


router.dependencies.append(Depends(_require_authenticated))


def run(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        if type(exc) is ValueError and str(exc) in ROLE_DENIALS:
            raise HTTPException(403, str(exc)) from None
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(503, "dependent_service_unavailable") from None


@router.get("/status")
def status(request: Request):
    db = database()
    actor = principal(request, db)
    return {
        "configured": True,
        "role": actor["role"],
        "storage": "single-authority-sqlite",
        "live_execution": False,
        "independent_host_acceptance": False,
        "recent_job_count": len(Coordinator(db).jobs(limit=10)),
    }


def portfolio_attribution(as_of: str) -> dict:
    """Symbol/strategy P&L from the existing paper book (#395).

    Missing books stay unavailable. This does not create a ledger, tag a
    strategy, or estimate slippage: strategy rows and slippage come only
    from tags/references journaled in the canonical ledger, with coverage
    counts so partial attribution is never presented as complete.
    """
    from ..paper_attribution import paper_book_attribution

    blank = {
        "state": "unavailable", "reason": "not_configured", "symbols": [],
        "realized_pnl": None, "fees": None, "unrealized_pnl": None, "price_movement": None,
        "strategies": [], "slippage": None, "fill_count": 0,
        "strategy_tagged_fill_count": 0, "slippage_fill_count": 0,
        "strategy_attributed": False, "slippage_attributed": False,
        "reconciled_to_account": False, "live_execution": False,
        "source": "paper_book", "as_of": as_of,
    }
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "").strip()
    if not path or path == ":memory:" or not os.path.isfile(path):
        return blank
    try:
        report = paper_book_attribution(as_of)
    except (ValueError, ArithmeticError, sqlite3.Error, OSError, TypeError):
        blank["reason"] = "attribution_unavailable"
        return blank
    if not isinstance(report, dict) or report.get("live_execution") is not False:
        blank["reason"] = "attribution_unavailable"
        return blank
    state = report.get("state")
    if state not in {"ready", "incomplete", "unavailable"}:
        blank["reason"] = "attribution_unavailable"
        return blank
    view = dict(blank)
    view["state"] = state
    view["reason"] = report.get("reason")
    view["strategy_attributed"] = report.get("strategy_attributed") is True
    view["slippage_attributed"] = report.get("slippage_attributed") is True
    view["reconciled_to_account"] = report.get("reconciled_to_account") is True
    if state != "ready" or not view["reconciled_to_account"]:
        view["reconciled_to_account"] = False
        return view
    symbols = []
    for row in report.get("symbols") or []:
        if not isinstance(row, dict):
            blank["reason"] = "attribution_unavailable"
            return blank
        symbols.append({key: row.get(key) for key in (
            "symbol", "realized_pnl", "fees", "unrealized_pnl", "price_movement",
            "slippage", "fills", "slippage_fill_count",
        )})
    view["symbols"] = symbols
    strategies = []
    for row in report.get("strategies") or []:
        if not isinstance(row, dict):
            blank["reason"] = "attribution_unavailable"
            return blank
        strategies.append({key: row.get(key) for key in (
            "strategy_id", "realized_pnl", "fees", "realized_price_movement",
            "slippage", "fills", "slippage_fill_count",
        )})
    view["strategies"] = strategies
    for key in ("realized_pnl", "fees", "unrealized_pnl", "price_movement", "slippage"):
        view[key] = report.get(key)
    for key in ("fill_count", "strategy_tagged_fill_count", "slippage_fill_count"):
        value = report.get(key)
        view[key] = value if isinstance(value, int) and not isinstance(value, bool) else 0
    return view


def dashboard_response(payload: dict, request: Request, response: Response) -> dict:
    from ..admin_centre import scan_payload

    auth = AdminAuth.from_environment()
    supplied = request.headers.get("authorization", "").partition(" ")[2]
    if scan_payload(payload, (*auth.secrets(), supplied)):
        raise HTTPException(500, "dashboard_response_redacted")
    response.headers["Cache-Control"] = "no-store"
    return payload


def _keyless_archive_summary() -> dict:
    """Dashboard keyless archive projection; broken chain stays honest."""
    from ..keyless_pipeline import archive_summary

    try:
        return archive_summary()
    except ValueError:
        # Broken/unreadable archive: fail closed, never signal-usable.
        return {"schema": "osiris.keyless-archive-summary.v1", "available": False,
                "chain_verified": False, "records": 0, "series": [],
                "freshness_status": "unavailable", "fresh": False,
                "signals_allowed": False, "stale_series": [],
                "licensed": False, "relay_to_peers_authorized": False,
                "live_trading_authorized": False}


@router.get("/dashboard")
def dashboard(request: Request, response: Response):
    """Reuse the account/health projections; never run a strategy or place an order."""
    from .. import admin_centre
    from ..admin_routes import _identity_registry, _outbox_counts
    from ..market_routes import market_data_gateway
    from ..paper_pipeline_status import get_paper_pipeline_status

    db = database()
    actor = principal(request, db)
    network = admin_centre.network_status(
        outbox_counts=_outbox_counts(), identity_registry=_identity_registry(),
    )
    feeds = admin_centre.feeds_status()
    research_allowed = "research-read" in SCOPES.get(actor["role"], set())
    paper = admin_centre.paper_status() if research_allowed else None
    risk = admin_centre.risk_status(feeds, network, paper) if research_allowed else None
    peer_metrics = db.get("peer-telemetry", "latest")
    return dashboard_response({
        "schema": "osiris.dashboard.v1", "generated_at": network["generated_at"],
        "role": actor["role"], "network": network, "feeds": feeds,
        "peer_metrics": peer_metrics["value"] if peer_metrics else None,
        "paper": paper, "risk": risk,
        "portfolio": portfolio_attribution(network["generated_at"]) if research_allowed else None,
        "pipeline": get_paper_pipeline_status() if research_allowed else None,
        "keyless_archive": _keyless_archive_summary() if research_allowed else None,
        "research_access": "allowed" if research_allowed else "denied",
        "providers": [{key: item[key] for key in (
            "provider", "mode", "supported_asset_classes", "available",
        )} for item in market_data_gateway.providers()["providers"]],
        "live_trading_authorized": False,
        "connection_options": run(Connections(db).preferences),
    }, request, response)


@router.get("/connections")
def connection_options(request: Request, response: Response):
    db = database()
    principal(request, db)
    return dashboard_response(run(Connections(db).status), request, response)


@router.put("/connections")
def save_connection_options(request: Request, response: Response, payload: dict = Body(...)):
    db = database()
    principal(request, db, "operations")
    if set(payload) != {"preferences", "expected_version"}:
        raise HTTPException(422, "invalid_connection_request")
    try:
        result = Connections(db).save(**payload)
    except ValueError as error:
        raise HTTPException(409 if str(error) == "version_conflict" else 422, str(error)) from None
    return dashboard_response(result, request, response)


@router.post("/connections/test")
def test_connection_options(request: Request, response: Response, payload: dict = Body(...)):
    db = database()
    principal(request, db, "operations")
    if set(payload) != {"expected_version"}:
        raise HTTPException(422, "invalid_connection_test_request")
    try:
        result = Connections(db).test_broker(**payload)
    except ValueError as error:
        code = str(error)
        status = (409 if code == "version_conflict" else 503 if code in {
            "paper_broker_not_enabled", "paper_broker_credentials_required",
            "paper_broker_connection_unavailable",
        } else 422)
        raise HTTPException(status, code) from None
    return dashboard_response(result, request, response)


@router.post("/connections/test-keyless")
def test_keyless_connection(request: Request, response: Response, payload: dict = Body(...)):
    db = database()
    principal(request, db, "operations")
    if set(payload) != {"expected_version"}:
        raise HTTPException(422, "invalid_connection_test_request")
    try:
        result = Connections(db).test_keyless(**payload)
    except ValueError as error:
        code = str(error)
        status = (409 if code == "version_conflict" else 503 if code ==
                  "keyless_connection_unavailable" else 422)
        raise HTTPException(status, code) from None
    return dashboard_response(result, request, response)


@router.post("/connections/keyless-ingest")
def keyless_ingest(request: Request, response: Response, payload: dict = Body(...)):
    """Bounded keyless (Coinbase/Kraken) ingest into the local archive.

    Keyless data is not licensed and is never relayed to peers; the
    response carries those labels. Operations scope only.
    """
    from ..keyless_pipeline import ingest_keyless

    db = database()
    principal(request, db, "operations")
    if set(payload) != set():
        raise HTTPException(422, "invalid_keyless_ingest_request")
    try:
        result = ingest_keyless()
    except ValueError as error:
        code = str(error)
        raise HTTPException(
            503 if code == "keyless_pipeline_unavailable" else 422, code) from None
    return dashboard_response(result, request, response)


@router.get("/connections/keyless-archive")
def keyless_archive(request: Request, response: Response):
    """Verified local keyless archive summary for the dashboard."""
    from ..keyless_pipeline import archive_summary

    db = database()
    principal(request, db, "research-read")
    try:
        result = archive_summary()
    except ValueError as error:
        raise HTTPException(503, str(error)) from None
    return dashboard_response(result, request, response)


@router.get("/connections/keyless-freshness")
def keyless_freshness(request: Request, response: Response):
    """Keyless freshness status; stale/missing/broken fails closed.

    Always answers (research-read) so dashboards/monitors can see why
    signals are withheld: ``signals_allowed`` is true only when every
    expected Coinbase/Kraken series has a fresh latest bar. Freshness
    never changes licensing (``licensed=false``, no peer relay).
    """
    from ..keyless_pipeline import freshness_status

    db = database()
    principal(request, db, "research-read")
    try:
        result = freshness_status()
    except ValueError as error:
        result = {"schema": "osiris.keyless-freshness.v1",
                  "status": "unavailable", "fresh": False,
                  "signals_allowed": False, "records": 0,
                  "stale_series": [], "series": [],
                  "error": str(error), "licensed": False,
                  "redistribution_authorized": False,
                  "relay_to_peers_authorized": False,
                  "live_trading_authorized": False, "live_execution": False}
    return dashboard_response(result, request, response)


@router.get("/market/bars")
def dashboard_bars(
    request: Request, response: Response,
    provider: str = Query(..., min_length=1, max_length=64),
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    asset_class: str = Query(..., min_length=1, max_length=32),
):
    """The same allowlisted read-only gateway, with role/session authorization."""
    from ..market_gateway import MarketDataUnavailable, parse_market_time
    from ..market_routes import market_data_gateway

    db = database()
    principal(request, db, "research-read")
    try:
        first, last = parse_market_time(start), parse_market_time(end)
        if not 0 < (last - first).total_seconds() <= 366 * 86400:
            raise ValueError("invalid_market_window")
        payload = market_data_gateway.fetch_bars(
            provider, symbol, start, end, asset_class=asset_class,
        )
    except MarketDataUnavailable:
        raise HTTPException(503, "market_data_unavailable") from None
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(422, "invalid_market_request") from None
    return dashboard_response({**payload, "window_start": start, "window_end": end}, request, response)


@router.post("/market/views")
def ingest_market_view(request: Request, response: Response, payload: dict = Body(...)):
    from .market_views import MarketViews, source_policies

    db = database()
    principal(request, db, "operations")
    run(canonical, payload)
    dashboard_response(payload, request, response)
    result = run(lambda: MarketViews(db, source_policies()).ingest(payload))
    return dashboard_response(result, request, response)


@router.get("/market/views/{kind}")
def market_view(
    kind: str, request: Request, response: Response,
    entity: str = Query(..., min_length=1, max_length=128),
    as_of: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=30, ge=1, le=100),
):
    from .market_views import MarketViews, source_policies

    db = database()
    principal(request, db, "research-read")
    result = run(lambda: MarketViews(db, source_policies()).read(kind, entity, as_of=as_of, limit=limit))
    return dashboard_response(result, request, response)


@router.get("/market/regime")
def market_regime_view(
    request: Request, response: Response,
    provider: str = Query(..., min_length=1, max_length=64),
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    asset_class: str = Query(..., min_length=1, max_length=32),
):
    from .market_views import regime_diagnostic

    history = dashboard_bars(request, response, provider, symbol, start, end, asset_class)
    return dashboard_response(run(regime_diagnostic, history), request, response)


@router.get("/market/regime/oos")
def market_regime_oos_view(
    request: Request, response: Response,
    provider: str = Query(..., min_length=1, max_length=64),
    symbol: str = Query(..., min_length=1, max_length=64),
    start: str = Query(..., min_length=20, max_length=64),
    end: str = Query(..., min_length=20, max_length=64),
    asset_class: str = Query(..., min_length=1, max_length=32),
):
    from .market_views import regime_oos

    history = dashboard_bars(request, response, provider, symbol, start, end, asset_class)
    return dashboard_response(run(regime_oos, history), request, response)


@router.post("/backtest/simulate")
def simulate_backtest(request: Request, payload: dict = Body(...)):
    from .agents import execute_tool

    db = database()
    principal(request, db, "research-read")
    return run(execute_tool, "backtest", payload, db)


@router.post("/portfolio/preview")
def portfolio_allocation_preview(request: Request, response: Response, payload: dict = Body(...)):
    from ..portfolio_construction import allocation_preview

    db = database()
    principal(request, db, "research-read")
    if "assets" not in payload or set(payload) - {
        "assets", "max_weight", "cash_reserve", "scenarios", "max_scenario_loss",
    }:
        raise HTTPException(422, "invalid_portfolio_preview_fields")
    return dashboard_response(run(allocation_preview, **payload), request, response)


@router.post("/auth/enroll")
def enroll(request: Request, response: Response):
    db = database()
    actor = principal(request, db, bootstrap=True)
    response.headers["Cache-Control"] = "no-store"
    if request.url.scheme != "https" and (
        not is_development_env()
        or request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}
    ):
        raise HTTPException(400, "tls_required_for_mfa")
    seed = run(identities(db).enroll, actor["actor"], roles=[actor["role"]])
    return {"secret": seed, "algorithm": "SHA1", "digits": 6, "period": 30, "expires_seconds": 600}


@router.post("/experiments")
def create_experiment(request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_experiment_request")
    return run(ExperimentRegistry(db).run, payload["id"], actor["actor"], payload["payload"])


@router.get("/experiments")
def list_experiments(request: Request, limit: int = 100):
    db = database()
    principal(request, db, "research-read")
    return {"experiments": run(ExperimentRegistry(db).list, limit=limit)}


@router.get("/experiments/{experiment_id}")
def get_experiment(experiment_id: str, request: Request):
    db = database()
    principal(request, db, "research-read")
    item = run(ExperimentRegistry(db).get, experiment_id)
    if item is None:
        raise HTTPException(404, "experiment_not_found")
    return item


@router.post("/experiments/{experiment_id}/reproduce")
def reproduce_experiment(experiment_id: str, request: Request):
    db = database()
    principal(request, db, "research")
    return run(ExperimentRegistry(db).reproduce, experiment_id)


@router.post("/auth/login")
def login(request: Request, response: Response, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, bootstrap=True)
    response.headers["Cache-Control"] = "no-store"
    if request.url.scheme != "https" and (
        not is_development_env()
        or request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}
    ):
        raise HTTPException(400, "tls_required_for_sessions")
    # A body role is a request. The stored enrollment grant is the authority.
    token = run(
        identities(db).login,
        actor["actor"],
        payload.get("role", actor["role"]),
        payload.get("code"),
        actor["config_digest"],
    )
    return {"session_token": token, "authorization_scheme": "Session", "expires_seconds": 900}


@router.post("/auth/logout")
def logout(request: Request):
    db = database()
    actor = principal(request, db)
    header = request.headers.get("authorization", "")
    if not header.startswith("Session "):
        raise HTTPException(401, "session_required")
    run(identities(db).logout, header[8:], actor["config_digest"])
    return {"revoked": True}


@router.post("/auth/logout-all")
def logout_all(request: Request):
    db = database()
    actor = principal(request, db)
    header = request.headers.get("authorization", "")
    if not header.startswith("Session "):
        raise HTTPException(401, "session_required")
    revoked = run(identities(db).revoke_all, header[8:], actor["config_digest"])
    return {"revoked": True, "sessions_revoked": revoked}


@router.post("/agents/requests")
def agent_request(request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "research")
    return run(
        ResearchAgents(db).request,
        payload.get("id"),
        actor["actor"],
        actor["role"],
        payload.get("tool"),
        payload.get("payload"),
    )


@router.post("/agents/{request_id}/approve")
def agent_approve(request_id: str, request: Request):
    db = database()
    actor = principal(request, db, "review")
    return run(ResearchAgents(db).approve, request_id, actor["actor"], actor["role"])


@router.get("/jobs")
def jobs(request: Request):
    db = database()
    principal(request, db, "research-read")
    return {"jobs": Coordinator(db).jobs()}


@router.post("/workers/claim")
def claim(request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "operations")
    return {"job": run(Coordinator(db).claim, actor["actor"], payload.get("kinds"), ttl=60)}


@router.post("/workers/{job_id}/finish")
def finish(job_id: str, request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "operations")
    if type(payload.get("failed", False)) is not bool:
        raise HTTPException(422, "invalid_failed_flag")
    return run(
        Coordinator(db).finish,
        job_id,
        actor["actor"],
        payload.get("claim_token"),
        payload.get("result"),
        failed=payload.get("failed", False),
    )


@router.post("/leases/acquire")
def acquire(request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "operations")
    return run(
        Coordinator(db).acquire, payload.get("name"), actor["actor"], ttl=payload.get("ttl", 30)
    )


@router.post("/leases/write")
def fenced_write(request: Request, payload: dict = Body(...)):
    db = database()
    actor = principal(request, db, "operations")
    return run(
        Coordinator(db).write,
        payload.get("name"),
        actor["actor"],
        payload.get("epoch"),
        payload.get("id"),
        payload.get("value"),
    )


@router.post("/features")
def add_feature(request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "research")
    return run(FeatureStore(db).put, **payload)


@router.post("/features/query")
def query_features(request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "research-read")
    return run(FeatureStore(db).point_in_time, **payload)


@router.post("/features/snapshots")
def create_feature_snapshot(request: Request, payload: dict = Body(...)):
    from .features import FeatureStore

    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_feature_snapshot_envelope")
    return run(
        FeatureStore(db).create_snapshot,
        payload["id"],
        actor["actor"],
        payload["payload"],
    )


@router.get("/features/snapshots/{snapshot_id}")
def get_feature_snapshot(snapshot_id: str, request: Request):
    from .features import FeatureStore

    db = database()
    principal(request, db, "research-read")
    snapshot = run(FeatureStore(db).get_snapshot, snapshot_id)
    if snapshot is None:
        raise HTTPException(404, "feature_snapshot_not_found")
    return snapshot


@router.post("/model-drift/evaluate")
def evaluate_model_drift(request: Request, payload: dict = Body(...)):
    from .drift import ModelDriftMonitor

    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_model_drift_envelope")
    return run(
        ModelDriftMonitor(db).evaluate,
        payload["id"],
        actor["actor"],
        payload["payload"],
    )


@router.get("/model-drift/reports/{report_id}")
def get_model_drift_report(report_id: str, request: Request):
    from .drift import ModelDriftMonitor

    db = database()
    principal(request, db, "research-read")
    report = run(ModelDriftMonitor(db).get, report_id)
    if report is None:
        raise HTTPException(404, "model_drift_report_not_found")
    return report


@router.get("/model-drift/quarantines/{model_id}")
def get_model_quarantine(model_id: str, request: Request):
    from .drift import ModelDriftMonitor

    db = database()
    principal(request, db, "research-read")
    quarantine = run(ModelDriftMonitor(db).quarantine, model_id)
    if quarantine is None:
        raise HTTPException(404, "model_quarantine_not_found")
    return quarantine


@router.post("/model-drift/quarantines/release")
def release_model_quarantine(request: Request, payload: dict = Body(...)):
    from .drift import ModelDriftMonitor

    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_model_drift_envelope")
    return run(
        ModelDriftMonitor(db).release_quarantine,
        payload["id"],
        actor["actor"],
        payload["payload"],
    )


@router.post("/models/{model_id}/predict")
def predict(model_id: str, request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "research-read")
    return {
        "prediction": run(ModelService(db).predict, model_id, payload.get("features")),
        "live_execution": False,
    }


def replicator(db):
    try:
        keys = json.loads(os.getenv("OSIRIS_REPLICATION_PUBLIC_KEYS", "{}"))
        return Replicator(
            db, {key: base64.b64decode(value, validate=True) for key, value in keys.items()}
        )
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(503, "replication_keys_not_configured") from None


@router.post("/replication/events")
def replicate(request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "operations")
    return run(replicator(db).apply, payload.get("events"))


@router.get("/replication/events/{origin}")
def export_events(origin: str, request: Request, after: int = 0):
    db = database()
    principal(request, db, "operations")
    return {"events": run(replicator(db).export, origin, after=after)}


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(request: Request):
    db = database()
    principal(request, db)
    return Observability(db).prometheus()


@router.get("/reports")
def reports(request: Request):
    db = database()
    actor = principal(request, db, "research-read")
    from .shadow import ShadowService

    return {
        "jobs": Coordinator(db).jobs(),
        "experiments": db.list("agent-requests", limit=20),
        "models": db.list("models", limit=20),
        # Listed shadow bodies are seal-verified like individual reads;
        # corrupt evidence fails closed instead of being listed as trusted.
        "shadow_runs": run(ShadowService(db).list_runs, limit=20),
        "role": actor["role"],
        "live_execution": False,
        "independent_review": "pending",
    }


@router.post("/depth/{instrument}/capture")
def capture_depth(instrument: str, request: Request):
    from .depth import DepthService

    db = database()
    principal(request, db, "research")
    return run(
        lambda: DepthService(
            db, entitlement_reference=os.getenv("OSIRIS_L2_ENTITLEMENT_REFERENCE", "")
        ).capture(instrument)
    )


@router.post("/depth/{instrument}/impact")
def depth_impact(instrument: str, request: Request, payload: dict = Body(...)):
    from .depth import DepthService

    db = database()
    principal(request, db, "research-read")
    return run(
        lambda: DepthService(
            db, entitlement_reference=os.getenv("OSIRIS_L2_ENTITLEMENT_REFERENCE", "")
        ).impact(
            instrument, payload.get("side"), payload.get("quantity"),
            limit_price=payload.get("limit_price"),
        )
    )


@router.get("/shadow/runs/{run_id}")
def get_shadow_run(run_id: str, request: Request):
    from .shadow import ShadowService

    db = database()
    principal(request, db, "research-read")
    shadow_run = run(ShadowService(db).get_run, run_id)
    if shadow_run is None:
        raise HTTPException(404, "shadow_run_not_found")
    return shadow_run


@router.post("/shadow/comparisons")
def create_shadow_comparison(request: Request, payload: dict = Body(...)):
    from .shadow import ShadowService

    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_shadow_comparison_envelope")
    return run(
        ShadowService(db).create_comparison,
        payload["id"],
        actor["actor"],
        payload["payload"],
    )


@router.get("/shadow/comparisons/{comparison_id}")
def get_shadow_comparison(comparison_id: str, request: Request):
    from .shadow import ShadowService

    db = database()
    principal(request, db, "research-read")
    comparison = run(ShadowService(db).get_comparison, comparison_id)
    if comparison is None:
        raise HTTPException(404, "shadow_comparison_not_found")
    return comparison


@router.post("/shadow/{run_id}/compare")
def compare_shadow(run_id: str, request: Request, payload: dict = Body(...)):
    from .shadow import ShadowService

    db = database()
    principal(request, db, "research-read")
    return run(ShadowService(db).compare, run_id, payload.get("paper_equity"))


@router.post("/signals/resolve")
def resolve_signals(request: Request, payload: dict = Body(...)):
    from .signals import SignalResolver

    db = database()
    actor = principal(request, db, "research")
    if set(payload) != {"id", "payload"}:
        raise HTTPException(422, "invalid_signal_resolution_envelope")
    return run(SignalResolver(db).resolve, payload["id"], actor["actor"], payload["payload"])


@router.get("/signals/{decision_id}")
def get_signal_decision(decision_id: str, request: Request):
    from .signals import SignalResolver

    db = database()
    principal(request, db, "research-read")
    decision = run(SignalResolver(db).get, decision_id)
    if decision is None:
        raise HTTPException(404, "signal_decision_not_found")
    return decision


@router.get("/signals/{decision_id}/audit")
def get_signal_audit(decision_id: str, request: Request):
    from .signals import SignalResolver

    db = database()
    principal(request, db, "research-read")
    audit = run(SignalResolver(db).audit, decision_id)
    if audit is None:
        raise HTTPException(404, "signal_decision_not_found")
    return audit


@router.post("/attribution/{order_id}")
def tag_order(order_id: str, request: Request, payload: dict = Body(...)):
    from .accounting import AttributionService

    db = database()
    principal(request, db, "research")
    run(
        AttributionService(db).tag_order,
        order_id,
        payload.get("strategy"),
        payload.get("reference_price"),
        arrival_bid=payload.get("arrival_bid"),
        arrival_ask=payload.get("arrival_ask"),
    )
    return {"tagged": True}


@router.get("/execution/tca")
def execution_tca(request: Request):
    from .accounting import AttributionService

    db = database()
    principal(request, db, "research-read")
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "")
    if not path:
        raise HTTPException(503, "canonical_paper_ledger_not_configured")
    return run(AttributionService(db).transaction_costs, path)


@router.get("/attribution")
def attribution(request: Request):
    from .accounting import AttributionService

    db = database()
    principal(request, db, "research-read")
    path = os.getenv("OSIRIS_PAPER_EXECUTION_DB", "")
    if not path:
        raise HTTPException(503, "canonical_paper_ledger_not_configured")
    return run(AttributionService(db).report, path)


@router.post("/telemetry/collect")
def collect_peers(request: Request):
    from .peer_telemetry import collect

    db = database()
    principal(request, db, "operations")
    return run(
        collect, db, os.getenv("OSIRIS_P2P_METRICS_URL", "http://127.0.0.1:9090/peer-metrics")
    )


@router.get("/telemetry/peers")
def peers(request: Request):
    db = database()
    principal(request, db)
    return db.get("peer-telemetry", "latest") or {"available": False}


@router.post("/clock/measure")
def measure_clock(request: Request):
    import time

    from .clock import probe
    from .clock_ordering import ClockOrderGate, sample_from_measurement

    db = database()
    principal(request, db, "operations")
    host = os.getenv("OSIRIS_NTP_HOST", "")
    if not host:
        raise HTTPException(503, "clock_source_not_configured")
    measurement = run(probe, host)
    # Record the measurement in the drift gate: a probe whose result is only
    # returned leaves the gate (and drift-incident path) with no sample, so
    # excessive drift would never latch. The decision stays fail-closed and
    # unauthenticated; recording it is not independent-host evidence.
    sampled_at = time.time()
    decision = run(
        ClockOrderGate(db).record_sample,
        sample_from_measurement(measurement, sampled_at),
    )
    return {**measurement, "sampled_at": sampled_at, "decision": decision}


@router.get("/command-centre")
def command_centre(request: Request, response: Response):
    """#399 unified incident/alert/node-health/recovery view.

    Operations scope only (operator/security_admin via MFA session);
    viewer/analyst/risk_officer are denied. The caller's X-Trace-Id,
    when supplied, must be a valid trace id and is echoed on the
    response and in every section for correlation with stored traces.
    """
    from .command_centre import command_centre_snapshot, valid_trace_id

    db = database()
    actor = principal(request, db, "operations")
    supplied = request.headers.get("x-trace-id")
    try:
        trace_id = valid_trace_id(supplied) if supplied is not None else None
    except ValueError:
        raise HTTPException(422, "invalid_trace_id") from None
    payload = run(command_centre_snapshot, db, role=actor["role"],
                  trace_id=trace_id)
    response.headers["X-Trace-Id"] = payload["trace_id"]
    return dashboard_response(payload, request, response)


@router.get("/incidents/status")
def incident_status(request: Request, response: Response):
    from .incidents import IncidentService

    db = database()
    principal(request, db)
    response.headers["Cache-Control"] = "no-store"
    return run(IncidentService(db).status)


@router.post("/incidents/from-clock-drift")
def incident_from_clock_drift(request: Request, response: Response):
    from .clock_ordering import ClockOrderGate
    from .incidents import IncidentService

    db = database()
    actor = principal(request, db, "operations")
    response.headers["Cache-Control"] = "no-store"
    return run(IncidentService(db).open_from_drift, ClockOrderGate(db), actor["actor"])


@router.post("/incidents/open")
def incident_open(request: Request, response: Response, payload: dict = Body(...)):
    from .incidents import IncidentService

    db = database()
    actor = principal(request, db, "operations")
    response.headers["Cache-Control"] = "no-store"
    required = {"summary", "severity"}
    if set(payload) - {"summary", "severity", "peer_id"} or not required <= set(payload):
        raise HTTPException(422, "invalid_incident_request")
    return run(
        IncidentService(db).open_operator,
        actor["actor"],
        payload.get("summary"),
        payload.get("severity"),
        payload.get("peer_id"),
    )


@router.post("/incidents/{incident_id}/resolve")
def incident_resolve(
    incident_id: str, request: Request, response: Response, payload: dict = Body(...)
):
    from .clock_ordering import ClockOrderGate
    from .incidents import IncidentService

    db = database()
    actor = principal(request, db, "operations")
    response.headers["Cache-Control"] = "no-store"
    if set(payload) != {"reason"}:
        raise HTTPException(422, "invalid_incident_request")
    return run(
        IncidentService(db).resolve,
        incident_id,
        actor["actor"],
        payload.get("reason"),
        ClockOrderGate(db),
    )


@router.post("/incidents/paper-kill")
def incident_paper_kill(request: Request, response: Response):
    from .incidents import IncidentService

    db = database()
    principal(request, db, "operations")
    response.headers["Cache-Control"] = "no-store"
    return run(IncidentService(db).engage_paper_kill_switch)


@router.post("/models/{model_id}/predict-features")
def predict_features(model_id: str, request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "research-read")
    return run(
        ModelService(db).predict_from_store,
        model_id,
        payload.get("entity"),
        payload.get("as_of_ms"),
    )


@router.post("/models/promote")
def promote_model(request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "security")
    try:
        public_key = base64.b64decode(os.environ["OSIRIS_MODEL_REVIEW_PUBLIC_KEY"], validate=True)
    except (KeyError, ValueError):
        raise HTTPException(503, "model_review_key_not_configured") from None
    return run(ModelService(db).promote, payload, public_key)


@router.post("/secrets/{name}")
def set_secret(name: str, request: Request, payload: dict = Body(...)):
    db = database()
    principal(request, db, "security")
    if name.startswith("totp:"):
        raise HTTPException(403, "protected_identity_secret")
    if request.url.scheme != "https" and (
        not is_development_env()
        or request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}
    ):
        raise HTTPException(400, "tls_required_for_credentials")
    service = identities(db).secrets
    version = run(
        service.put, name, payload.get("value"), expected_version=payload.get("expected_version", 0)
    )
    return {"stored": True, "version": version}
