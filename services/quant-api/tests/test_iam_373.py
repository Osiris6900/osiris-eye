"""#373 IAM strike: deny-by-default env, weak tokens, auth-before-validation,
session max-age cap, revoke-all. Paper-only throughout."""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.admin_centre import AdminAuth
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import IdentityService, totp
from osiris_api.control_plane.secrets import EncryptedSecrets
from osiris_api.env_policy import is_development_env, is_weak_token
from osiris_api.main import app
from osiris_api.research_lab import iam

NOW = 1_800_000_000.0
client = TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("env", ["staging", "qa", " production ", "prodcution", "PROD"])
def test_non_development_env_without_token_fails_closed(monkeypatch, env):
    monkeypatch.setenv("OSIRIS_ENV", env)
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    # Shared-token probe on a shared-contract POST (/platform/modules
    # is role-RBAC now and exempt from this middleware).
    assert client.post("/research/portfolio/weights",
                       json={"volatilities": [0.1, 0.2]}).status_code == 503
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("env", ["development", "dev", "local", "test"])
def test_development_env_classification(env):
    assert is_development_env({"OSIRIS_ENV": env})
    assert not is_development_env({"OSIRIS_ENV": "staging"})


@pytest.mark.parametrize("weak", ["password", "changeme", "12345678", "aaaaaaaa",
                                  "short", " placeholder-x", "your-token-here"])
def test_weak_api_token_is_misconfiguration_not_a_credential(monkeypatch, weak):
    assert is_weak_token(weak)
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN", weak)
    resp = client.post("/research/portfolio/weights",
                       json={"volatilities": [0.1, 0.2]},
                       headers={"Authorization": f"Bearer {weak}"})
    assert resp.status_code == 503


@pytest.mark.parametrize("weak", ["password", "changeme", "12345678", "aaaaaaaa"])
def test_weak_admin_token_never_configures_rbac(weak):
    auth = AdminAuth.from_environment(
        {"OSIRIS_ADMIN_TOKENS": json.dumps({"security_admin": weak})})
    assert not auth.configured
    assert auth.resolve(f"Bearer {weak}") is None


def test_unauthenticated_control_plane_query_route_is_401_not_422(monkeypatch, tmp_path):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "c.db"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS",
                       json.dumps({"viewer": "test-viewer-token"}))
    # Required query params missing: auth must win over validation.
    assert client.get("/control-plane/market/bars").status_code == 401
    assert client.get("/control-plane/market/views/paper").status_code == 401


def test_auth_dependency_rejection_keeps_no_store_header(monkeypatch, tmp_path):
    # The auth dependency rejects before handlers that set Cache-Control
    # themselves (incident-record routes); its 401 must not drop no-store.
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "c.db"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS",
                       json.dumps({"viewer": "test-viewer-token"}))
    for path in ("/control-plane/incidents/records",
                 "/control-plane/market/bars"):
        response = client.get(path)
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"


def test_iam_session_max_age_is_capped():
    out = iam.session_valid("analyst", issued_at=0, now=10,
                            max_age_seconds=10 * 365 * 86400)
    assert not out["valid"] and out["reason"] == "invalid_max_age"
    assert iam.session_valid("analyst", issued_at=0, now=10,
                             max_age_seconds=3600)["valid"]


def test_revoke_all_kills_every_session_for_actor_only(tmp_path):
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: NOW)
    tokens = {}
    for actor in ("alice", "bob"):
        seed = identity.enroll(actor, roles=["operator"])
        tokens[actor] = identity.login(
            actor, "operator", totp(seed, int(NOW // 30)), "config")
    # Second alice session at a later TOTP step.
    later = IdentityService(EncryptedSecrets(db, b"a" * 32),
                            clock=lambda: NOW + 31)
    seed = later.secrets.get("totp:alice")
    alice2 = later.login("alice", "operator",
                         totp(seed, int((NOW + 31) // 30)), "config")
    assert later.revoke_all(alice2, "config") == 2
    for dead in (tokens["alice"], alice2):
        with pytest.raises(ValueError, match="invalid_session"):
            later.session(dead, "config")
    assert later.session(tokens["bob"], "config")["actor"] == "bob"
