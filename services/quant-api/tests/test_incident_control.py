"""Process-local incident latch, quarantine and paper kill tests.

Injected clocks only. Independent operator acceptance is not claimed.
"""

import base64
import json
import os
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api import paper_execution
from osiris_api.control_plane.api import router
from osiris_api.control_plane.clock_ordering import ClockOrderGate
from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.identity import totp
from osiris_api.control_plane.incidents import IncidentService

CONTENT = digest({"kind": "incident-fixture"})


def sample(offset, at):
    return {
        "offset_ms": offset,
        "round_trip_ms": 10,
        "stratum": 2,
        "time_source_authenticated": False,
        "os_clock_changed": False,
        "sampled_at": at,
    }


def world(tmp_path, name="node"):
    now = [1_700_000_000]
    db = Database(str(tmp_path / f"{name}.db"))
    gate = ClockOrderGate(db, clock=lambda: now[0], peer_id=name)
    service = IncidentService(db, clock=lambda: now[0])
    return now, db, gate, service


def test_excessive_drift_latches_until_an_operator_resolves(tmp_path):
    now, _db, gate, service = world(tmp_path)
    gate.record_sample(sample(5_000, now[0]))
    opened = service.open_from_drift(gate)
    again = service.open_from_drift(gate)
    assert again["incident_id"] == opened["incident_id"]
    assert opened["kill_latched"] is True
    assert opened["live_trading_authorized"] is False
    assert opened["independent_operator_accepted"] is False
    assert service.status()["kill_switch_latched"] is True
    assert service.status()["quarantined_peers"] == ["node"]
    assert service.status()["clock_decisions"][0]["admitted"] is False
    assert service.status()["clock_decisions"][0]["independent_host_verified"] is False
    gate.record_sample(sample(5, now[0]))
    with pytest.raises(ValueError, match="operational_kill_switch_active"):
        gate.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert gate.events("origin-a") == []
    with pytest.raises(ValueError, match="clock_drift_not_excessive"):
        fresh = ClockOrderGate(gate.db, clock=lambda: now[0], peer_id="node")
        fresh.record_sample(sample(1, now[0]))
        service.open_from_drift(fresh)


def test_resolution_requires_a_fresh_sample_and_keeps_the_paper_kill(tmp_path, monkeypatch):
    now, _db, gate, service = world(tmp_path)
    gate.record_sample(sample(5_000, now[0]))
    opened = service.open_from_drift(gate)
    with pytest.raises(ValueError, match="excessive_clock_drift"):
        service.resolve(opened["incident_id"], "ops-1", "drift cleared", gate)
    assert service.status()["open_incidents"]
    now[0] += 10
    gate.record_sample(sample(4, now[0]))
    ledger = tmp_path / "paper.db"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(ledger))
    paper_execution.initialize_paper_account("1000")
    calls = []
    real = paper_execution.set_kill_switch

    def spy(active):
        calls.append(active)
        return real(active)

    monkeypatch.setattr(paper_execution, "set_kill_switch", spy)
    engaged = service.engage_paper_kill_switch()
    assert engaged["paper_kill_switch_active"] is True
    assert engaged["paper_kill_switch_released"] is False
    assert calls == [True]
    resolved = service.resolve(opened["incident_id"], "ops-1", "drift cleared", gate)
    assert resolved["kind"] == "resolved"
    assert resolved["paper_kill_switch_released"] is False
    assert calls == [True]
    assert paper_execution.snapshot()["kill_switch_active"] is True
    assert service.status()["kill_switch_latched"] is False
    assert service.status()["quarantined_peers"] == []
    admitted = gate.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)
    assert admitted["seq"] == 1
    with pytest.raises(ValueError, match="operational_kill_switch_not_latched"):
        service.engage_paper_kill_switch()


def test_clock_rollback_and_second_critical_keep_the_latch(tmp_path):
    now, db, gate, service = world(tmp_path, "peer-a")
    gate.record_sample(sample(4_000, now[0]))
    first = service.open_from_drift(gate)
    other = ClockOrderGate(db, clock=lambda: now[0], peer_id="peer-b")
    second = service.open_operator("ops-1", "manual halt", "critical", "peer-b")
    now[0] -= 5
    with pytest.raises(ValueError, match="authority_clock_rollback"):
        service.resolve(first["incident_id"], "ops-1", "too early", gate)
    now[0] = 1_700_000_000
    gate.record_sample(sample(3, now[0]))
    other.record_sample(sample(3, now[0]))
    service.resolve(first["incident_id"], "ops-1", "first cleared", gate)
    assert service.status()["kill_switch_latched"] is True
    with pytest.raises(ValueError, match="operational_kill_switch_active"):
        other.admit("origin-a", 1, "event-b", now[0] * 1000, CONTENT)
    service.resolve(second["incident_id"], "ops-1", "second cleared", other)
    assert service.status()["kill_switch_latched"] is False
    assert service.status()["open_incidents"] == []


