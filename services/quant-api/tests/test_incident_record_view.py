"""Read-only incident records. Grants, health, and live execution fail closed.

Injected clocks only. Operator sign-off is not claimed and live execution stays
off. A code change here is not release acceptance.
"""

import base64
import json
import os
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.control_plane.api import router
from osiris_api.control_plane.clock_ordering import ClockOrderGate
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import (
    ROLE_GRANT_MISSING,
    ROLE_GRANTS,
    ROLE_NOT_GRANTED,
    totp,
)
from osiris_api.control_plane.incident_record import (
    HEALTH_SNAPSHOTS,
    IncidentRecordView,
    classify_node_health,
    health_snapshot_id,
    normalize_filters,
    serialize_incident_record,
)
from osiris_api.control_plane.incidents import IncidentService
from osiris_api.paper_execution import LIVE_EXECUTION_ENABLED

LIST = "/control-plane/incidents/records"
TOKENS = {
    "viewer": "fixture-viewer-token",
    "operator": "fixture-operator-token",
    "security_admin": "fixture-security-admin-token",
}


def sample(offset, at):
    return {
        "offset_ms": offset,
        "round_trip_ms": 10,
        "stratum": 2,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def snapshot_body(subsystem, node_id, observed_at, *, source_state="observed", attested=False):
    return {
        "snapshot_id": health_snapshot_id(subsystem, node_id),
        "subsystem": subsystem,
        "node_id": node_id,
        "observed_at": observed_at,
        "source_state": source_state,
        "authenticated_or_attested": attested,
    }


def store_snapshot(db, body, *, expected_version=0):
    db.put(HEALTH_SNAPSHOTS, body["snapshot_id"], body, expected_version=expected_version)


def dump_documents(db):
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT collection, id, version, body FROM cp_documents ORDER BY collection, id"
        ).fetchall()
    return [(row["collection"], row["id"], row["version"], row["body"]) for row in rows]


def stored_records(db):
    """Incident, grant, and snapshot rows. Session checks may fence the identity clock."""
    return [row for row in dump_documents(db) if row[0] != "authority-clock"]


def app_paths(app):
    paths = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        original = getattr(route, "original_router", None)
        for nested in getattr(original, "routes", ()):
            nested_path = getattr(nested, "path", None)
            if isinstance(nested_path, str):
                paths.add(nested_path)
    return paths


def assert_fail_closed(record):
    assert record["schema"] == "osiris.incident_record.v1"
    assert record["live_execution_enabled"] is False
    assert record["live_trading_authorized"] is False
    assert record["operator_signoff_required"] is True
    assert record["operator_signoff"] is None
    assert record["operator_signoff_authority"] == "human"
    assert record["independent_operator_accepted"] is False
    assert record["paper_kill_switch_released"] is False
    assert record["read_only"] is True
    assert record["evidence_level"] == "process_local_incident_control"
    assert record["node_health"]["state"] in {"unknown", "degraded"}
    assert record["node_health"]["state"] != "healthy"
    encoded = json.dumps(record)
    assert "healthy" not in encoded
    assert LIVE_EXECUTION_ENABLED is False


def world(tmp_path):
    now = [1_700_000_000]
    db = Database(str(tmp_path / "control.db"))
    service = IncidentService(db, clock=lambda: now[0])
    view = IncidentRecordView(db, clock=lambda: now[0] + 30)
    return now, db, service, view


def test_health_classification_never_invents_a_healthy_snapshot():
    now = 1_700_000_300
    kwargs = {
        "snapshot_id": "clock:node",
        "subsystem": "clock",
        "node_id": "node",
        "now": now,
    }
    missing = classify_node_health(None, **kwargs)
    assert missing["state"] == "unknown"
    assert missing["reason"] == "health_snapshot_missing"
    assert missing["snapshot_ref"] is None

    base = snapshot_body("clock", "node", now)
    fresh = classify_node_health(base, **kwargs)
    assert fresh["state"] == "degraded"
    assert fresh["reason"] == "health_source_unattested"
    assert fresh["snapshot_ref"]["observed_at"] == now
    assert fresh["snapshot_ref"]["collection"] == HEALTH_SNAPSHOTS

    at_bound = dict(base, observed_at=now - 300)
    assert classify_node_health(at_bound, **kwargs)["reason"] == "health_source_unattested"
    stale = classify_node_health(dict(base, observed_at=now - 301), **kwargs)
    assert stale["state"] == "degraded"
    assert stale["reason"] == "health_snapshot_stale"
    ahead = classify_node_health(dict(base, observed_at=now + 1), **kwargs)
    assert ahead["reason"] == "health_snapshot_stale"

    unavailable = classify_node_health(dict(base, source_state="unavailable"), **kwargs)
    assert unavailable["state"] == "degraded"
    assert unavailable["reason"] == "health_source_unavailable"
    claimed = classify_node_health(dict(base, authenticated_or_attested=True), **kwargs)
    assert claimed["state"] == "degraded"
    assert claimed["reason"] == "health_attestation_not_accepted"

    poisoned = dict(base, healthy=True)
    unreadable = classify_node_health(poisoned, **kwargs)
    assert unreadable["state"] == "unknown"
    assert unreadable["reason"] == "health_snapshot_unreadable"
    assert unreadable["snapshot_ref"]["observed_at"] is None
    mismatched = dict(base, node_id="other")
    assert classify_node_health(mismatched, **kwargs)["reason"] == "health_snapshot_unreadable"
    for document in (missing, fresh, stale, ahead, unavailable, claimed, unreadable):
        assert document["state"] != "healthy"
        assert "healthy" not in json.dumps(document)


