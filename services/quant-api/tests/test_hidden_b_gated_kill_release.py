"""Releasing the paper kill switch needs risk_officer, not the read token."""
import json

from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.paper_execution import initialize_paper_account, snapshot

TOKENS = {"viewer": "viewer-token-123", "risk_officer": "risk-token-12345"}


def _client(tmp_path, monkeypatch, *, admin=True):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "exec.sqlite3"))
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    if admin:
        monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(TOKENS))
    else:
        monkeypatch.delenv("OSIRIS_ADMIN_TOKENS", raising=False)
    initialize_paper_account("1000")
    return TestClient(app, raise_server_exceptions=False)


def test_engage_is_free_release_is_gated(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.post("/paper/execution/kill-switch",
                       json={"active": True}).status_code == 200
    # Shared-token-only release attempt: no admin header.
    denied = client.post("/paper/execution/kill-switch", json={"active": False})
    assert denied.status_code == 401
    # Authenticated but wrong role.
    denied = client.post(
        "/paper/execution/kill-switch", json={"active": False},
        headers={"X-Osiris-Admin-Authorization": f"Bearer {TOKENS['viewer']}"})
    assert denied.status_code == 403
    assert snapshot()["kill_switch_active"] is True
    # risk_officer may release.
    released = client.post(
        "/paper/execution/kill-switch", json={"active": False},
        headers={"X-Osiris-Admin-Authorization": f"Bearer {TOKENS['risk_officer']}"})
    assert released.status_code == 200
    assert snapshot()["kill_switch_active"] is False
    assert released.json()["live_execution"] is False


def test_release_fails_closed_without_admin_config(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, admin=False)
    assert client.post("/paper/execution/kill-switch",
                       json={"active": True}).status_code == 200
    denied = client.post(
        "/paper/execution/kill-switch", json={"active": False},
        headers={"X-Osiris-Admin-Authorization": "Bearer anything-123456"})
    assert denied.status_code == 503
    assert snapshot()["kill_switch_active"] is True


def test_invalid_active_state_still_422(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    assert client.post("/paper/execution/kill-switch",
                       json={"active": "false"}).status_code == 422
    assert client.post("/paper/execution/kill-switch",
                       json={}).status_code == 422
