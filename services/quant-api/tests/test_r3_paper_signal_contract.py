"""Round-3 cross-service contract: osiris.paper-signal.v2 golden vectors.

The same vectors file is consumed by the Rust p2p-node tests and the web
TypeScript tests; all three implementations must reproduce the canonical
message and HMAC signature byte-for-byte. The pre-v2 unversioned format
must be rejected fail-closed, with no legacy fallback.
"""
import hashlib
import hmac
import json
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from osiris_api.paper_integration import (
    SCHEMA,
    PaperSignalRequest,
    observation_message,
    router,
    sign_paper_signal,
    verify_paper_signal,
)

VECTORS = json.loads(
    (Path(__file__).parents[3] / "tests" / "contracts" / "paper_signal_v2.json")
    .read_text(encoding="utf-8"))
SECRET = VECTORS["secret"]


def _request(fields, signature="0" * 64):
    return PaperSignalRequest(schema=SCHEMA, signature=signature, **fields)


def _client(monkeypatch, secret=SECRET):
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", secret)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _fresh_payload(**overrides):
    fields = {"peer_id": "peer-a", "instrument": "BTC-USD",
              "observed_at": int(time.time()), "price": 100.0, "signal": 0.8,
              "quantity": 1.0, "current_position_notional": 0.0, "daily_pnl": 0.0}
    fields.update(overrides)
    payload = {"schema": SCHEMA, **fields}
    payload["signature"] = sign_paper_signal(SECRET, _request(fields))
    return payload


def test_golden_vectors_match_canonical_message_and_signature():
    assert VECTORS["schema"] == SCHEMA
    assert len(VECTORS["vectors"]) >= 4
    for vector in VECTORS["vectors"]:
        request = _request(vector["fields"], signature=vector["signature"])
        assert observation_message(request).decode("utf-8") == vector["canonical_message"], vector["name"]
        assert sign_paper_signal(SECRET, request) == vector["signature"], vector["name"]
        assert verify_paper_signal(SECRET, request), vector["name"]


def test_every_signed_field_tamper_breaks_verification():
    vector = VECTORS["vectors"][0]
    tampered = {
        "peer_id": "peer-b", "instrument": "ETH-USD",
        "observed_at": vector["fields"]["observed_at"] + 1,
        "price": 100.00000001, "signal": 0.80000001, "quantity": 1.00000001,
        "current_position_notional": 0.00000001, "daily_pnl": 0.00000001,
    }
    for field, value in tampered.items():
        fields = {**vector["fields"], field: value}
        request = _request(fields, signature=vector["signature"])
        assert not verify_paper_signal(SECRET, request), field


def test_legacy_unversioned_format_is_rejected(monkeypatch):
    client = _client(monkeypatch)
    payload = _fresh_payload()
    # Pre-v2 payload: no schema field at all.
    legacy = {k: v for k, v in payload.items() if k != "schema"}
    assert client.post("/integration/paper-signal", json=legacy).status_code == 422
    # Wrong/old schema values are not negotiated down.
    for schema in ("osiris.paper-signal.v1", "osiris.observation.v1", ""):
        response = client.post(
            "/integration/paper-signal", json={**payload, "schema": schema})
        assert response.status_code == 422, schema
    # A signature over the pre-v2 canonical message (no schema prefix)
    # must not verify under v2, even with the v2 schema field present.
    fields = {k: payload[k] for k in (
        "peer_id", "instrument", "observed_at", "price", "signal",
        "quantity", "current_position_notional", "daily_pnl")}
    legacy_message = (
        f"{fields['peer_id']}|{fields['instrument']}|{fields['observed_at']}|"
        f"{fields['price']:.8f}|{fields['signal']:.8f}|{fields['quantity']:.8f}|"
        f"{fields['current_position_notional']:.8f}|{fields['daily_pnl']:.8f}"
    ).encode("utf-8")
    legacy_signed = {**payload, "signature": hmac.new(
        SECRET.encode(), legacy_message, hashlib.sha256).hexdigest()}
    response = client.post("/integration/paper-signal", json=legacy_signed)
    assert response.json()["approved"] is False
    assert response.json()["reason"] == "invalid_observation_signature"
    assert response.json()["live_trading_authorized"] is False


def test_unknown_fields_and_separator_injection_are_rejected(monkeypatch):
    client = _client(monkeypatch)
    payload = _fresh_payload()
    response = client.post(
        "/integration/paper-signal", json={**payload, "live_trading": True})
    assert response.status_code == 422
    for field, value in (("peer_id", "peer-a|BTC-USD"),
                         ("instrument", "BTC|USD"),
                         ("peer_id", "peer a"), ("instrument", "BTC USD")):
        with pytest.raises(ValidationError):
            PaperSignalRequest(**{**payload, field: value})


def test_boolean_and_out_of_range_fields_are_rejected(monkeypatch):
    client = _client(monkeypatch)
    payload = _fresh_payload()
    for field, value in (("quantity", True), ("daily_pnl", False),
                         ("observed_at", True), ("price", "100"),
                         ("observed_at", float(payload["observed_at"])),
                         ("price", 1e16),
                         ("quantity", 1e16), ("daily_pnl", -1e16),
                         ("current_position_notional", 1e16),
                         ("observed_at", 4_102_444_801)):
        response = client.post(
            "/integration/paper-signal", json={**payload, field: value})
        assert response.status_code == 422, (field, value)


def test_negative_zero_canonicalizes_and_stays_single_use(monkeypatch):
    client = _client(monkeypatch)
    signed_negative_zero = _fresh_payload(daily_pnl=-0.0, signal=0.8)
    # Same signature must verify for +0.0 (one canonical form), and the
    # second submission is a replay of the first, not a fresh approval.
    first = client.post("/integration/paper-signal", json=signed_negative_zero)
    assert first.json()["approved"] is True
    assert first.json()["schema"] == SCHEMA
    assert first.json()["live_trading_authorized"] is False
    replay = client.post(
        "/integration/paper-signal",
        json={**signed_negative_zero, "daily_pnl": 0.0})
    assert replay.json()["approved"] is False
    assert replay.json()["reason"] == "observation_replayed"


def test_secret_length_boundary_is_16_characters(monkeypatch):
    request = _request(VECTORS["vectors"][0]["fields"])
    with pytest.raises(ValueError):
        sign_paper_signal("x" * 15, request)
    assert len(sign_paper_signal("x" * 16, request)) == 64
    assert not verify_paper_signal("x" * 15, request)
    client = _client(monkeypatch, secret="x" * 15)
    response = client.post("/integration/paper-signal", json=_fresh_payload())
    assert response.json()["reason"] == "trust_not_configured"
    assert response.json()["approved"] is False
