"""#373/#374: admin rotation overlap, role separation, shared throttling.

Paper-only throughout; nothing here authorizes live trading. The gaps
closed: admin role tokens had no rotation overlap (rotating one
invalidated clients instantly), a role token equal to the shared API
credential was honoured on the middleware-exempt admin/control-plane
routes, failed guesses on those routes were unthrottled, and the
credential inventory neither listed the rotation-overlap credentials
nor flagged secret reuse across surfaces.
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from osiris_api.admin_centre import AdminAuth
from osiris_api.auth_floor import shared_token_misconfiguration
from osiris_api.auth_throttle import SHARED_AUTH_THROTTLE
from osiris_api.control_plane.secrets import credential_inventory
from osiris_api.main import app

NOW = 1_800_000_000.0
CURRENT = {"viewer": "cur-viewer-9f2e71aa44", "operator": "cur-operator-7c1d55e0aa"}
PREVIOUS = {"viewer": "old-viewer-44bd90c2bb", "operator": "old-operator-83aa10f6cc"}
SHARED = "shared-api-credential-0123456789"


@pytest.fixture(autouse=True)
def _clean_throttle():
    SHARED_AUTH_THROTTLE.reset()
    yield
    SHARED_AUTH_THROTTLE.reset()


def _env(**extra):
    env = {"OSIRIS_ADMIN_TOKENS": json.dumps(CURRENT)}
    env.update(extra)
    return env


def _previous_env(previous=PREVIOUS, expiry=NOW + 3600, **extra):
    env = _env(
        OSIRIS_ADMIN_TOKENS_PREVIOUS=json.dumps(previous),
        OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT=str(expiry),
    )
    env.update(extra)
    return env


# --- #374 admin rotation overlap ----------------------------------------

def test_previous_admin_tokens_honoured_inside_overlap():
    auth = AdminAuth.from_environment(_previous_env(), now=NOW)
    assert auth.configured
    assert auth.resolve(f"Bearer {PREVIOUS['viewer']}") == "viewer"
    assert auth.resolve(f"Bearer {PREVIOUS['operator']}") == "operator"
    assert auth.resolve(f"Bearer {CURRENT['viewer']}") == "viewer"
    assert auth.previous_roles == ("operator", "viewer")
    assert PREVIOUS["viewer"] in auth.secrets()


@pytest.mark.parametrize("expiry", [NOW - 1, NOW, NOW + 8 * 24 * 3600])
def test_previous_admin_tokens_ignored_outside_capped_window(expiry):
    auth = AdminAuth.from_environment(_previous_env(expiry=expiry), now=NOW)
    assert auth.configured  # current tokens never blocked by overlap defects
    assert auth.resolve(f"Bearer {PREVIOUS['viewer']}") is None
    assert auth.resolve(f"Bearer {CURRENT['viewer']}") == "viewer"
    assert auth.previous_roles == ()


def test_previous_admin_tokens_require_expiry():
    env = _env(OSIRIS_ADMIN_TOKENS_PREVIOUS=json.dumps(PREVIOUS))
    auth = AdminAuth.from_environment(env, now=NOW)
    assert auth.resolve(f"Bearer {PREVIOUS['viewer']}") is None


@pytest.mark.parametrize("previous", [
    {"viewer": "short"},                                            # weak
    {"viewer": PREVIOUS["viewer"], "operator": PREVIOUS["viewer"]},  # dup
    {"viewer": CURRENT["operator"]},                                 # = current
    {"security_admin": "old-secadmin-5b77c31ddd"},                   # removed role
    {"bogus_role": "old-bogus-0123456789abcd"},                      # unknown role
])
def test_defective_previous_map_ignored_wholesale(previous):
    auth = AdminAuth.from_environment(_previous_env(previous), now=NOW)
    assert auth.configured
    assert auth.previous_roles == ()
    assert auth.resolve(f"Bearer {CURRENT['operator']}") == "operator"


def test_malformed_previous_map_ignored():
    env = _env(OSIRIS_ADMIN_TOKENS_PREVIOUS="{not json",
               OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT=str(NOW + 60))
    auth = AdminAuth.from_environment(env, now=NOW)
    assert auth.configured and auth.previous_roles == ()


def test_previous_equal_to_shared_credential_ignored():
    auth = AdminAuth.from_environment(
        _previous_env({"viewer": SHARED}, OSIRIS_API_TOKEN=SHARED), now=NOW)
    assert auth.configured
    assert auth.resolve(f"Bearer {SHARED}") is None


# --- #373 role separation on exempt surfaces -----------------------------

@pytest.mark.parametrize("shared_env", ["OSIRIS_API_TOKEN",
                                        "OSIRIS_API_TOKEN_PREVIOUS"])
def test_admin_token_equal_to_shared_credential_fails_closed(shared_env):
    env = _env(**{shared_env: CURRENT["operator"]})
    auth = AdminAuth.from_environment(env, now=NOW)
    assert not auth.configured
    assert auth.resolve(f"Bearer {CURRENT['operator']}") is None


def test_shared_misconfiguration_checks_previous_admin_map():
    env = {"OSIRIS_API_TOKEN": SHARED,
           "OSIRIS_ADMIN_TOKENS": json.dumps(CURRENT),
           "OSIRIS_ADMIN_TOKENS_PREVIOUS": json.dumps({"viewer": SHARED})}
    assert shared_token_misconfiguration(env) is True
    env["OSIRIS_ADMIN_TOKENS_PREVIOUS"] = json.dumps(PREVIOUS)
    assert shared_token_misconfiguration(env) is False


# --- #373 throttling on admin / control-plane surfaces -------------------

def _client_env(monkeypatch, tmp_path, **extra):
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(CURRENT))
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    for name in ("OSIRIS_ADMIN_TOKENS_PREVIOUS",
                 "OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT",
                 "OSIRIS_API_TOKEN", "OSIRIS_API_TOKEN_PREVIOUS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in extra.items():
        monkeypatch.setenv(name, value)
    return TestClient(app, raise_server_exceptions=False)


def test_admin_failures_lock_out_even_correct_token(monkeypatch, tmp_path):
    client = _client_env(monkeypatch, tmp_path)
    bad = {"Authorization": "Bearer wrong-guess-0123456789"}
    for _ in range(20):
        assert client.get("/admin/overview", headers=bad).status_code == 401
    # X-Forwarded-For rotation must not mint a fresh identity.
    locked = client.get(
        "/admin/overview",
        headers={"Authorization": f"Bearer {CURRENT['viewer']}",
                 "X-Forwarded-For": "203.0.113.99"})
    assert locked.status_code == 429
    assert int(locked.headers["Retry-After"]) >= 1


def test_control_plane_failures_lock_out(monkeypatch, tmp_path):
    client = _client_env(monkeypatch, tmp_path)
    bad = {"Authorization": "Bearer wrong-guess-0123456789"}
    for _ in range(20):
        assert client.get("/control-plane/status",
                          headers=bad).status_code == 401
    locked = client.get(
        "/control-plane/status",
        headers={"Authorization": f"Bearer {CURRENT['viewer']}"})
    assert locked.status_code == 429
    assert locked.json()["detail"] == "authentication_throttled"


def test_failures_count_across_credential_surfaces(monkeypatch, tmp_path):
    client = _client_env(monkeypatch, tmp_path, OSIRIS_ENV="production",
                         OSIRIS_API_TOKEN=SHARED)
    bad = {"Authorization": "Bearer wrong-guess-0123456789"}
    for _ in range(10):
        assert client.get("/admin/overview", headers=bad).status_code == 401
    for _ in range(10):
        assert client.post("/research/portfolio/weights",
                           json={"volatilities": [0.1, 0.2]},
                           headers=bad).status_code == 401
    # Neither surface can be probed further, even with valid credentials.
    assert client.get(
        "/admin/overview",
        headers={"Authorization": f"Bearer {CURRENT['viewer']}"}
    ).status_code == 429
    assert client.post(
        "/research/portfolio/weights", json={"volatilities": [0.1, 0.2]},
        headers={"Authorization": f"Bearer {SHARED}"}).status_code == 429


def test_success_clears_failure_history(monkeypatch, tmp_path):
    client = _client_env(monkeypatch, tmp_path)
    bad = {"Authorization": "Bearer wrong-guess-0123456789"}
    good = {"Authorization": f"Bearer {CURRENT['viewer']}"}
    for _ in range(2):
        for _ in range(19):
            assert client.get("/admin/overview",
                              headers=bad).status_code == 401
        assert client.get("/admin/overview", headers=good).status_code == 200


def test_previous_admin_token_works_over_http(monkeypatch, tmp_path):
    client = _client_env(
        monkeypatch, tmp_path,
        OSIRIS_ADMIN_TOKENS_PREVIOUS=json.dumps(PREVIOUS),
        OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT=str(time.time() + 3600))
    response = client.get(
        "/admin/overview",
        headers={"Authorization": f"Bearer {PREVIOUS['viewer']}"})
    assert response.status_code == 200
    assert PREVIOUS["viewer"] not in response.text


# --- #374 credential inventory -------------------------------------------

def test_inventory_lists_overlap_credentials_and_flags_bad_expiry():
    out = credential_inventory(
        {"OSIRIS_API_TOKEN_PREVIOUS": "old-shared-0123456789abcd",
         "OSIRIS_ADMIN_TOKENS_PREVIOUS": json.dumps(PREVIOUS)},
        now=NOW)
    by_name = {row["name"]: row["status"] for row in out["entries"]}
    assert by_name["OSIRIS_API_TOKEN_PREVIOUS"] == "rotation_overlap_invalid"
    assert by_name["OSIRIS_ADMIN_TOKENS_PREVIOUS"] == "rotation_overlap_invalid"
    assert out["fail_closed"] is True

    valid = credential_inventory(
        {"OSIRIS_API_TOKEN_PREVIOUS": "old-shared-0123456789abcd",
         "OSIRIS_API_TOKEN_PREVIOUS_EXPIRES_AT": str(NOW + 3600)},
        now=NOW)
    by_name = {row["name"]: row["status"] for row in valid["entries"]}
    assert by_name["OSIRIS_API_TOKEN_PREVIOUS"] == "configured"
    assert valid["fail_closed"] is False


def test_inventory_flags_secret_reuse_by_label_only():
    out = credential_inventory(
        {"OSIRIS_API_TOKEN": SHARED, "OSIRIS_SESSION_SECRET": SHARED,
         "OSIRIS_ADMIN_TOKENS": json.dumps(CURRENT),
         "OSIRIS_ADMIN_TOKENS_PREVIOUS": json.dumps(
             {"viewer": CURRENT["operator"]}),
         "OSIRIS_ADMIN_TOKENS_PREVIOUS_EXPIRES_AT": str(NOW + 3600)},
        now=NOW)
    assert out["fail_closed"] is True
    assert "OSIRIS_API_TOKEN" in out["reused_credentials"]
    assert "OSIRIS_SESSION_SECRET" in out["reused_credentials"]
    assert "OSIRIS_ADMIN_TOKENS:operator" in out["reused_credentials"]
    assert "OSIRIS_ADMIN_TOKENS_PREVIOUS:viewer" in out["reused_credentials"]
    assert SHARED not in json.dumps(out)
    assert CURRENT["operator"] not in json.dumps(out)


def test_inventory_clean_when_credentials_distinct():
    out = credential_inventory(
        {"OSIRIS_API_TOKEN": SHARED,
         "OSIRIS_SESSION_SECRET": "distinct-session-0123456789",
         "OSIRIS_ADMIN_TOKENS": json.dumps(CURRENT)},
        now=NOW)
    assert out["reused_credentials"] == []
    assert out["fail_closed"] is False
    assert out["live_trading_authorized"] is False


def test_unauthenticated_polling_never_locks_peer(monkeypatch, tmp_path):
    # Dashboards poll RBAC endpoints before login; a missing credential
    # is not a guess and must not lock the peer out (web-browser e2e).
    client = _client_env(monkeypatch, tmp_path, OSIRIS_ENV="production",
                         OSIRIS_API_TOKEN=SHARED)
    for _ in range(25):
        assert client.get("/admin/overview").status_code == 401
        assert client.get("/control-plane/status").status_code == 401
        assert client.post("/research/portfolio/weights",
                           json={"volatilities": [0.1, 0.2]}
                           ).status_code == 401
    assert client.get(
        "/admin/overview",
        headers={"Authorization": f"Bearer {CURRENT['viewer']}"}
    ).status_code == 200
    assert client.post(
        "/research/portfolio/weights", json={"volatilities": [0.1, 0.2]},
        headers={"Authorization": f"Bearer {SHARED}"}).status_code == 200


def test_scheme_only_header_is_not_a_presented_credential(monkeypatch, tmp_path):
    # authorizationHeader('') in the web app yields "Bearer " pre-login.
    from osiris_api.auth_throttle import credential_presented

    assert credential_presented("Bearer ") is False
    assert credential_presented("Bearer") is False
    assert credential_presented("Session  ") is False
    assert credential_presented("") is False
    assert credential_presented(None) is False
    assert credential_presented("Bearer abc") is True
    assert credential_presented("abc") is True
    client = _client_env(monkeypatch, tmp_path)
    for _ in range(25):
        assert client.get(
            "/admin/overview",
            headers={"Authorization": "Bearer "}).status_code == 401
        assert client.get(
            "/control-plane/status",
            headers={"Authorization": "Bearer "}).status_code == 401
    assert client.get(
        "/admin/overview",
        headers={"Authorization": f"Bearer {CURRENT['viewer']}"}
    ).status_code == 200
