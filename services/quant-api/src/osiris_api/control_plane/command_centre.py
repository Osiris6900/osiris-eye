"""#399 unified operational command centre (read-only, paper-only).

Aggregates only state actually recorded in the control-plane store:
open incidents / kill latch / quarantined peers / clock decisions
(``IncidentService``), undelivered alert and trace records from the
telemetry outbox, request metrics, and the latest local peer-telemetry
snapshot. Absent records are reported as ``unknown`` -- never as
healthy -- and malformed stored telemetry fails closed instead of
being silently dropped. Every section carries the same correlation
``trace_id`` so an operator can join this view to stored traces.

This is a local, single-store projection. It is not a deployed
dashboard, not independent-host evidence, and it authorizes nothing:
``live_trading_authorized`` stays ``False`` and recovery is reported
as recorded state only (RTO/RPO are ``None`` until measured).
"""

from __future__ import annotations

import math
import re
import secrets
import time

from .database import Database, identifier
from .incidents import IncidentService
from .peer_telemetry import observation_from_report

OPERATOR_ROLES = frozenset({"operator", "security_admin"})
_TRACE_ID = re.compile(r"[0-9a-f]{32}\Z")
_MAX_ROWS = 1000
# Peer telemetry older than this is stale, not "recorded": an ancient
# snapshot must never let the centre report no_known_incidents.
PEER_TELEMETRY_MAX_AGE_MS = 300_000
_PEER_TELEMETRY_MAX_FUTURE_MS = 60_000
_SPAN_KEYS = {"traceId", "spanId", "name", "startTimeUnixNano",
              "endTimeUnixNano", "attributes", "status"}
_SPAN_ID = re.compile(r"[0-9a-f]{16}\Z")


def valid_trace_id(value: object) -> str:
    if not isinstance(value, str) or not _TRACE_ID.fullmatch(value) \
            or value == "0" * 32:
        raise ValueError("invalid_trace_id")
    return value


def _telemetry(db: Database) -> tuple[list[dict], list[dict]]:
    alerts, traces = [], []
    rows = db.list("telemetry-outbox", limit=_MAX_ROWS)
    if len(rows) >= _MAX_ROWS:
        # A full page may be truncated: pending counts / corrupt rows
        # beyond it would be silently hidden. Fail closed instead of
        # understating pending alerts.
        raise ValueError("command_centre_telemetry_truncated")
    for row in rows:
        value = row["value"]
        if not isinstance(value, dict) or set(value) != {"kind", "payload", "delivered"} \
                or type(value["delivered"]) is not bool \
                or not isinstance(value["payload"], dict):
            raise ValueError("command_centre_telemetry_corrupt")
        payload = value["payload"]
        if value["kind"] == "alert":
            if set(payload) != {"component", "code", "severity", "window"} \
                    or payload["severity"] not in {"warning", "critical"} \
                    or type(payload["window"]) is not int or payload["window"] < 0:
                raise ValueError("command_centre_telemetry_corrupt")
            try:
                identifier(payload["component"])
                identifier(payload["code"])
            except ValueError:
                raise ValueError("command_centre_telemetry_corrupt") from None
            alerts.append({**payload, "delivered": value["delivered"],
                           "alert_id": row["id"]})
        elif value["kind"] == "trace":
            try:
                trace_id = valid_trace_id(payload.get("traceId"))
                name = identifier(payload.get("name"))
            except ValueError:
                raise ValueError("command_centre_telemetry_corrupt") from None
            # Exact OTLP span shape the observability writer emits;
            # a span missing ids/timestamps is corrupt, not a trace.
            if set(payload) != _SPAN_KEYS \
                    or not isinstance(payload["spanId"], str) \
                    or not _SPAN_ID.fullmatch(payload["spanId"]) \
                    or payload["spanId"] == "0" * 16 \
                    or not isinstance(payload["attributes"], list) \
                    or not isinstance(payload["status"], dict) \
                    or not all(isinstance(payload[k], str)
                               and payload[k].isascii()
                               and payload[k].isdigit()
                               and len(payload[k]) <= 20
                               for k in ("startTimeUnixNano",
                                         "endTimeUnixNano")) \
                    or int(payload["endTimeUnixNano"]) \
                    < int(payload["startTimeUnixNano"]):
                raise ValueError("command_centre_telemetry_corrupt")
            if trace_id != row["id"]:
                raise ValueError("command_centre_telemetry_corrupt")
            traces.append({"trace_id": trace_id, "name": name,
                           "delivered": value["delivered"]})
        else:
            raise ValueError("command_centre_telemetry_corrupt")
    alerts.sort(key=lambda a: (a["component"], a["code"], a["window"]))
    traces.sort(key=lambda t: t["trace_id"])
    return alerts, traces


