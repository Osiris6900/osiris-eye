"""Authenticated read-only admin API (issue #180).

Every route under ``/admin/`` enforces the canonical RBAC contract from
``admin_centre`` server-side. The outer bearer middleware in ``main.py``
exempts this prefix so this router's own fail-closed checks are the single
gate: no admin token configuration means 503, an unknown or missing token
means 401, and an authenticated role without the required permission means
403. Every attempt is recorded in the audit log, and every response passes
the secrets-hygiene scan before it leaves the process.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Request

from . import admin_centre
from .auth_throttle import (
    SHARED_AUTH_THROTTLE, credential_presented, request_peer,
)
from .admin_centre import AdminAuth
from .authorized_feeds import FeedAdapterRejection

router = APIRouter(prefix="/admin", tags=["admin"])


def _authorize(request: Request, permission: str) -> tuple[str, AdminAuth]:
    """Resolve the caller's role or raise; every decision is audited."""
    auth = AdminAuth.from_environment()
    if not auth.configured:
        admin_centre.AUDIT_LOG.record("unknown", permission, "deny", "admin_not_configured")
        raise HTTPException(status_code=503, detail="admin_not_configured")
    peer = request_peer(request)
    presented = credential_presented(request.headers.get("authorization", ""))
    retry_after = SHARED_AUTH_THROTTLE.retry_after(
        peer, now=time.time()) if presented else None
    if retry_after is not None:
        # Locked out after repeated failures (#373): refuse even a
        # correct role credential so the lockout is not a validity
        # oracle. Shared with the other credential surfaces.
        admin_centre.AUDIT_LOG.record(
            "unknown", permission, "deny", "admin_authentication_throttled"
        )
        raise HTTPException(
            status_code=429, detail="admin_authentication_throttled",
            headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
        )
    role = auth.resolve(request.headers.get("authorization", ""))
    if role is None:
        if presented:
            SHARED_AUTH_THROTTLE.record_failure(peer, now=time.time())
        admin_centre.AUDIT_LOG.record(
            "unknown", permission, "deny", "admin_authentication_required"
        )
        raise HTTPException(status_code=401, detail="admin_authentication_required")
    SHARED_AUTH_THROTTLE.record_success(peer)
    if not admin_centre.authorize(role, permission, authenticated=True):
        admin_centre.AUDIT_LOG.record(role, permission, "deny", "admin_permission_denied")
        raise HTTPException(status_code=403, detail="admin_permission_denied")
    admin_centre.AUDIT_LOG.record(role, permission, "allow")
    return role, auth


def _respond(payload: dict[str, Any], auth: AdminAuth, role: str, action: str) -> dict[str, Any]:
    """Defense-in-depth: never let a credential-shaped value leave the API."""
    violations = admin_centre.scan_payload(payload, auth.secrets())
    if violations:
        admin_centre.AUDIT_LOG.record(
            role, action, "deny", "admin_response_redacted:" + ",".join(violations[:3])
        )
        raise HTTPException(status_code=500, detail="admin_response_redacted")
    return payload


def _outbox_counts() -> dict[str, Any]:
    """Read-only outbox counts when an outbox database is configured.

    Never creates the database file as a side effect of a GET."""
    path = os.getenv(admin_centre.OUTBOX_PATH_ENV, "")
    if not path.strip():
        return {"configured": False}
    if not Path(path).exists():
        return {"configured": True, "available": False}
    try:
        from .observation_outbox import ObservationOutbox

        summary = ObservationOutbox(path).message_status()
    except (OSError, sqlite3.Error, ValueError):
        return {"configured": True, "available": False}
    return {
        "configured": True,
        "available": True,
        "delivered_meaning": "local_node_process_not_remote_receipt",
        **summary,
    }


def _identity_registry() -> dict[str, Any]:
    """Read enrolled nodes when a registry file already exists.

    Never creates the database. An unset path uses the same default as
    ``P2PIdentityRegistry``.
    """
    return admin_centre.read_enrolled_identity_registry(
        admin_centre.resolve_identity_db_path()
    )


def _network_snapshot() -> dict[str, Any]:
    return admin_centre.network_status(
        outbox_counts=_outbox_counts(),
        identity_registry=_identity_registry(),
    )


