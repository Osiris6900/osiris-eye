"""Round-2 bug hunt: signed paper-signal replay / unsigned quantity.

The HMAC covered peer/instrument/time/price/signal but NOT quantity,
current_position_notional or daily_pnl, so a captured signed observation
could be re-submitted with a larger quantity and a doctored daily_pnl.
The same signed payload could also be replayed repeatedly inside the
30-second freshness window, each time returning approved=true.
"""
import hashlib
import hmac
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.paper_integration import (
    PaperSignalRequest, observation_message, router)

SECRET = "test-secret-0123456789abcdef"


def _client(monkeypatch):
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", SECRET)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _signed(**overrides):
    payload = dict(schema="osiris.paper-signal.v2", peer_id="peer-a", instrument="BTC-USD",
                   observed_at=int(time.time()), price=100.0, signal=0.8,
                   quantity=1.0, current_position_notional=0.0, daily_pnl=0.0)
    payload.update(overrides)
    wire = PaperSignalRequest(**payload, signature="0" * 64)
    payload["signature"] = hmac.new(
        SECRET.encode(), observation_message(wire), hashlib.sha256).hexdigest()
    return payload


def test_replay_of_signed_observation_is_rejected(monkeypatch):
    client = _client(monkeypatch)
    payload = _signed()
    first = client.post("/integration/paper-signal", json=payload)
    assert first.json()["approved"] is True
    second = client.post("/integration/paper-signal", json=payload)
    assert second.json()["approved"] is False
    assert second.json()["reason"] == "observation_replayed"


def test_quantity_tamper_breaks_signature(monkeypatch):
    client = _client(monkeypatch)
    payload = _signed(quantity=1.0)
    payload["quantity"] = 50.0  # unsigned field before the fix
    response = client.post("/integration/paper-signal", json=payload)
    assert response.json()["approved"] is False
    assert response.json()["reason"] == "invalid_observation_signature"


def test_daily_pnl_tamper_breaks_signature(monkeypatch):
    client = _client(monkeypatch)
    payload = _signed(daily_pnl=-5000.0)
    payload["daily_pnl"] = 0.0
    response = client.post("/integration/paper-signal", json=payload)
    assert response.json()["approved"] is False
    assert response.json()["reason"] == "invalid_observation_signature"


def test_weak_hmac_secret_is_not_configured(monkeypatch):
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", "short")
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).post("/integration/paper-signal",
                                    json=_signed())
    assert response.json()["approved"] is False
    assert response.json()["reason"] == "trust_not_configured"