def _node_health(db: Database, incidents: dict, now: float) -> dict:
    stored = db.get("peer-telemetry", "latest")
    if stored is None:
        peer = {"state": "unknown", "reason": "peer_telemetry_not_recorded",
                "observation": None, "captured_ms": None, "age_ms": None,
                "max_age_ms": PEER_TELEMETRY_MAX_AGE_MS}
    else:
        value = stored["value"] if isinstance(stored.get("value"), dict) else {}
        captured = value.get("captured_ms")
        try:
            observation = observation_from_report(value.get("report"))
        except (ValueError, TypeError, AttributeError, KeyError):
            observation = None
        if observation is None or type(captured) is not int or captured < 0:
            peer = {"state": "unknown", "reason": "peer_telemetry_invalid",
                    "observation": None, "captured_ms": None, "age_ms": None,
                    "max_age_ms": PEER_TELEMETRY_MAX_AGE_MS}
        else:
            age_ms = int(now * 1000) - captured
            if age_ms < -_PEER_TELEMETRY_MAX_FUTURE_MS:
                peer = {"state": "unknown",
                        "reason": "peer_telemetry_from_future",
                        "observation": None, "captured_ms": captured,
                        "age_ms": age_ms,
                        "max_age_ms": PEER_TELEMETRY_MAX_AGE_MS}
            elif age_ms > PEER_TELEMETRY_MAX_AGE_MS:
                peer = {"state": "stale", "reason": "peer_telemetry_stale",
                        "observation": observation, "captured_ms": captured,
                        "age_ms": age_ms,
                        "max_age_ms": PEER_TELEMETRY_MAX_AGE_MS}
            else:
                peer = {"state": "recorded", "reason": None,
                        "observation": observation, "captured_ms": captured,
                        "age_ms": max(age_ms, 0),
                        "max_age_ms": PEER_TELEMETRY_MAX_AGE_MS}
    metrics = {}
    metric_rows = db.list("metrics", limit=_MAX_ROWS)
    if len(metric_rows) >= _MAX_ROWS:
        raise ValueError("command_centre_telemetry_truncated")
    for row in metric_rows:
        value = row["value"]
        duration = value.get("duration_ms") if isinstance(value, dict) \
            else None
        try:
            duration_finite = type(duration) in (int, float) \
                and math.isfinite(duration)
        except OverflowError:  # huge int stored metric is corrupt, not a crash
            duration_finite = False
        if not isinstance(value, dict) or set(value) != {"count", "duration_ms"} \
                or type(value["count"]) is not int or value["count"] < 0 \
                or not duration_finite \
                or value["duration_ms"] < 0:
            raise ValueError("command_centre_telemetry_corrupt")
        metrics[row["id"]] = value
    return {
        "peer_telemetry": peer,
        "clock_decisions": incidents["clock_decisions"],
        "quarantined_peers": incidents["quarantined_peers"],
        "request_metrics": metrics,
        "independent_host_verified": False,
    }


def command_centre_snapshot(db: Database, *, role: str,
                            trace_id: str | None = None,
                            clock=time.time) -> dict:
    """RBAC-gated unified view. Only operator roles may read it."""
    if role not in OPERATOR_ROLES:
        raise ValueError("permission_denied")
    if not isinstance(db, Database):
        raise ValueError("invalid_command_centre_store")
    correlation = valid_trace_id(trace_id) if trace_id is not None \
        else secrets.token_hex(16)
    now = clock()
    try:
        clock_finite = type(now) in (int, float) and math.isfinite(now)
    except OverflowError:  # huge int clock is invalid, never a crash
        clock_finite = False
    if not clock_finite or now < 0:
        raise ValueError("invalid_command_centre_clock")
    incidents = IncidentService(db).status()
    alerts, traces = _telemetry(db)
    node = _node_health(db, incidents, float(now))
    pending_alerts = [a for a in alerts if not a["delivered"]]
    open_incidents = incidents["open_incidents"]
    critical = bool(
        incidents["kill_switch_latched"]
        or any(i["severity"] == "critical" for i in open_incidents)
        or any(a["severity"] == "critical" for a in pending_alerts))
    degraded = bool(
        open_incidents or pending_alerts or incidents["quarantined_peers"]
        or any(not d["admitted"] for d in incidents["clock_decisions"])
        or node["peer_telemetry"]["state"] != "recorded")
    overall = "critical" if critical else "degraded" if degraded \
        else "no_known_incidents"
    recovery_state = (
        "kill_switch_latched" if incidents["kill_switch_latched"]
        else "incident_open" if open_incidents
        else "no_open_incidents_recorded")
    return {
        "schema": "osiris.command_centre.v1",
        "generated_at": float(now),
        "role": role,
        "trace_id": correlation,
        "overall_status": overall,
        "incidents": {
            "trace_id": correlation,
            "open": open_incidents,
            "open_count": len(open_incidents),
            "kill_switch_latched": incidents["kill_switch_latched"],
            "evidence_level": incidents["evidence_level"],
        },
        "alerts": {
            "trace_id": correlation,
            "pending": pending_alerts[:50],
            "pending_count": len(pending_alerts),
            "delivered_count": len(alerts) - len(pending_alerts),
        },
        "node_health": {"trace_id": correlation, **node},
        "recovery": {
            "trace_id": correlation,
            "state": recovery_state,
            "paper_kill_switch_released": False,
            "rto_seconds": None,
            "rpo_seconds": None,
            "independent_host_verified": False,
            "independent_operator_accepted": False,
        },
        "traces": {
            "trace_id": correlation,
            "stored_trace_ids": [t["trace_id"] for t in traces[:20]],
            "stored_count": len(traces),
            "pending_delivery_count":
                sum(1 for t in traces if not t["delivered"]),
        },
        "live_trading_authorized": False,
        "independent_host_verified": False,
    }