def test_warning_quarantines_only_the_named_peer(tmp_path):
    now, db, gate, service = world(tmp_path, "peer-a")
    other = ClockOrderGate(db, clock=lambda: now[0], peer_id="peer-b")
    gate.record_sample(sample(2, now[0]))
    other.record_sample(sample(2, now[0]))
    service.open_operator("ops-1", "isolate peer-a", "warning", "peer-a")
    assert service.status()["kill_switch_latched"] is False
    with pytest.raises(ValueError, match="peer_quarantined"):
        gate.admit("origin-a", 1, "event-a", now[0] * 1000, CONTENT)
    admitted = other.admit("origin-a", 1, "event-b", now[0] * 1000, CONTENT)
    assert admitted["peer_id"] == "peer-b"


def test_corrupt_incident_head_fails_closed(tmp_path):
    now, db, gate, service = world(tmp_path)
    gate.record_sample(sample(9_000, now[0]))
    opened = service.open_from_drift(gate)
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT body FROM cp_documents WHERE collection='incident-heads'"
        ).fetchone()
        body = json.loads(row["body"])
        body["kill_latched"] = False
        conn.execute(
            "UPDATE cp_documents SET body=? WHERE collection='incident-heads'",
            (json.dumps(body),),
        )
    now[0] += 1
    gate.record_sample(sample(1, now[0]))
    with pytest.raises(ValueError, match="incident_record_corrupt"):
        service.resolve(opened["incident_id"], "ops-1", "forged clear", gate)
    with pytest.raises(ValueError, match="operational_kill_switch_active"):
        gate.admit("origin-a", 1, "event-1", now[0] * 1000, CONTENT)


def session(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "operator": "fixture-operator-token",
        "viewer": "fixture-viewer-token",
    }))
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    header = {"Authorization": "Bearer fixture-operator-token"}
    enrollment = client.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    logged = client.post(
        "/control-plane/auth/login",
        headers=header,
        json={"code": totp(enrollment.json()["secret"], int(time.time() // 30))},
    )
    assert logged.status_code == 200, logged.text
    return client, {"Authorization": "Session " + logged.json()["session_token"]}


def test_incident_api_requires_an_operator_session_and_stays_paper_only(tmp_path, monkeypatch):
    client, auth = session(monkeypatch, tmp_path)
    assert client.get("/control-plane/incidents/status").status_code == 401
    viewer = {"Authorization": "Bearer fixture-viewer-token"}
    assert client.get("/control-plane/incidents/status", headers=viewer).status_code == 200
    denied = client.post("/control-plane/incidents/from-clock-drift", headers=viewer)
    assert denied.status_code == 403
    bearer = {"Authorization": "Bearer fixture-operator-token"}
    denied = client.post("/control-plane/incidents/from-clock-drift", headers=bearer)
    assert denied.status_code == 403
    db = Database(str(tmp_path / "control.db"))
    now = time.time()
    ClockOrderGate(db, clock=lambda: now).record_sample(sample(8_000, now))
    opened = client.post("/control-plane/incidents/from-clock-drift", headers=auth)
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert body["kill_latched"] is True
    assert body["live_trading_authorized"] is False
    ledger = tmp_path / "paper.db"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(ledger))
    paper_execution.initialize_paper_account("1000")
    engaged = client.post("/control-plane/incidents/paper-kill", headers=auth)
    assert engaged.status_code == 200, engaged.text
    assert engaged.json()["paper_kill_switch_released"] is False
    assert paper_execution.snapshot()["kill_switch_active"] is True
    blocked = client.post(
        f"/control-plane/incidents/{body['incident_id']}/resolve",
        headers=auth,
        json={"reason": "not yet"},
    )
    assert blocked.status_code == 422
    assert blocked.json()["detail"] == "excessive_clock_drift"
    recovered = time.time()
    ClockOrderGate(db, clock=lambda: recovered).record_sample(sample(2, recovered))
    resolved = client.post(
        f"/control-plane/incidents/{body['incident_id']}/resolve",
        headers=auth,
        json={"reason": "offset back in bound"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["paper_kill_switch_released"] is False
    assert paper_execution.snapshot()["kill_switch_active"] is True
    status = client.get("/control-plane/incidents/status", headers=viewer)
    assert status.json()["kill_switch_latched"] is False
    assert status.json()["independent_operator_accepted"] is False
    assert status.headers["cache-control"] == "no-store"


def test_self_check_script_is_blocked_single_process(tmp_path):
    script = Path(__file__).resolve().parents[3] / "scripts" / "incident_control_check.py"
    report_path = tmp_path / "incident.json"
    import subprocess
    import sys

    completed = subprocess.run(
        [sys.executable, str(script), "--output", str(report_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    report = json.loads(report_path.read_text())
    assert report["self_check_passed"] is True
    assert report["status"] == "BLOCKED"
    assert report["independent_operator_accepted"] is False
    assert report["paper_kill_switch_released"] is False
    assert report["evidence_level"] == "single_process_injected_incident"