def test_filters_reject_unknown_values_and_bad_timestamps():
    assert normalize_filters(None) == {}
    assert normalize_filters({"status": "open", "severity": "warning"}) == {
        "status": "open",
        "severity": "warning",
    }
    assert normalize_filters({"updated_after": "10", "updated_before": "10.5"}) == {
        "updated_after": 10,
        "updated_before": 10.5,
    }
    with pytest.raises(ValueError, match="^unknown_filter$"):
        normalize_filters({"healthy": "true"})
    with pytest.raises(ValueError, match="^unknown_filter_value$"):
        normalize_filters({"status": "healthy"})
    with pytest.raises(ValueError, match="^unknown_filter_value$"):
        normalize_filters({"severity": "fatal"})
    with pytest.raises(ValueError, match="^unknown_filter_value$"):
        normalize_filters({"subsystem": "trading"})
    for value in ("", "nan", "inf", "-1", "1e9", "01", "1.", True, None):
        with pytest.raises(ValueError, match="^invalid_timestamp$"):
            normalize_filters({"updated_after": value})
    with pytest.raises(ValueError, match="^invalid_timestamp_window$"):
        normalize_filters({"updated_after": "5", "updated_before": "4"})


def test_record_correlates_chain_health_and_does_not_write(tmp_path, monkeypatch):
    now, db, service, view = world(tmp_path)
    gate = ClockOrderGate(db, clock=lambda: now[0], peer_id="node")
    gate.record_sample(sample(5_000, now[0]))
    drift = service.open_from_drift(gate)
    warning = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    control = service.open_operator("ops-1", "manual halt", "critical", None)
    calls = []

    def refuse_kill(active):
        calls.append(active)
        raise AssertionError("paper kill switch called")

    monkeypatch.setattr("osiris_api.paper_execution.set_kill_switch", refuse_kill)
    before = dump_documents(db)
    missing = view.get(warning["incident_id"])
    assert dump_documents(db) == before
    assert calls == []
    assert_fail_closed(missing)
    assert missing["incident_id"] == warning["incident_id"]
    assert missing["severity"] == "warning"
    assert missing["status"] == "open"
    assert missing["source"] == "operator"
    assert missing["summary"] == "feed silence"
    assert missing["opened_at"] == now[0]
    assert missing["updated_at"] == now[0]
    assert missing["affected_subsystem"] == "peer"
    assert missing["node_id"] == "node-a"
    assert missing["node_health"]["reason"] == "health_snapshot_missing"
    assert missing["node_health"]["evaluated_at"] == now[0] + 30
    assert missing["audit_trail"] == [{
        "seq": 1,
        "kind": "opened",
        "actor": "ops-1",
        "reason": "operator_opened",
        "recorded_at": now[0],
        "previous_sha256": "",
        "entry_sha256": warning["entry_sha256"],
    }]

    store_snapshot(db, snapshot_body("peer", "node-a", now[0] + 30 - 301))
    stale = view.get(warning["incident_id"])
    assert stale["node_health"]["state"] == "degraded"
    assert stale["node_health"]["reason"] == "health_snapshot_stale"
    assert stale["node_health"]["snapshot_ref"]["snapshot_id"] == "peer:node-a"
    after_stale = dump_documents(db)
    assert view.get(warning["incident_id"])["node_health"]["reason"] == "health_snapshot_stale"
    assert dump_documents(db) == after_stale

    store_snapshot(
        db, snapshot_body("peer", "node-a", now[0] + 30), expected_version=1,
    )
    fresh = view.get(warning["incident_id"])
    assert fresh["node_health"]["state"] == "degraded"
    assert fresh["node_health"]["reason"] == "health_source_unattested"
    assert fresh["node_health"]["state"] != "healthy"

    clock = view.get(drift["incident_id"])
    assert clock["affected_subsystem"] == "clock"
    assert clock["node_id"] == "node"
    assert clock["severity"] == "critical"
    assert clock["node_health"]["reason"] == "health_snapshot_missing"
    manual = view.get(control["incident_id"])
    assert manual["affected_subsystem"] == "control"
    assert manual["node_id"] == ""
    assert manual["kill_latched"] is True

    listed = view.list_records({"severity": "warning", "subsystem": "peer"})
    assert [item["incident_id"] for item in listed["records"]] == [warning["incident_id"]]
    assert listed["record_count"] == 1
    assert listed["live_execution_enabled"] is False
    assert listed["operator_signoff_required"] is True
    assert listed["operator_signoff"] is None
    everyone = view.list_records({})
    assert [item["incident_id"] for item in everyone["records"]] == sorted(
        item["incident_id"] for item in (drift, warning, control)
    )
    first = serialize_incident_record(fresh)
    second = serialize_incident_record(view.get(warning["incident_id"]))
    assert first == second
    assert first.startswith('{"affected_subsystem":')
    assert serialize_incident_record(json.loads(first)) == first
    assert "healthy" not in first
    with pytest.raises(ValueError, match="^invalid_identifier$"):
        view.get("inc-*")
    with pytest.raises(ValueError, match="^incident_not_found$"):
        view.get("inc-missing")
    with pytest.raises(ValueError, match="^unknown_filter_value$"):
        view.list_records({"status": "healthy"})