def _snapshots() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Full snapshot set for routes that project all of it.

    Monitoring/operations must not use this: they discard the feeds and
    risk snapshots, and a health-only caller must not trigger the paper
    ledger replay for a paper view that is withheld anyway.
    """
    network = _network_snapshot()
    feeds = admin_centre.feeds_status()
    paper = admin_centre.paper_status()
    risk = admin_centre.risk_status(feeds, network, paper)
    admin_centre.evaluate_alerts(admin_centre.ALERTS, risk)
    return network, feeds, paper, risk


def _network_and_maybe_paper(
    role: str, audit_reason: str,
) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
    """Network snapshot, plus paper only when the role may read it.

    The paper snapshot is never computed for a denied caller, so the
    withheld view cannot contain balances and does not depend on
    paper-ledger health. The read_research decision is audited either way.
    """
    paper_allowed = admin_centre.authorize(role, "read_research", authenticated=True)
    admin_centre.AUDIT_LOG.record(
        role, "read_research", "allow" if paper_allowed else "deny", audit_reason,
    )
    network = _network_snapshot()
    paper = admin_centre.paper_status() if paper_allowed else None
    return network, paper, paper_allowed


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_health")
    network, feeds, paper, risk = _snapshots()
    payload = {
        "schema": admin_centre.OVERVIEW_SCHEMA,
        "generated_at": network["generated_at"],
        "service": "osiris-quant-api",
        "api_version": request.app.version,
        "role": role,
        "roles_configured": list(auth.roles),
        "ingestion_enabled": network["ingestion_enabled"],
        "feeds": {
            "adapter_count": feeds["adapter_count"],
            "suspended_count": feeds["suspended_count"],
            "stale_review_count": feeds["stale_review_count"],
        },
        "paper_initialized": paper["initialized"],
        "active_alert_count": len(admin_centre.ALERTS.active()),
        "risk_flag_count": risk["flag_count"],
        "peer_health": (
            network["peer_health"]["status"]
            if network.get("peer_health", {}).get("status") in {
                "unavailable", "enrolled_registry",
            }
            else "unavailable"
        ),
        "enrolled_peer_count": (
            network["peer_health"]["peer_count"]
            if network.get("peer_health", {}).get("status") == "enrolled_registry"
            and type(network["peer_health"].get("peer_count")) is int
            else None
        ),
        "outbox_pending": (
            network["outbox"]["pending"]
            if isinstance(network.get("outbox"), dict)
            and network["outbox"].get("available") is True
            and isinstance(network["outbox"].get("pending"), int)
            else None
        ),
        "live_trading_authorized": False,
    }
    return _respond(payload, auth, role, "read_health")


@router.get("/network/status")
def network_status(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_health")
    payload = _network_snapshot()
    return _respond(payload, auth, role, "read_health")


@router.get("/feeds/status")
def feeds_status(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_health")
    payload = admin_centre.feeds_status()
    return _respond(payload, auth, role, "read_health")


@router.get("/paper/status")
def paper_status(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_research")
    payload = admin_centre.paper_status()
    return _respond(payload, auth, role, "read_research")


@router.get("/paper")
def paper_trading(request: Request) -> dict[str, Any]:
    """Paper positions, open and recent orders, marked exposure, and risk limits.

    Read-only and paper-only. This route does not place, cancel, or amend an
    order, and it does not change a kill switch or a risk limit.
    """
    role, auth = _authorize(request, "read_research")
    paper = admin_centre.paper_status()
    risk = admin_centre.risk_status(paper=paper)
    payload = admin_centre.paper_trading_status(
        paper, risk, ingestion_enabled=admin_centre.ingestion_enabled(),
    )
    return _respond(payload, auth, role, "read_research")


@router.get("/monitoring")
def monitoring(request: Request) -> dict[str, Any]:
    """Peer and node health for every reader; paper numbers need read_research.

    The paper snapshot is not passed into the projection when the caller lacks
    ``read_research``, so a denied response cannot contain balances or symbols.
    """
    role, auth = _authorize(request, "read_health")
    network, paper, paper_allowed = _network_and_maybe_paper(role, "monitoring_paper")
    payload = admin_centre.monitoring_status(network, paper, paper_allowed=paper_allowed)
    return _respond(payload, auth, role, "read_health")


@router.get("/operations")
def operations(request: Request) -> dict[str, Any]:
    """Per-node status for every reader; paper positions and loss gate need read_research.

    The paper snapshot is dropped before projection when the caller lacks
    ``read_research``. This route does not change ingestion, the paper halt,
    or any order.
    """
    role, auth = _authorize(request, "read_health")
    network, paper, paper_allowed = _network_and_maybe_paper(role, "operations_paper")
    payload = admin_centre.operations_status(network, paper, paper_allowed=paper_allowed)
    return _respond(payload, auth, role, "read_health")


@router.get("/risk/status")
def risk_status(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_research")
    _, _, _, risk = _snapshots()
    return _respond(risk, auth, role, "read_research")


@router.get("/alerts")
def alerts(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_health")
    network, _, _, risk = _snapshots()
    recorded = admin_centre.sync_durable_alerts(risk)
    payload = {
        "schema": "osiris.admin_alert_list.v1",
        "generated_at": network["generated_at"],
        **recorded,
    }
    return _respond(payload, auth, role, "read_health")


@router.post("/alerts/{alert_id}/ack")
def ack_alert(request: Request, alert_id: str) -> dict[str, Any]:
    role, auth = _authorize(request, "ack_alert")
    try:
        alert = admin_centre.acknowledge_durable_alert(alert_id, role)
    except admin_centre.AlertStoreError:
        admin_centre.AUDIT_LOG.record(role, "ack_alert", "deny", "alert_store_unavailable")
        raise HTTPException(status_code=503, detail="alert_store_unavailable")
    if alert is None:
        admin_centre.AUDIT_LOG.record(role, "ack_alert", "deny", "alert_not_found")
        raise HTTPException(status_code=404, detail="alert_not_found")
    return _respond({"acknowledged": True, "alert": alert}, auth, role, "ack_alert")


@router.post("/network/kill-switch")
def kill_switch(request: Request, payload: dict = Body(...)) -> dict[str, Any]:
    role, auth = _authorize(request, "activate_kill_switch")
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        admin_centre.AUDIT_LOG.record(
            role, "activate_kill_switch", "deny", "kill_switch_state_invalid"
        )
        raise HTTPException(status_code=422, detail="kill_switch_state_invalid")
    admin_centre.set_ingestion_enabled(enabled)
    admin_centre.AUDIT_LOG.record(
        role, "activate_kill_switch", "allow", f"ingestion_enabled={enabled}"
    )
    body = {
        "schema": "osiris.admin_kill_switch.v1",
        "ingestion_enabled": enabled,
        "kill_switch_env": admin_centre.ENABLE_ENV,
        "live_trading_authorized": False,
    }
    return _respond(body, auth, role, "activate_kill_switch")


@router.post("/feeds/{adapter_id}/revoke")
def revoke_feed(request: Request, adapter_id: str) -> dict[str, Any]:
    role, auth = _authorize(request, "revoke_peer")
    try:
        result = admin_centre.revoke_feed_adapter(adapter_id)
    except FeedAdapterRejection:
        admin_centre.AUDIT_LOG.record(
            role, "revoke_peer", "deny", f"adapter_not_registered:{adapter_id}"
        )
        raise HTTPException(status_code=404, detail="adapter_not_registered")
    admin_centre.AUDIT_LOG.record(role, "revoke_peer", "allow", f"adapter={adapter_id}")
    result["schema"] = "osiris.admin_feed_revocation.v1"
    return _respond(result, auth, role, "revoke_peer")


@router.get("/audit")
def audit(request: Request) -> dict[str, Any]:
    role, auth = _authorize(request, "read_audit")
    payload = {
        "schema": "osiris.admin_audit_log.v1",
        "entries": admin_centre.AUDIT_LOG.recent(100),
        "storage": "process_memory_bounded_1000",
        "erase_audit": "denied_for_all_roles",
    }
    return _respond(payload, auth, role, "read_audit")
