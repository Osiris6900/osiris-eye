"""#399 unified command centre: RBAC, trace correlation, fail-closed."""
import base64
import json
import os
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.control_plane.api import router
from osiris_api.control_plane.command_centre import command_centre_snapshot
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import totp
from osiris_api.control_plane.incidents import IncidentService
from osiris_api.control_plane.observability import Observability
from osiris_api.prod_services import command_service
from osiris_api.research_lab import command

TRACE = "a" * 32


def test_empty_store_is_unknown_not_healthy(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    out = command_centre_snapshot(db, role="operator", trace_id=TRACE,
                                  clock=lambda: 1_700_000_000.0)
    assert out["overall_status"] == "degraded"  # no peer telemetry recorded
    assert out["node_health"]["peer_telemetry"]["state"] == "unknown"
    assert out["recovery"]["state"] == "no_open_incidents_recorded"
    assert out["recovery"]["rto_seconds"] is None
    assert out["live_trading_authorized"] is False
    assert out["independent_host_verified"] is False
    for section in ("incidents", "alerts", "node_health", "recovery", "traces"):
        assert out[section]["trace_id"] == TRACE


def test_rbac_and_trace_validation(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    for role in ("viewer", "analyst", "risk_officer", "", None):
        with pytest.raises(ValueError, match="permission_denied"):
            command_centre_snapshot(db, role=role)
    for bad in ("0" * 32, "XYZ", "a" * 31, 123):
        with pytest.raises(ValueError, match="invalid_trace_id"):
            command_centre_snapshot(db, role="operator", trace_id=bad)
    assert command_centre_snapshot(db, role="security_admin")["trace_id"]


def test_incident_alert_trace_correlation(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    IncidentService(db, clock=lambda: 1_700_000_000.0).open_operator(
        "ops-1", "feed stale", "critical", None)
    obs = Observability(db, clock=lambda: 1_700_000_000.0)
    obs.alert("platform", "feed_stale", severity="critical")
    trace_id = obs.observe("platform", 503, 12.0)
    out = command_centre_snapshot(db, role="operator", trace_id=TRACE)
    assert out["overall_status"] == "critical"
    assert out["incidents"]["open_count"] == 1
    assert out["alerts"]["pending_count"] == 1
    assert out["alerts"]["pending"][0]["code"] == "feed_stale"
    assert trace_id in out["traces"]["stored_trace_ids"]
    assert out["traces"]["pending_delivery_count"] == 1
    assert out["node_health"]["request_metrics"]["platform:5xx"]["count"] == 1
    assert out["recovery"]["state"] in ("incident_open", "kill_switch_latched")


def test_corrupt_telemetry_fails_closed(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    db.put("telemetry-outbox", "b" * 32,
           {"kind": "trace", "payload": {"traceId": "c" * 32, "name": "x"},
            "delivered": False})
    with pytest.raises(ValueError, match="command_centre_telemetry_corrupt"):
        command_centre_snapshot(db, role="operator")
    db2 = Database(str(tmp_path / "d.db"))
    db2.put("telemetry-outbox", "k1",
            {"kind": "alert", "payload": {"component": "x", "code": "y",
             "severity": "info", "window": 1}, "delivered": False})
    with pytest.raises(ValueError, match="command_centre_telemetry_corrupt"):
        command_centre_snapshot(db2, role="operator")


def test_scaffold_status_is_not_healthy():
    out = command_service.aggregate_health(
        [{"name": "risk", "status": "foundation"},
         {"name": "api", "status": " OK "}])
    assert out["overall_status"] == "degraded"
    assert out["degraded_services"] == ["risk"]
    assert command.snapshot({"risk": "primitive"})["overall_status"] == "down"
    with pytest.raises(ValueError):
        command_service.aggregate_health(
            [{"name": "a", "status": "ok"}, {"name": "a", "status": "ok"}])
    with pytest.raises(ValueError):
        command.snapshot({"a": "  "})


def _session(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY",
                       base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "operator": "fixture-operator-token",
        "viewer": "fixture-viewer-token"}))
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    header = {"Authorization": "Bearer fixture-operator-token"}
    enrollment = client.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    logged = client.post(
        "/control-plane/auth/login", headers=header,
        json={"code": totp(enrollment.json()["secret"],
                           int(time.time() // 30))})
    assert logged.status_code == 200, logged.text
    return client, {"Authorization": "Session " + logged.json()["session_token"]}


def test_command_centre_api_rbac_and_trace_header(tmp_path, monkeypatch):
    client, auth = _session(monkeypatch, tmp_path)
    assert client.get("/control-plane/command-centre").status_code == 401
    viewer = {"Authorization": "Bearer fixture-viewer-token"}
    assert client.get("/control-plane/command-centre",
                      headers=viewer).status_code == 403
    bearer = {"Authorization": "Bearer fixture-operator-token"}
    # Operations scope requires an MFA session, not a bare role token.
    assert client.get("/control-plane/command-centre",
                      headers=bearer).status_code == 403
    bad = client.get("/control-plane/command-centre",
                     headers={**auth, "X-Trace-Id": "nope"})
    assert bad.status_code == 422
    ok = client.get("/control-plane/command-centre",
                    headers={**auth, "X-Trace-Id": TRACE})
    assert ok.status_code == 200, ok.text
    assert ok.headers["x-trace-id"] == TRACE
    assert ok.headers["cache-control"] == "no-store"
    body = ok.json()
    assert body["trace_id"] == TRACE
    assert body["role"] == "operator"
    assert body["live_trading_authorized"] is False


def _peer_report():
    return {"schema": "osiris.peer-metrics.v1", "scope": "local-node-process",
            "latency_kind": "verified_receipt_admission_ack", "peers": []}


def test_stale_peer_telemetry_is_degraded_not_recorded(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    now = 1_700_000_000.0
    db.put("peer-telemetry", "latest",
           {"captured_ms": int(now * 1000) - 3_600_000,
            "report": _peer_report()})
    out = command_centre_snapshot(db, role="operator", clock=lambda: now)
    assert out["node_health"]["peer_telemetry"]["state"] == "stale"
    assert out["overall_status"] == "degraded"
    db.put("peer-telemetry", "latest",
           {"captured_ms": int(now * 1000), "report": _peer_report()},
           expected_version=1)
    out = command_centre_snapshot(db, role="operator", clock=lambda: now)
    assert out["node_health"]["peer_telemetry"]["state"] == "recorded"
    assert out["overall_status"] == "no_known_incidents"


def test_nan_clock_and_malformed_span_fail_closed(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    with pytest.raises(ValueError, match="invalid_command_centre_clock"):
        command_centre_snapshot(db, role="operator",
                                clock=lambda: float("nan"))
    db.put("telemetry-outbox", "d" * 32,
           {"kind": "trace",
            "payload": {"traceId": "d" * 32, "name": "platform"},
            "delivered": False})
    with pytest.raises(ValueError, match="command_centre_telemetry_corrupt"):
        command_centre_snapshot(db, role="operator")


def test_full_telemetry_page_fails_closed_not_undercounted(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    for i in range(1000):
        db.put("metrics", f"m{i}", {"count": 1, "duration_ms": 1})
    with pytest.raises(ValueError, match="command_centre_telemetry_truncated"):
        command_centre_snapshot(db, role="operator")


def test_duplicate_module_and_service_identity_fails_closed():
    from osiris_api.prod_services import command_service
    with pytest.raises(ValueError, match="duplicate module"):
        command.snapshot({"api": "ok", " API ": "ok"})
    with pytest.raises(ValueError, match="duplicate service"):
        command_service.aggregate_health(
            [{"name": "API", "status": "ok"},
             {"name": "api", "status": "ok"}])


def test_ops_triage_huge_int_ratio_and_duplicate_id_fail_closed():
    from osiris_api.command_centre_ops import evaluate_command_centre_ops
    with pytest.raises(ValueError, match="finite"):
        evaluate_command_centre_ops({"now_epoch_s": 10 ** 400,
                                     "incidents": []})
    incident = {"id": "INC-1", "component": "Api", "severity": "low",
                "status": "open", "opened_at_epoch_s": 0}
    with pytest.raises(ValueError, match="duplicate incident"):
        evaluate_command_centre_ops({
            "now_epoch_s": 100,
            "incidents": [incident, {**incident, "id": "inc-1"}]})
    with pytest.raises(ValueError, match="sla ratio"):
        evaluate_command_centre_ops({
            "now_epoch_s": 1e308, "incidents": [incident],
            "sla_seconds": {"low": 5e-324}})
    out = evaluate_command_centre_ops({
        "now_epoch_s": 100,
        "incidents": [incident, {**incident, "id": "INC-2",
                                 "component": "api"}]})
    assert out["duplicate_groups"] == [
        {"component": "api", "severity": "low", "active_count": 2}]


def test_stored_huge_int_and_unicode_span_fail_closed(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    with pytest.raises(ValueError, match="invalid_command_centre_clock"):
        command_centre_snapshot(db, role="operator", clock=lambda: 10 ** 400)
    db.put("metrics", "m1", {"count": 1, "duration_ms": 10 ** 400})
    with pytest.raises(ValueError, match="command_centre_telemetry_corrupt"):
        command_centre_snapshot(db, role="operator")
    db2 = Database(str(tmp_path / "d.db"))
    db2.put("telemetry-outbox", "a" * 32,
            {"kind": "trace",
             "payload": {"traceId": "a" * 32, "spanId": "b" * 16,
                         "name": "op", "startTimeUnixNano": "²",
                         "endTimeUnixNano": "9", "attributes": [],
                         "status": {}},
             "delivered": False})
    with pytest.raises(ValueError, match="command_centre_telemetry_corrupt"):
        command_centre_snapshot(db2, role="operator")