def test_resolution_does_not_count_as_operator_signoff(tmp_path):
    now, db, service, view = world(tmp_path)
    gate = ClockOrderGate(db, clock=lambda: now[0], peer_id="node-a")
    gate.record_sample(sample(2, now[0]))
    opened = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    now[0] += 5
    gate.record_sample(sample(2, now[0]))
    resolved = service.resolve(opened["incident_id"], "ops-1", "cleared locally", gate)
    record = view.get(opened["incident_id"])
    assert record["status"] == "resolved"
    assert record["opened_at"] == 1_700_000_000
    assert record["updated_at"] == now[0]
    assert [entry["kind"] for entry in record["audit_trail"]] == ["opened", "resolved"]
    assert record["audit_trail"][1]["entry_sha256"] == resolved["entry_sha256"]
    assert record["audit_trail"][1]["previous_sha256"] == opened["entry_sha256"]
    assert_fail_closed(record)
    assert view.list_records({"status": "resolved"})["record_count"] == 1
    assert view.list_records({"status": "open"})["record_count"] == 0


def test_live_execution_flag_refuses_the_view(tmp_path, monkeypatch):
    _now, _db, service, view = world(tmp_path)
    opened = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    monkeypatch.setattr("osiris_api.paper_execution.LIVE_EXECUTION_ENABLED", True)
    with pytest.raises(ValueError, match="^live_execution_refused$"):
        view.get(opened["incident_id"])
    with pytest.raises(ValueError, match="^live_execution_refused$"):
        view.list_records({})


def test_read_only_connection_rejects_writes(tmp_path):
    _now, db, service, view = world(tmp_path)
    service.open_operator("ops-1", "feed silence", "warning", "node-a")
    with view._read_only() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO cp_documents VALUES ('x','y',1,'{}')")
    assert db.get("x", "y") is None


def test_corrupt_head_fails_closed(tmp_path):
    _now, db, _service, view = world(tmp_path)
    service = IncidentService(db, clock=lambda: 1_700_000_000)
    opened = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection='incident-heads'"
        ).fetchone()
        body = json.loads(row["body"])
        body["live_trading_authorized"] = True
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='incident-heads'",
            (json.dumps(body),),
        )
    with pytest.raises(ValueError, match="^incident_record_corrupt$"):
        view.get(opened["incident_id"])
    with pytest.raises(ValueError, match="^incident_record_corrupt$"):
        view.list_records({})


def client_for(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), app


