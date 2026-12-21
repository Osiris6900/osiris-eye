"""Round-5H Python/Rust paper-signal parity conformance.

Consumes the negative, secret-length and freshness sections of
tests/contracts/paper_signal_v2.json; the Rust p2p-node tests consume
the same sections with the same expectations. Positive vectors and
tamper/legacy cases live in test_r3_paper_signal_contract.py.
"""
import json
import math
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from osiris_api.paper_integration import (
    SCHEMA,
    PaperSignalRequest,
    _ReplayGuard,
    is_fresh,
    observation_message,
    router,
    sign_paper_signal,
    verify_paper_signal,
)

VECTORS = json.loads(
    (Path(__file__).parents[3] / "tests" / "contracts" / "paper_signal_v2.json")
    .read_text(encoding="utf-8"))
SECRET = VECTORS["secret"]


def _basic(**overrides):
    fields = dict(VECTORS["vectors"][0]["fields"])
    fields.update(overrides)
    return PaperSignalRequest(
        schema=SCHEMA, signature=VECTORS["vectors"][0]["signature"], **fields)


def test_negative_vectors_are_rejected_fail_closed():
    assert len(VECTORS["negative_vectors"]) >= 30
    for vector in VECTORS["negative_vectors"]:
        try:
            request = PaperSignalRequest(**vector["payload"])
        except ValidationError:
            continue
        # Parsed payloads (tampered-but-well-formed) must not verify.
        assert not verify_paper_signal(SECRET, request), vector["name"]


def test_secret_length_counts_code_points():
    request = _basic()
    for vector in VECTORS["secret_vectors"]:
        if vector["valid"]:
            assert len(sign_paper_signal(vector["secret"], request)) == 64, vector["name"]
        else:
            with pytest.raises(ValueError):
                sign_paper_signal(vector["secret"], request)
            assert not verify_paper_signal(vector["secret"], request), vector["name"]


def test_unusable_secret_fails_closed_not_500(monkeypatch):
    request = _basic()
    # Surrogateescape bytes from a non-UTF-8 env value, and non-str
    # secrets, are "not configured", never an exception.
    surrogate_secret = "\udcff" * 20
    assert not verify_paper_signal(surrogate_secret, request)
    assert not verify_paper_signal(None, request)
    with pytest.raises(ValueError):
        sign_paper_signal(surrogate_secret, request)
    monkeypatch.setenv("OSIRIS_OBSERVATION_HMAC_KEY", surrogate_secret)
    monkeypatch.setenv("OSIRIS_TRUSTED_PEERS", "peer-a")
    app = FastAPI()
    app.include_router(router)
    payload = {"schema": SCHEMA, **VECTORS["vectors"][0]["fields"],
               "observed_at": int(time.time()),
               "signature": "0" * 64}
    response = TestClient(app).post("/integration/paper-signal", json=payload)
    assert response.status_code == 200
    assert response.json()["reason"] == "trust_not_configured"
    assert response.json()["approved"] is False


def test_mutated_model_cannot_sign_or_verify():
    # Pydantic models are mutable; the Rust signer re-validates, so a
    # model mutated out of contract must fail closed here too instead
    # of canonicalizing values no other implementation would emit.
    for field, value in (("peer_id", "peer-a|evil"), ("quantity", math.nan),
                         ("price", -1.0), ("daily_pnl", math.inf),
                         ("observed_at", 4_102_444_801),
                         ("signature", "not-hex")):
        request = _basic()
        setattr(request, field, value)
        assert not verify_paper_signal(SECRET, request), field
        with pytest.raises(ValueError):
            sign_paper_signal(SECRET, request)
        with pytest.raises(ValueError):
            observation_message(request)


def test_freshness_vectors_match_endpoint_window():
    for vector in VECTORS["freshness_vectors"]:
        request = PaperSignalRequest(**vector["payload"])
        # Every freshness payload is validly signed; only the window
        # decides, boundaries inclusive.
        assert verify_paper_signal(SECRET, request), vector["name"]
        assert is_fresh(request.observed_at, vector["now"]) is vector["expected_fresh"], \
            vector["name"]


def test_replay_guard_single_use_expiry_and_capacity():
    guard = _ReplayGuard(capacity=2)
    assert guard.claim("a", expires_at=1035, now=1000)
    assert not guard.claim("a", expires_at=1035, now=1000)  # replay
    assert guard.claim("b", expires_at=1035, now=1000)
    assert not guard.claim("c", expires_at=1035, now=1000)  # full: fail closed
    # Expired entries are purged, so capacity recovers; an expired
    # signature can be claimed again at the cache layer (the freshness
    # check is what stops the stale observation itself).
    assert guard.claim("c", expires_at=1071, now=1036)
    assert guard.claim("a", expires_at=1071, now=1036)


def test_non_finite_fields_rejected():
    # NaN/Infinity cannot appear in the strict-JSON vectors file.
    for field in ("price", "signal", "quantity",
                  "current_position_notional", "daily_pnl"):
        for value in (math.nan, math.inf, -math.inf):
            with pytest.raises(ValidationError):
                _basic(**{field: value})
