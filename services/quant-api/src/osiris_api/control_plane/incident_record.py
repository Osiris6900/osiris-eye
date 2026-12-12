"""Read-only incident record for the operational command centre.

The view correlates an incident chain with a stored node-health snapshot.
It does not open, resolve, or otherwise write incidents, and it does not
read or write the paper ledger. Missing or stale health evidence stays
``unknown`` or ``degraded``. This process never reports that evidence as
healthy, never records an operator sign-off, and refuses to serve the view
unless live execution is disabled.

Callers must already hold a stored IAM role grant that includes ``read``.
A bearer token or session whose role was not granted fails closed.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .database import Database, canonical, identifier
from .identity import (
    KNOWN_ROLES,
    ROLE_GRANT_MISSING,
    ROLE_GRANTS,
    ROLE_NOT_GRANTED,
    _parse_granted_roles,
)
from .incidents import EVIDENCE, HEADS, IncidentService, _check_entry

RECORD_SCHEMA = "osiris.incident_record.v1"
LIST_SCHEMA = "osiris.incident_record_list.v1"
HEALTH_SCHEMA = "osiris.incident_node_health.v1"
HEALTH_SNAPSHOTS = "node-health-snapshots"
HEALTH_SNAPSHOT_MAX_AGE_SECONDS = 300
MAX_TIMESTAMP = 253_402_300_799
HEALTH_STATES = frozenset({"unknown", "degraded"})
STATUSES = frozenset({"open", "resolved"})
SEVERITIES = frozenset({"warning", "critical"})
SUBSYSTEMS = frozenset({"clock", "peer", "control"})
SOURCE_STATES = frozenset({"observed", "unavailable", "absent"})
LIST_FILTER_NAMES = frozenset({
    "status", "severity", "subsystem", "updated_after", "updated_before",
})
SNAPSHOT_KEYS = frozenset({
    "snapshot_id",
    "subsystem",
    "node_id",
    "observed_at",
    "source_state",
    "authenticated_or_attested",
})
RECORD_KEYS = frozenset({
    "affected_subsystem",
    "audit_trail",
    "evidence_level",
    "incident_id",
    "independent_operator_accepted",
    "kill_latched",
    "live_execution_enabled",
    "live_trading_authorized",
    "node_health",
    "node_id",
    "opened_at",
    "operator_signoff",
    "operator_signoff_authority",
    "operator_signoff_required",
    "paper_kill_switch_released",
    "peer_quarantined",
    "read_only",
    "schema",
    "severity",
    "source",
    "status",
    "summary",
    "updated_at",
})
_TIMESTAMP = re.compile(r"^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,6})?$")
_UNREADABLE = object()


def health_snapshot_id(subsystem: str, node_id: str) -> str:
    """Document id for one subsystem and node. An empty node id is ``unscoped``."""
    if subsystem not in SUBSYSTEMS or not isinstance(node_id, str):
        raise ValueError("invalid_health_snapshot")
    node = "unscoped" if node_id == "" else identifier(node_id)
    return identifier(f"{subsystem}:{node}")


def serialize_incident_record(document: dict) -> str:
    """Canonical JSON. The same document always produces the same bytes."""
    if not isinstance(document, dict):
        raise ValueError("invalid_incident_record")
    return canonical(document).decode()


def normalize_filters(raw: Mapping[str, object] | None) -> dict:
    """Accept only known filters. Unknown names and values fail closed."""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping) or isinstance(raw, (str, bytes)):
        raise ValueError("invalid_filter")
    if set(raw) - LIST_FILTER_NAMES:
        raise ValueError("unknown_filter")
    filters: dict = {}
    if "status" in raw:
        if raw["status"] not in STATUSES:
            raise ValueError("unknown_filter_value")
        filters["status"] = raw["status"]
    if "severity" in raw:
        if raw["severity"] not in SEVERITIES:
            raise ValueError("unknown_filter_value")
        filters["severity"] = raw["severity"]
    if "subsystem" in raw:
        if raw["subsystem"] not in SUBSYSTEMS:
            raise ValueError("unknown_filter_value")
        filters["subsystem"] = raw["subsystem"]
    if "updated_after" in raw:
        filters["updated_after"] = _timestamp(raw["updated_after"])
    if "updated_before" in raw:
        filters["updated_before"] = _timestamp(raw["updated_before"])
    if (
        "updated_after" in filters
        and "updated_before" in filters
        and filters["updated_after"] > filters["updated_before"]
    ):
        raise ValueError("invalid_timestamp_window")
    return filters


def granted_roles(db: Database, actor: object) -> list[str] | None:
    """Stored enrollment grant. Missing or corrupt grants are not authority."""
    if not isinstance(db, Database) or not isinstance(actor, str):
        return None
    try:
        identifier(actor)
        row = db.get(ROLE_GRANTS, actor)
    except (OSError, sqlite3.Error, ValueError):
        return None
    if not isinstance(row, dict):
        return None
    try:
        return _parse_granted_roles(canonical(row["value"]).decode())
    except (TypeError, ValueError):
        return None


def classify_node_health(
    body: object,
    *,
    snapshot_id: str,
    subsystem: str,
    node_id: str,
    now: object,
) -> dict:
    """Map one stored snapshot to unknown or degraded. Never healthy."""
    evaluated_at = _real_timestamp(now, "invalid_view_clock")
    ref = {
        "collection": HEALTH_SNAPSHOTS,
        "snapshot_id": snapshot_id,
        "observed_at": None,
    }
    if body is None:
        return _health("unknown", "health_snapshot_missing", evaluated_at, None)
    if body is _UNREADABLE or not isinstance(body, dict) or set(body) != SNAPSHOT_KEYS:
        return _health("unknown", "health_snapshot_unreadable", evaluated_at, ref)
    if (
        body["snapshot_id"] != snapshot_id
        or body["subsystem"] != subsystem
        or body["node_id"] != node_id
        or body["source_state"] not in SOURCE_STATES
        or type(body["authenticated_or_attested"]) is not bool
    ):
        return _health("unknown", "health_snapshot_unreadable", evaluated_at, ref)
    observed = body["observed_at"]
    if not _is_timestamp(observed):
        return _health("unknown", "health_snapshot_unreadable", evaluated_at, ref)
    ref = dict(ref)
    ref["observed_at"] = observed
    age = evaluated_at - observed
    if age < 0 or age > HEALTH_SNAPSHOT_MAX_AGE_SECONDS:
        return _health("degraded", "health_snapshot_stale", evaluated_at, ref)
    if body["source_state"] != "observed":
        return _health("degraded", "health_source_unavailable", evaluated_at, ref)
    if body["authenticated_or_attested"] is True:
        return _health("degraded", "health_attestation_not_accepted", evaluated_at, ref)
    return _health("degraded", "health_source_unattested", evaluated_at, ref)


class IncidentRecordView:
    """Read incident chains and health snapshots. The methods only SELECT."""

    def __init__(self, db: Database, *, clock=time.time):
        if not isinstance(db, Database) or not callable(clock):
            raise ValueError("invalid_incident_record_view")
        self.db = db
        self.clock = clock

    def get(self, incident_id: object) -> dict:
        incident_id = identifier(incident_id)
        _guard_live()
        with self._read_only() as conn:
            chain = self._chain(conn, incident_id)
            record = self._record(conn, chain)
        return record

    def list_records(self, filters: Mapping[str, object] | None = None) -> dict:
        chosen = normalize_filters(filters)
        _guard_live()
        with self._read_only() as conn:
            records = []
            for incident_id in self._head_ids(conn):
                record = self._record(conn, self._chain(conn, incident_id))
                if _selected(record, chosen):
                    records.append(record)
        records.sort(key=lambda item: item["incident_id"])
        document = {
            "schema": LIST_SCHEMA,
            "live_execution_enabled": False,
            "operator_signoff": None,
            "operator_signoff_authority": "human",
            "operator_signoff_required": True,
            "read_only": True,
            "record_count": len(records),
            "records": records,
        }
        if document["record_count"] != len(document["records"]):
            raise ValueError("incident_record_corrupt")
        return document

    def _record(self, conn, chain: list[dict]) -> dict:
        if not chain or chain[0]["kind"] != "opened":
            raise ValueError("incident_record_corrupt")
        head = chain[-1]
        if head["kind"] not in {"opened", "resolved"}:
            raise ValueError("incident_record_corrupt")
        if any(
            entry["live_trading_authorized"] is not False
            or entry["independent_operator_accepted"] is not False
            or entry["paper_kill_switch_released"] is not False
            or entry["evidence_level"] != EVIDENCE
            for entry in chain
        ):
            raise ValueError("incident_record_corrupt")
        subsystem = _subsystem(head)
        node_id = head["peer_id"]
        snapshot_key = health_snapshot_id(subsystem, node_id)
        health = classify_node_health(
            self._snapshot(conn, snapshot_key),
            snapshot_id=snapshot_key,
            subsystem=subsystem,
            node_id=node_id,
            now=self._now(),
        )
        record = {
            "schema": RECORD_SCHEMA,
            "incident_id": head["incident_id"],
            "severity": head["severity"],
            "status": "open" if head["kind"] == "opened" else "resolved",
            "source": head["source"],
            "summary": head["summary"],
            "opened_at": chain[0]["recorded_at"],
            "updated_at": head["recorded_at"],
            "affected_subsystem": subsystem,
            "node_id": node_id,
            "kill_latched": head["kill_latched"],
            "peer_quarantined": head["peer_quarantined"],
            "node_health": health,
            "audit_trail": [_audit(entry) for entry in chain],
            "operator_signoff_required": True,
            "operator_signoff": None,
            "operator_signoff_authority": "human",
            "live_execution_enabled": False,
            "live_trading_authorized": False,
            "independent_operator_accepted": False,
            "paper_kill_switch_released": False,
            "evidence_level": EVIDENCE,
            "read_only": True,
        }
        if set(record) != RECORD_KEYS or record["live_execution_enabled"] is not False:
            raise ValueError("incident_record_corrupt")
        if record["operator_signoff"] is not None or record["operator_signoff_required"] is not True:
            raise ValueError("incident_record_corrupt")
        if health["state"] not in HEALTH_STATES or health["state"] == "healthy":
            raise ValueError("incident_record_corrupt")
        return record

    def _now(self) -> int | float:
        now = self.clock()
        return _real_timestamp(now, "invalid_view_clock")

    def _head_ids(self, conn) -> list[str]:
        rows = conn.execute(
            "SELECT id, body FROM cp_documents WHERE collection=? ORDER BY id",
            (HEADS,),
        ).fetchall()
        identifiers = []
        for row in rows:
            entry = _check_entry(_json_object(row["body"]))
            if row["id"] != entry["incident_id"]:
                raise ValueError("incident_record_corrupt")
            identifiers.append(entry["incident_id"])
        return identifiers

    def _chain(self, conn, incident_id: str) -> list[dict]:
        service = IncidentService(self.db, clock=self.clock)
        return service._chain(conn, incident_id)

    def _snapshot(self, conn, snapshot_id: str):
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection=? AND id=?",
            (HEALTH_SNAPSHOTS, snapshot_id),
        ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["body"])
        except (json.JSONDecodeError, TypeError, ValueError):
            return _UNREADABLE

    @contextmanager
    def _read_only(self):
        uri = Path(self.db.path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            yield conn
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()


def install(router) -> None:
    """Attach the read-only routes to the already-constructed control-plane router."""
    if getattr(router, "_osiris_incident_records", False):
        return
    router.add_api_route(
        "/incidents/records",
        list_incident_records,
        methods=["GET"],
        name="incident_record_list",
    )
    router.add_api_route(
        "/incidents/records/{incident_id}",
        get_incident_record,
        methods=["GET"],
        name="incident_record_get",
    )
    router._osiris_incident_records = True


def list_incident_records(request: Request):
    def run():
        db = _prepare(request)
        filters = normalize_filters(_query_map(request))
        return IncidentRecordView(db).list_records(filters)

    return _respond(run)


def get_incident_record(incident_id: str, request: Request):
    def run():
        db = _prepare(request)
        if _query_map(request):
            raise ValueError("unknown_filter")
        return IncidentRecordView(db).get(incident_id)

    return _respond(run)


def _respond(function):
    try:
        payload = function()
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "request_rejected"
        return _json({"detail": detail}, exc.status_code)
    except ValueError as exc:
        code = str(exc)
        status = 404 if code == "incident_not_found" else 422
        return _json({"detail": code}, status)
    except (OSError, sqlite3.Error):
        return _json({"detail": "dependent_service_unavailable"}, 503)
    return _json(payload, 200)


def _json(payload, status_code: int) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


def _prepare(request: Request) -> Database:
    from .api import database

    db = database()
    _authorize(request, db)
    return db


def _authorize(request: Request, db: Database) -> dict:
    from .api import SCOPES, principal

    actor = principal(request, db, "read")
    role = actor.get("role") if isinstance(actor, dict) else None
    if not isinstance(role, str) or role not in KNOWN_ROLES or "read" not in SCOPES.get(role, ()):
        raise HTTPException(403, "permission_denied")
    granted = granted_roles(db, actor.get("actor"))
    if not granted:
        raise HTTPException(403, ROLE_GRANT_MISSING)
    if role not in granted:
        raise HTTPException(403, ROLE_NOT_GRANTED)
    return actor


def _query_map(request: Request) -> dict[str, str]:
    found: dict[str, str] = {}
    for key in request.query_params:
        values = request.query_params.getlist(key)
        if not isinstance(key, str) or len(values) != 1 or not isinstance(values[0], str):
            raise ValueError("invalid_filter")
        if key in found:
            raise ValueError("invalid_filter")
        found[key] = values[0]
    return found


def _guard_live() -> None:
    from osiris_api.paper_execution import LIVE_EXECUTION_ENABLED

    if LIVE_EXECUTION_ENABLED is not False:
        raise ValueError("live_execution_refused")


def _subsystem(entry: dict) -> str:
    if entry["source"] == "clock_drift":
        return "clock"
    if entry["source"] == "operator" and entry["peer_id"]:
        return "peer"
    if entry["source"] == "operator" and entry["peer_id"] == "":
        return "control"
    raise ValueError("incident_record_corrupt")


def _audit(entry: dict) -> dict:
    return {
        "seq": entry["seq"],
        "kind": entry["kind"],
        "actor": entry["actor"],
        "reason": entry["reason"],
        "recorded_at": entry["recorded_at"],
        "previous_sha256": entry["previous_sha256"],
        "entry_sha256": entry["entry_sha256"],
    }


def _health(state: str, reason: str, evaluated_at: float, snapshot_ref: dict | None) -> dict:
    if state not in HEALTH_STATES:
        raise ValueError("incident_record_corrupt")
    document = {
        "schema": HEALTH_SCHEMA,
        "state": state,
        "reason": reason,
        "evaluated_at": evaluated_at,
        "max_age_seconds": HEALTH_SNAPSHOT_MAX_AGE_SECONDS,
        "snapshot_ref": snapshot_ref,
    }
    if document["state"] == "healthy" or "healthy" in document["reason"]:
        raise ValueError("incident_record_corrupt")
    return document


def _selected(record: dict, filters: dict) -> bool:
    if "status" in filters and record["status"] != filters["status"]:
        return False
    if "severity" in filters and record["severity"] != filters["severity"]:
        return False
    if "subsystem" in filters and record["affected_subsystem"] != filters["subsystem"]:
        return False
    updated = record["updated_at"]
    if "updated_after" in filters and updated < filters["updated_after"]:
        return False
    if "updated_before" in filters and updated > filters["updated_before"]:
        return False
    return True


def _timestamp(value: object) -> int | float:
    if isinstance(value, str):
        if _TIMESTAMP.fullmatch(value) is None:
            raise ValueError("invalid_timestamp")
        value = float(value) if "." in value else int(value)
    return _real_timestamp(value, "invalid_timestamp")


def _real_timestamp(value: object, code: str) -> int | float:
    if type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(code)
    if not 0 <= value <= MAX_TIMESTAMP:
        raise ValueError(code)
    return value


def _is_timestamp(value: object) -> bool:
    return (
        type(value) in (int, float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= MAX_TIMESTAMP
    )


def _json_object(raw: object) -> dict:
    try:
        body = json.loads(raw) if isinstance(raw, str) else None
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("incident_record_corrupt") from exc
    if not isinstance(body, dict):
        raise ValueError("incident_record_corrupt")
    return body
