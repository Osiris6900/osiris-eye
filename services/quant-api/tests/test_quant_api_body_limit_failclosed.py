"""Speed slice C: quant-api fail-open scan fixes (paper-only).

- No request-body size cap existed on any of the ~440 routes, many of
  which accept ``dict = Body(...)``: one client could stream an
  unbounded body into JSON parsing / the research store.
- The websocket tick handshake skipped the shared/admin token-reuse
  refusal the HTTP middleware enforces.
- One research observation payload had no size bound in the immutable
  store.
"""
import json

import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from osiris_api.data_store import MAX_PAYLOAD_BYTES, ResearchStore
from osiris_api.main import app
from osiris_api.request_body_limit import (
    DEFAULT_MAX_BODY_BYTES,
    HARD_MAX_BODY_BYTES,
    resolve_max_body_bytes,
)

STRONG_TOKEN = "q7vR2mX9pL4sT8wZ3nB6"  # test-only, not a credential


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "development")
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    monkeypatch.delenv("OSIRIS_MAX_REQUEST_BODY_BYTES", raising=False)
    return TestClient(app, raise_server_exceptions=False)


def test_resolve_cap_defaults_and_bounds():
    assert resolve_max_body_bytes({}) == DEFAULT_MAX_BODY_BYTES
    assert resolve_max_body_bytes(
        {"OSIRIS_MAX_REQUEST_BODY_BYTES": "1024"}) == 1024
    for bad in ("0", "-5", "abc", "1.5", str(HARD_MAX_BODY_BYTES + 1)):
        assert resolve_max_body_bytes(
            {"OSIRIS_MAX_REQUEST_BODY_BYTES": bad}) is None


def test_oversized_declared_body_refused_413(client, monkeypatch):
    monkeypatch.setenv("OSIRIS_MAX_REQUEST_BODY_BYTES", "64")
    body = json.dumps({"quantity": 1, "price": 1, "pad": "x" * 256})
    resp = client.post("/risk/check", content=body,
                       headers={"content-type": "application/json"})
    assert resp.status_code == 413
    assert resp.json()["detail"] == "request_body_too_large"


def test_oversized_chunked_body_refused_413(client, monkeypatch):
    # No Content-Length: the counting wrapper must still refuse.
    monkeypatch.setenv("OSIRIS_MAX_REQUEST_BODY_BYTES", "64")

    def chunks():
        yield b'{"quantity": 1, "price": 1, "pad": "'
        yield b"x" * 256
        yield b'"}'

    resp = client.post("/risk/check", content=chunks(),
                       headers={"content-type": "application/json"})
    assert resp.status_code == 413
    assert resp.json()["detail"] == "request_body_too_large"


def test_body_at_cap_still_served(client, monkeypatch):
    body = json.dumps({"quantity": 1, "price": 1})
    monkeypatch.setenv("OSIRIS_MAX_REQUEST_BODY_BYTES", str(len(body)))
    resp = client.post("/risk/check", content=body,
                       headers={"content-type": "application/json"})
    assert resp.status_code == 200
    assert resp.json()["execution"] == "disabled"


def test_invalid_cap_env_fails_closed_503(client, monkeypatch):
    monkeypatch.setenv("OSIRIS_MAX_REQUEST_BODY_BYTES", "unbounded")
    resp = client.post("/risk/check", json={"quantity": 1, "price": 1})
    assert resp.status_code == 503


def test_get_health_unaffected_by_cap(client, monkeypatch):
    monkeypatch.setenv("OSIRIS_MAX_REQUEST_BODY_BYTES", "64")
    resp = client.get("/health")
    assert resp.status_code in (200, 503)  # store/clock dependent, not 413


def test_websocket_refuses_shared_token_reused_as_admin(client, monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", STRONG_TOKEN)
    monkeypatch.setenv(
        "OSIRIS_ADMIN_TOKENS", json.dumps({"operator": STRONG_TOKEN}))
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
            "/ws/market-data/ticks/BTC-USD",
            headers={"authorization": f"Bearer {STRONG_TOKEN}"}):
        pass


def test_observation_payload_size_capped(tmp_path):
    store = ResearchStore(str(tmp_path / "obs.sqlite3"))
    ok = store.put(
        dataset="d", record_key="k1", source="s",
        event_time="2026-12-23T00:00:00Z",
        available_at="2026-12-23T00:00:00Z",
        payload={"v": 1})
    assert ok["payload"] == {"v": 1}
    with pytest.raises(ValueError, match="payload exceeds size limit"):
        store.put(
            dataset="d", record_key="k2", source="s",
            event_time="2026-12-23T00:00:00Z",
            available_at="2026-12-23T00:00:00Z",
            payload={"blob": "x" * (MAX_PAYLOAD_BYTES + 1)})
