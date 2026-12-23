"""#373/#374: failed-auth throttling, token rotation overlap, headers.

Paper-only throughout; nothing here authorizes live trading.
"""
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api.auth_floor import previous_token_acceptable
from osiris_api.auth_throttle import FailedAuthThrottle
from osiris_api.main import _auth_throttle, app

client = TestClient(app, raise_server_exceptions=False)
TOKEN = "current-token-0123456789abcdef"
PREVIOUS = "previous-token-0123456789abcde"
PROBE = "/research/portfolio/weights"
BODY = {"volatilities": [0.1, 0.2]}


@pytest.fixture(autouse=True)
def _clean_throttle():
    _auth_throttle.reset()
    yield
    _auth_throttle.reset()


def _env(monkeypatch, **extra):
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN", TOKEN)
    for name in ("OSIRIS_API_TOKEN_PREVIOUS",
                 "OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT",
                 "OSIRIS_ADMIN_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in extra.items():
        monkeypatch.setenv(name, value)


# --- throttle unit behaviour -------------------------------------------

def test_throttle_locks_after_threshold_and_expires():
    throttle = FailedAuthThrottle(max_failures=3, window_seconds=60,
                                  lockout_seconds=30)
    assert throttle.record_failure("1.2.3.4", now=100.0) is None
    assert throttle.record_failure("1.2.3.4", now=101.0) is None
    assert throttle.record_failure("1.2.3.4", now=102.0) == 30.0
    assert throttle.retry_after("1.2.3.4", now=110.0) == 22.0
    assert throttle.retry_after("1.2.3.4", now=133.0) is None
    # Other peers are unaffected.
    assert throttle.retry_after("5.6.7.8", now=110.0) is None


def test_throttle_success_clears_and_window_slides():
    throttle = FailedAuthThrottle(max_failures=2, window_seconds=10,
                                  lockout_seconds=30)
    throttle.record_failure("peer", now=0.0)
    throttle.record_success("peer")
    assert throttle.record_failure("peer", now=1.0) is None
    # First failure fell out of the window: no lockout.
    assert throttle.record_failure("peer", now=100.0) is None


def test_throttle_unknown_peer_shares_bucket_and_bad_clock_fails_closed():
    throttle = FailedAuthThrottle(max_failures=1, lockout_seconds=30)
    throttle.record_failure(None, now=50.0)
    assert throttle.retry_after("", now=55.0) is not None
    assert throttle.retry_after(object(), now=float("nan")) == 30.0
    # Backwards clock neither clears nor extends past the duration.
    assert throttle.retry_after(None, now=0.0) == 30.0


def test_throttle_never_evicts_locked_peer():
    throttle = FailedAuthThrottle(max_failures=1, lockout_seconds=30,
                                  max_tracked_peers=2)
    throttle.record_failure("locked-a", now=0.0)
    throttle.record_failure("locked-b", now=0.0)
    # Table full of locked peers: a new failure is refused (locked),
    # and the original lockouts survive.
    assert throttle.record_failure("new-peer", now=1.0) == 30.0
    assert throttle.retry_after("locked-a", now=1.0) is not None


# --- middleware wiring ---------------------------------------------------

def test_middleware_throttles_repeated_bad_tokens(monkeypatch):
    _env(monkeypatch)
    for _ in range(20):
        response = client.post(
            PROBE, json=BODY,
            headers={"Authorization": "Bearer wrong-token-0123456789"})
        assert response.status_code == 401
    locked = client.post(
        PROBE, json=BODY,
        headers={"Authorization": "Bearer wrong-token-0123456789"})
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) >= 1
    # Even the correct token is refused during lockout (no oracle).
    correct = client.post(PROBE, json=BODY,
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert correct.status_code == 429


def test_security_headers_on_api_and_health(monkeypatch):
    _env(monkeypatch)
    response = client.post(PROBE, json=BODY,
                           headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == "no-store"
    health = client.get("/health")
    assert health.headers["X-Content-Type-Options"] == "nosniff"


# --- rotation overlap (#374) ---------------------------------------------

def _rotation_env(monkeypatch, expires_at):
    _env(monkeypatch, OSIRIS_API_TOKEN_PREVIOUS=PREVIOUS,
         OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT=str(expires_at))


def test_previous_token_accepted_inside_window(monkeypatch):
    _rotation_env(monkeypatch, time.time() + 3600)
    response = client.post(PROBE, json=BODY,
                           headers={"Authorization": f"Bearer {PREVIOUS}"})
    assert response.status_code == 200
    current = client.post(PROBE, json=BODY,
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert current.status_code == 200


@pytest.mark.parametrize("expires_offset", [-60, 30 * 24 * 3600])
def test_previous_token_rejected_expired_or_overlong(monkeypatch,
                                                     expires_offset):
    _rotation_env(monkeypatch, time.time() + expires_offset)
    response = client.post(PROBE, json=BODY,
                           headers={"Authorization": f"Bearer {PREVIOUS}"})
    assert response.status_code == 401


def test_previous_token_rejected_without_expiry_or_when_weak(monkeypatch):
    _env(monkeypatch, OSIRIS_API_TOKEN_PREVIOUS=PREVIOUS)
    assert client.post(
        PROBE, json=BODY,
        headers={"Authorization": f"Bearer {PREVIOUS}"}).status_code == 401
    _env(monkeypatch, OSIRIS_API_TOKEN_PREVIOUS="changeme",
         OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT=str(time.time() + 3600))
    assert client.post(
        PROBE, json=BODY,
        headers={"Authorization": "Bearer changeme"}).status_code == 401


def test_previous_token_same_as_current_or_admin_is_not_rotation():
    now = 1_800_000_000.0
    base = {"OSIRIS_API_TOKEN": TOKEN,
            "OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT": str(now + 3600)}
    assert previous_token_acceptable(
        {**base, "OSIRIS_API_TOKEN_PREVIOUS": TOKEN}, now=now) is None
    assert previous_token_acceptable(
        {**base, "OSIRIS_API_TOKEN_PREVIOUS": PREVIOUS,
         "OSIRIS_ADMIN_TOKENS": '{"security_admin": "%s"}' % PREVIOUS},
        now=now) is None
    assert previous_token_acceptable(
        {**base, "OSIRIS_API_TOKEN_PREVIOUS": PREVIOUS},
        now=float("nan")) is None