def login(client, role):
    header = {"Authorization": "Bearer " + TOKENS[role]}
    enrollment = client.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    code = totp(enrollment.json()["secret"], int(time.time() // 30))
    logged = client.post("/control-plane/auth/login", headers=header, json={"code": code})
    assert logged.status_code == 200, logged.text
    return {"Authorization": "Session " + logged.json()["session_token"]}


def stable(record):
    health = dict(record["node_health"])
    health.pop("evaluated_at")
    return {**record, "node_health": health}


def test_routes_are_registered_on_the_control_plane_router():
    paths = {route.path for route in router.routes}
    assert "/incidents/records" in paths or "/control-plane/incidents/records" in paths
    assert (
        "/incidents/records/{incident_id}" in paths
        or "/control-plane/incidents/records/{incident_id}" in paths
    )


def test_api_rejects_ungranted_callers_and_serves_granted_roles(tmp_path, monkeypatch):
    client, app = client_for(tmp_path, monkeypatch)
    paths = app_paths(app)
    assert "/control-plane/incidents/records" in paths
    assert "/control-plane/incidents/records/{incident_id}" in paths
    assert client.get(LIST).status_code == 401
    assert client.get(LIST).headers["cache-control"] == "no-store"
    unknown = {"Authorization": "Bearer not-a-real-token"}
    assert client.get(LIST, headers=unknown).status_code == 401
    viewer = {"Authorization": "Bearer " + TOKENS["viewer"]}
    denied = client.get(LIST, headers=viewer)
    assert denied.status_code == 403
    assert denied.json()["detail"] == ROLE_GRANT_MISSING
    assert client.get("/control-plane/incidents/status", headers=viewer).status_code == 200

    db = Database(str(tmp_path / "control.db"))
    now = [1_700_000_000]
    service = IncidentService(db, clock=lambda: now[0])
    opened = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    sessions = {role: login(client, role) for role in ("viewer", "operator", "security_admin")}
    bodies = []
    for header in sessions.values():
        response = client.get(f"{LIST}/{opened['incident_id']}", headers=header)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert_fail_closed(body)
        assert body["incident_id"] == opened["incident_id"]
        assert body["severity"] == "warning"
        assert body["status"] == "open"
        assert body["opened_at"] == now[0]
        assert body["updated_at"] == now[0]
        assert body["affected_subsystem"] == "peer"
        assert body["node_id"] == "node-a"
        assert body["node_health"]["state"] == "unknown"
        assert body["node_health"]["reason"] == "health_snapshot_missing"
        assert body["node_health"]["snapshot_ref"] is None
        assert body["audit_trail"][0]["actor"] == "ops-1"
        assert body["audit_trail"][0]["reason"] == "operator_opened"
        assert header["Authorization"].split()[-1] not in response.text
        bodies.append(stable(body))
    assert bodies[0] == bodies[1] == bodies[2]

    granted_bearer = client.get(f"{LIST}/{opened['incident_id']}", headers=viewer)
    assert granted_bearer.status_code == 200, granted_bearer.text
    assert stable(granted_bearer.json()) == bodies[0]

    listed = client.get(LIST, headers=sessions["operator"])
    assert listed.status_code == 200
    assert listed.json()["record_count"] == 1
    assert listed.json()["live_execution_enabled"] is False
    assert listed.json()["operator_signoff_required"] is True
    assert listed.json()["operator_signoff"] is None
    assert client.post(LIST, headers=sessions["viewer"]).status_code == 405
    blocked = client.post(
        "/control-plane/incidents/open",
        headers=sessions["viewer"],
        json={"summary": "should not open", "severity": "critical"},
    )
    assert blocked.status_code == 403
    assert service.status()["open_incidents"][0]["incident_id"] == opened["incident_id"]
    assert len(service.status()["open_incidents"]) == 1


def test_api_rechecks_the_stored_grant_on_every_read(tmp_path, monkeypatch):
    client, _app = client_for(tmp_path, monkeypatch)
    header = login(client, "viewer")
    db = Database(str(tmp_path / "control.db"))
    session_row = db.list("sessions")[0]
    forged = dict(session_row["value"])
    forged["role"] = "operator"
    db.put("sessions", session_row["id"], forged, expected_version=session_row["version"])
    denied = client.get(LIST, headers=header)
    # Session validation now re-checks the stored grant itself, so a forged
    # session role is rejected as an invalid session before routing.
    assert denied.status_code == 401
    assert denied.json()["detail"] == "invalid_session"
    assert db.list("sessions")[0]["value"]["role"] == "operator"

    forged["role"] = "root"
    db.put("sessions", session_row["id"], forged, expected_version=2)
    unknown = client.get(LIST, headers=header)
    assert unknown.status_code == 401
    assert unknown.json()["detail"] == "invalid_session"

    current = db.get(ROLE_GRANTS, forged["actor"])
    db.put(
        ROLE_GRANTS,
        forged["actor"],
        {"roles": ["viewer", "root"]},
        expected_version=current["version"],
    )
    db.put(
        "sessions",
        session_row["id"],
        {**forged, "role": "viewer"},
        expected_version=3,
    )
    corrupt = client.get(LIST, headers=header)
    assert corrupt.status_code == 401
    assert corrupt.json()["detail"] == "invalid_session"


def test_api_surfaces_missing_and_stale_health_without_mutation(tmp_path, monkeypatch):
    client, _app = client_for(tmp_path, monkeypatch)
    db = Database(str(tmp_path / "control.db"))
    now = [1_700_000_000]
    service = IncidentService(db, clock=lambda: now[0])
    opened = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    header = login(client, "security_admin")
    before = stored_records(db)
    missing = client.get(f"{LIST}/{opened['incident_id']}", headers=header)
    assert missing.status_code == 200, missing.text
    assert missing.json()["node_health"]["state"] == "unknown"
    assert missing.json()["node_health"]["reason"] == "health_snapshot_missing"
    assert stored_records(db) == before
    assert_fail_closed(missing.json())

    store_snapshot(db, snapshot_body("peer", "node-a", 1_700_000_000))
    stored = stored_records(db)
    stale = client.get(f"{LIST}/{opened['incident_id']}", headers=header)
    assert stale.status_code == 200, stale.text
    assert stale.json()["node_health"]["state"] == "degraded"
    assert stale.json()["node_health"]["reason"] == "health_snapshot_stale"
    assert stale.json()["node_health"]["snapshot_ref"]["snapshot_id"] == "peer:node-a"
    assert stale.json()["node_health"]["snapshot_ref"]["observed_at"] == 1_700_000_000
    assert stored_records(db) == stored
    assert_fail_closed(stale.json())
    assert "healthy" not in stale.text
    assert stale.json()["live_execution_enabled"] is False
    assert stale.json()["operator_signoff"] is None


def test_api_rejects_malformed_ids_and_filters(tmp_path, monkeypatch):
    client, _app = client_for(tmp_path, monkeypatch)
    db = Database(str(tmp_path / "control.db"))
    service = IncidentService(db, clock=lambda: 1_700_000_000)
    warning = service.open_operator("ops-1", "feed silence", "warning", "node-a")
    critical = service.open_operator("ops-1", "manual halt", "critical", None)
    header = login(client, "operator")
    malformed = client.get(f"{LIST}/inc-*", headers=header)
    assert malformed.status_code == 422
    assert malformed.json()["detail"] == "invalid_identifier"
    missing = client.get(f"{LIST}/inc-missing", headers=header)
    assert missing.status_code == 404
    assert missing.json()["detail"] == "incident_not_found"
    for query, detail in (
        ("?status=healthy", "unknown_filter_value"),
        ("?severity=fatal", "unknown_filter_value"),
        ("?subsystem=trading", "unknown_filter_value"),
        ("?updated_after=yesterday", "invalid_timestamp"),
        ("?updated_after=-1", "invalid_timestamp"),
        ("?updated_after=1e9", "invalid_timestamp"),
        ("?updated_after=5&updated_before=4", "invalid_timestamp_window"),
        ("?healthy=true", "unknown_filter"),
        ("?status=open&status=resolved", "invalid_filter"),
    ):
        response = client.get(LIST + query, headers=header)
        assert response.status_code == 422, query
        assert response.json()["detail"] == detail
    filtered = client.get(
        f"{LIST}/{warning['incident_id']}?status=open", headers=header,
    )
    assert filtered.status_code == 422
    assert filtered.json()["detail"] == "unknown_filter"
    warnings = client.get(LIST + "?status=open&severity=warning&subsystem=peer", headers=header)
    assert warnings.status_code == 200, warnings.text
    assert [item["incident_id"] for item in warnings.json()["records"]] == [
        warning["incident_id"]
    ]
    controls = client.get(LIST + "?subsystem=control", headers=header)
    assert [item["incident_id"] for item in controls.json()["records"]] == [
        critical["incident_id"]
    ]
    empty = client.get(LIST + "?updated_before=1", headers=header)
    assert empty.status_code == 200
    assert empty.json()["records"] == []
    assert empty.json()["live_execution_enabled"] is False
    anonymous = client.get(LIST + "?status=healthy")
    assert anonymous.status_code == 401
