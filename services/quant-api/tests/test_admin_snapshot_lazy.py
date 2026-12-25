"""Dashboard snapshot routes must not compute snapshots they discard.

``/admin/monitoring`` and ``/admin/operations`` project only the network
snapshot (plus the paper snapshot for ``read_research`` roles). Computing
the feeds/risk snapshots -- and, for a health-only viewer, the paper
ledger replay -- on every poll is wasted work whose result is thrown
away, and it makes a denied paper view depend on paper-ledger health.
Overview/alerts/risk still compute the full snapshot set they use.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from osiris_api import admin_centre
from osiris_api.main import app

TOKENS = {
    "viewer": "vtk-viewer-lazy-0001",
    "analyst": "vtk-analyst-lazy-0002",
}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv(admin_centre.TOKENS_ENV, json.dumps(TOKENS))
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_ENV", raising=False)
    monkeypatch.setenv(admin_centre.ENABLE_ENV, "0")
    monkeypatch.setenv("OSIRIS_PAPER_LEDGER_DB", str(tmp_path / "paper.sqlite3"))
    monkeypatch.delenv(admin_centre.OUTBOX_PATH_ENV, raising=False)
    monkeypatch.setenv(admin_centre.IDENTITY_DB_ENV, str(tmp_path / "p2p.sqlite3"))
    monkeypatch.delenv("OSIRIS_P2P_LOCAL_HEALTH_PORT", raising=False)
    monkeypatch.setenv(admin_centre.ALERT_DB_ENV, str(tmp_path / "alerts.sqlite3"))
    admin_centre.reset_admin_state()
    yield TestClient(app)
    admin_centre.reset_admin_state()


@pytest.fixture()
def snapshot_calls(monkeypatch):
    calls = {"network": 0, "feeds": 0, "paper": 0, "risk": 0, "alerts": 0}
    originals = {
        "network": admin_centre.network_status,
        "feeds": admin_centre.feeds_status,
        "paper": admin_centre.paper_status,
        "risk": admin_centre.risk_status,
        "alerts": admin_centre.evaluate_alerts,
    }

    def counting(name):
        def wrapper(*args, **kwargs):
            calls[name] += 1
            return originals[name](*args, **kwargs)
        return wrapper

    monkeypatch.setattr(admin_centre, "network_status", counting("network"))
    monkeypatch.setattr(admin_centre, "feeds_status", counting("feeds"))
    monkeypatch.setattr(admin_centre, "paper_status", counting("paper"))
    monkeypatch.setattr(admin_centre, "risk_status", counting("risk"))
    monkeypatch.setattr(admin_centre, "evaluate_alerts", counting("alerts"))
    return calls


def _headers(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[role]}"}


@pytest.mark.parametrize("path", ["/admin/monitoring", "/admin/operations"])
def test_viewer_poll_computes_only_network_snapshot(client, snapshot_calls, path):
    response = client.get(path, headers=_headers("viewer"))
    assert response.status_code == 200
    assert snapshot_calls == {
        "network": 1, "feeds": 0, "paper": 0, "risk": 0, "alerts": 0,
    }


@pytest.mark.parametrize("path", ["/admin/monitoring", "/admin/operations"])
def test_analyst_poll_skips_feeds_and_risk(client, snapshot_calls, path):
    response = client.get(path, headers=_headers("analyst"))
    assert response.status_code == 200
    assert snapshot_calls == {
        "network": 1, "feeds": 0, "paper": 1, "risk": 0, "alerts": 0,
    }


@pytest.mark.parametrize("path", ["/admin/overview", "/admin/risk/status", "/admin/alerts"])
def test_full_snapshot_routes_still_compute_everything(client, snapshot_calls, path):
    response = client.get(path, headers=_headers("analyst"))
    assert response.status_code == 200
    assert snapshot_calls == {
        "network": 1, "feeds": 1, "paper": 1, "risk": 1, "alerts": 1,
    }


@pytest.mark.parametrize("path", ["/admin/monitoring", "/admin/operations"])
def test_viewer_payload_still_withholds_paper(client, path):
    response = client.get(path, headers=_headers("viewer"))
    assert response.status_code == 200
    body = response.json()
    assert body["live_trading_authorized"] is False
    paper = body.get("paper") or body.get("paper_trading") or {}
    assert paper.get("status") == "permission_denied"
