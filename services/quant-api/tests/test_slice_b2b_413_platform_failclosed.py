"""Slice B2b (#413 platform): observability/events/source-rights fail closed.

Reproduced on main d501b11: sre_health([{"status": "healthy"}]) returned
healthy/new_risk_allowed=True for a nameless (and duplicated) service;
event_calendar_audit passed duplicate event_ids and bool/number provenance
clean and crashed on a junk timestamp instead of reporting it;
connector_contract accepted provider=123/dataset=True/timestamp="junk"
with a self-claimed license. Paper-only; nothing here authorizes live.
"""
import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.phase3_systems import (
    connector_contract, event_calendar_audit, sre_health)

client = TestClient(app)
GOOD_EVENT = {"event_id": "E1", "event_time": "2026-11-02T10:00:00Z",
              "source": "vendor", "event_type": "earnings"}


def test_sre_health_requires_identified_unique_services():
    for bad in ([{"status": "healthy"}],
                [{"service": "  ", "status": "healthy"}],
                [{"service": 7, "status": "healthy"}],
                [{"service": "api", "status": "healthy"},
                 {"service": "api", "status": "healthy"}]):
        with pytest.raises(ValueError):
            sre_health(bad)
    assert client.post("/platform/sre/health", json={
        "services": [{"status": "healthy"}]}).status_code == 422
    ok = sre_health([{"service": "api", "status": "healthy"},
                     {"service": "feed", "status": "down"}])
    assert ok["healthy"] is False and ok["new_risk_allowed"] is False
    assert ok["unhealthy_services"] == ["feed"]
    healthy = sre_health([{"service": "api", "status": "healthy"}])
    assert healthy["healthy"] is True and healthy["new_risk_allowed"] is True


def test_event_calendar_audit_reports_not_crashes_or_passes_junk():
    junk = event_calendar_audit([{**GOOD_EVENT, "event_time": "not-a-date"}])
    assert junk["issues"] == [{"index": 0, "code": "invalid_event_time"}]
    dup = event_calendar_audit([GOOD_EVENT, dict(GOOD_EVENT)])
    assert dup["issues"] == [{"index": 1, "code": "duplicate_event_id"}]
    typed = event_calendar_audit([{"event_id": True,
                                   "event_time": "2026-11-02T10:00:00Z",
                                   "source": 123, "event_type": None}])
    codes = {issue["code"] for issue in typed["issues"]}
    assert codes == {"missing_event_id", "missing_source",
                     "missing_event_type"}
    naive = event_calendar_audit(
        [{**GOOD_EVENT, "event_time": "2026-11-02T10:00:00"}])
    assert naive["issues"] == [{"index": 0, "code": "timezone_missing"}]
    assert event_calendar_audit([GOOD_EVENT])["issues"] == []
    resp = client.post("/research/events/calendar-audit", json={
        "events": [{**GOOD_EVENT, "event_time": "not-a-date"}]})
    assert resp.status_code == 200
    assert resp.json()["issues"][0]["code"] == "invalid_event_time"


def test_connector_contract_rejects_typed_junk_provenance():
    junk = connector_contract({"provider": 123, "dataset": True,
                               "timestamp": "junk",
                               "license_status": "authorized"})
    assert junk["accepted"] is False
    assert set(junk["missing_fields"]) == {"provider", "dataset", "timestamp"}
    assert junk["entitlements_verified"] is False
    assert junk["new_risk_allowed"] is False
    naive = connector_contract({"provider": "demo", "dataset": "bars",
                                "timestamp": "2026-11-02T10:00:00",
                                "license_status": "authorized"})
    assert naive["accepted"] is False and naive["missing_fields"] == ["timestamp"]
    good = connector_contract({"provider": "demo", "dataset": "bars",
                               "timestamp": "2026-11-02T10:00:00Z",
                               "license_status": "authorized"})
    assert good["accepted"] is True and good["adapter_connected"] is False
    assert good["entitlements_verified"] is False
