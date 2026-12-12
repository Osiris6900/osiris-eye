import base64
import hashlib
import json
import os
import time
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from osiris_api.admin_centre import PERMISSIONS
from osiris_api.control_plane.api import SCOPES, router
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import (
    IDENTITY_AUDIT,
    KNOWN_ROLES,
    LEAST_PRIVILEGED_ROLE,
    ROLE_GRANT_MISSING,
    ROLE_GRANTS,
    ROLE_NOT_GRANTED,
    UNKNOWN_ROLE,
    IdentityService,
    totp,
)
from osiris_api.control_plane.secrets import EncryptedSecrets, VaultSecrets


def test_rfc6238_vector_and_sessions(tmp_path):
    seed = base64.b32encode(b"12345678901234567890").decode()
    assert totp(seed, 1, digits=8) == "94287082"
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    secret = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config-a")
    assert identity.session(token, "config-a")["actor"] == "alice"
    with pytest.raises(ValueError, match="replayed"):
        identity.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config-a")
    with pytest.raises(ValueError, match="already_enrolled"):
        identity.enroll("alice", roles=["analyst"])
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "rotated-config")
    identity.logout(token, "config-a")
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "config-a")
    now[0] += 30
    second = identity.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config-a")
    now[0] += 901
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(second, "config-a")


def test_mfa_lockout_persists_across_restarts(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    for _ in range(5):
        with pytest.raises(ValueError):
            identity.verify("alice", "bad")
    restarted = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    with pytest.raises(ValueError, match="unavailable"):
        restarted.verify("alice", totp(seed, int(now[0] // 30)))
    now[0] += 301
    restarted.verify("alice", totp(seed, int(now[0] // 30)))


def test_expired_session_cannot_revive_after_clock_rollback_and_restart(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    now[0] += 901
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "config")
    now[0] -= 900
    restarted = IdentityService(EncryptedSecrets(Database(db.path), b"a" * 32),
                                clock=lambda: now[0])
    with pytest.raises(ValueError, match="clock_rollback"):
        restarted.session(token, "config")


def test_expired_enrollment_cannot_revive_after_refusal_and_clock_rollback(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    now[0] += 601
    with pytest.raises(ValueError, match="mfa_unavailable"):
        identity.verify("alice", totp(seed, int(now[0] // 30)))
    now[0] -= 600
    restarted = IdentityService(EncryptedSecrets(Database(db.path), b"a" * 32),
                                clock=lambda: now[0])
    with pytest.raises(ValueError, match="identity_clock_rollback"):
        restarted.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    assert db.list("sessions") == []
    assert db.get("mfa", "alice")["value"]["confirmed"] is False


def test_refused_reenrollment_fences_expired_sessions_without_changing_seed(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    store = EncryptedSecrets(db, b"a" * 32)
    identity = IdentityService(store, clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    original = db.get("mfa", "alice")
    now[0] += 901
    with pytest.raises(ValueError, match="mfa_already_enrolled"):
        identity.enroll("alice", roles=["analyst"])
    assert db.get("mfa", "alice") == original
    assert store.get("totp:alice") == seed
    now[0] -= 900
    restarted = IdentityService(EncryptedSecrets(Database(db.path), b"a" * 32),
                                clock=lambda: now[0])
    with pytest.raises(ValueError, match="identity_clock_rollback"):
        restarted.session(token, "config")


def test_superseded_seed_cannot_confirm_replaced_enrollment(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    db = Database(str(tmp_path / "identity.db"))
    store = EncryptedSecrets(db, b"a" * 32)
    identity = IdentityService(store, clock=lambda: now)
    monkeypatch.setattr("osiris_api.control_plane.identity.secrets.token_bytes", lambda size: b"a" * size)
    old_seed = identity.enroll("alice", roles=["analyst"])
    old_code = totp(old_seed, int(now // 30))
    original_transaction = identity._timed_transaction
    replacement = []

    @contextmanager
    def supersede_before_verification_lock():
        # Re-enrollment wins immediately before verification acquires its lock.
        # Reading the seed before that lock would confirm the new state with
        # the superseded seed, even though seed and state were replaced together.
        if not replacement:
            replacement.append(None)
            monkeypatch.setattr("osiris_api.control_plane.identity.secrets.token_bytes", lambda size: b"b" * size)
            replacement[0] = identity.enroll("alice", roles=["analyst"])
        with original_transaction() as transaction:
            yield transaction

    monkeypatch.setattr(identity, "_timed_transaction", supersede_before_verification_lock)
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.login("alice", "analyst", old_code, "config")
    assert replacement[0] != old_seed
    assert store.get("totp:alice") == replacement[0]
    assert db.get("mfa", "alice")["value"]["confirmed"] is False
    assert db.list("sessions") == []

    restarted = IdentityService(EncryptedSecrets(Database(db.path), b"a" * 32), clock=lambda: now)
    token = restarted.login("alice", "analyst", totp(replacement[0], int(now // 30)), "config")
    assert restarted.session(token, "config")["actor"] == "alice"


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -1, "bad", True, 1e40])
def test_invalid_identity_clock_never_accepts_session(tmp_path, invalid):
    now = [1_800_000_000.0]
    identity = IdentityService(EncryptedSecrets(Database(str(tmp_path / "identity.db")),
                                                b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    now[0] = invalid
    with pytest.raises(ValueError, match="invalid_identity_clock"):
        identity.session(token, "config")


def test_secrets_are_encrypted_and_bound_to_name(tmp_path):
    db = Database(str(tmp_path / "secrets.db"))
    vault = EncryptedSecrets(db, b"a" * 32)
    vault.put("provider-a", "TEST-SECRET-DO-NOT-USE")
    assert b"TEST-SECRET-DO-NOT-USE" not in (tmp_path / "secrets.db").read_bytes()
    assert vault.get("provider-a") == "TEST-SECRET-DO-NOT-USE"
    record = db.get("secrets", "provider-a")["value"]
    db.put("secrets", "provider-b", record)
    with pytest.raises(ValueError, match="decryption"):
        vault.get("provider-b")
    with pytest.raises(ValueError, match="decryption"):
        EncryptedSecrets(db, b"b" * 32).get("provider-a")


def test_vault_never_echoes_upstream_secrets():
    class Broken:
        def request(self, *args, **kwargs):
            raise ValueError("LEAKED-SECRET")

    vault = VaultSecrets("https://vault.example.invalid", "TEST-TOKEN", Broken())
    with pytest.raises(ValueError, match="^vault_read_failed$"):
        vault.get("provider-a")
    with pytest.raises(ValueError):
        VaultSecrets("http://vault.example.invalid", "TEST-TOKEN", Broken())


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.db"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv(
        "OSIRIS_ADMIN_TOKENS",
        json.dumps(
            {
                "analyst": "test-analyst-token",
                "operator": "test-operator-token",
                "viewer": "test-viewer-token",
            }
        ),
    )
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def session(client, role):
    header = {"Authorization": "Bearer test-" + role + "-token"}
    enrollment = client.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    code = totp(enrollment.json()["secret"], int(time.time() // 30))
    login = client.post("/control-plane/auth/login", headers=header, json={"code": code})
    assert login.status_code == 200, login.text
    return {"Authorization": "Session " + login.json()["session_token"]}


def test_api_defaults_closed_and_viewer_cannot_read_research(api, monkeypatch):
    assert api.get("/control-plane/status").status_code == 401
    viewer = {"Authorization": "Bearer test-viewer-token"}
    assert api.get("/control-plane/status", headers=viewer).status_code == 200
    assert api.get("/control-plane/reports", headers=viewer).status_code == 403
    assert api.get("/control-plane/jobs", headers=viewer).status_code == 403
    monkeypatch.delenv("OSIRIS_CONTROL_DB")
    assert api.get("/control-plane/status", headers=viewer).status_code == 503


def test_reviewed_job_flow_and_fenced_api_authorization(api):
    payload = {
        "id": "experiment-1",
        "tool": "backtest",
        "payload": {"signals": [0, 1, 0], "asset_returns": [0, 0.1, -0.1]},
    }
    assert (
        api.post(
            "/control-plane/agents/requests",
            headers={"Authorization": "Bearer test-analyst-token"},
            json=payload,
        ).status_code
        == 403
    )
    analyst, operator = session(api, "analyst"), session(api, "operator")
    assert (
        api.post("/control-plane/agents/requests", headers=analyst, json=payload).json()["status"]
        == "awaiting_review"
    )
    assert (
        api.post("/control-plane/agents/experiment-1/approve", headers=analyst).status_code == 403
    )
    assert (
        api.post("/control-plane/agents/experiment-1/approve", headers=operator).status_code == 200
    )
    assert (
        api.post(
            "/control-plane/workers/claim", headers=analyst, json={"kinds": ["backtest"]}
        ).status_code
        == 403
    )
    claim = api.post(
        "/control-plane/workers/claim", headers=operator, json={"kinds": ["backtest"]}
    ).json()["job"]
    assert claim["id"] == "experiment-1"
    assert (
        api.post(
            "/control-plane/workers/experiment-1/finish",
            headers=operator,
            json={"claim_token": "forged", "result": {}},
        ).status_code
        == 422
    )
    assert (
        api.post(
            "/control-plane/workers/experiment-1/finish",
            headers=operator,
            json={"claim_token": claim["claim_token"], "result": {"periods": 2}},
        ).status_code
        == 200
    )
    assert (
        api.get("/control-plane/reports", headers=analyst).json()["jobs"][0]["status"]
        == "completed"
    )
    assert api.post("/control-plane/auth/logout", headers=operator).status_code == 200
    assert api.get("/control-plane/jobs", headers=operator).status_code == 401


def test_primary_token_rotation_preserves_mfa_identity_and_self_review_block(api, monkeypatch):
    old = {"Authorization": "Bearer test-operator-token"}
    seed = api.post("/control-plane/auth/enroll", headers=old).json()["secret"]
    counter = int(time.time() // 30)
    initial = api.post(
        "/control-plane/auth/login", headers=old, json={"code": totp(seed, counter)}
    ).json()["session_token"]
    header = {"Authorization": "Session " + initial}
    request = {
        "id": "rotation-test",
        "tool": "backtest",
        "payload": {"signals": [0, 1], "asset_returns": [0, 0.1]},
    }
    assert (
        api.post("/control-plane/agents/requests", headers=header, json=request).status_code == 200
    )
    import os

    tokens = json.loads(os.environ["OSIRIS_ADMIN_TOKENS"])
    tokens["operator"] = "rotated-operator-test-token"
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(tokens))
    assert api.get("/control-plane/jobs", headers=header).status_code == 401
    replacement = {"Authorization": "Bearer rotated-operator-test-token"}
    assert api.post("/control-plane/auth/enroll", headers=replacement).status_code == 422
    next_session = api.post(
        "/control-plane/auth/login", headers=replacement, json={"code": totp(seed, counter + 1)}
    ).json()["session_token"]
    denied = api.post(
        "/control-plane/agents/rotation-test/approve",
        headers={"Authorization": "Session " + next_session},
    )
    assert denied.status_code == 422
    assert "independent_approver_required" in denied.text


def _clocked_identity(tmp_path, now):
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    return db, identity


def _audit_entry(db):
    rows = db.list(IDENTITY_AUDIT)
    assert len(rows) == 1
    entry = rows[0]["value"]
    assert entry["schema"] == "osiris.identity_audit.v1"
    assert entry["action"] == "login"
    assert entry["decision"] == "deny"
    assert set(entry) == {
        "schema",
        "action",
        "decision",
        "actor",
        "requested_role",
        "granted_roles",
        "reason",
        "observed_at",
    }
    return entry


def test_role_catalog_is_least_privilege_and_matches_scopes():
    assert LEAST_PRIVILEGED_ROLE == "viewer"
    assert LEAST_PRIVILEGED_ROLE != "security_admin"
    assert set(SCOPES) == set(PERMISSIONS) == set(KNOWN_ROLES)
    assert SCOPES["viewer"] == {"read"}
    assert "security" not in SCOPES["viewer"]
    assert SCOPES["security_admin"] == {
        "read",
        "research-read",
        "research",
        "review",
        "operations",
        "security",
    }


def test_enrollment_rejects_unstructured_or_unknown_roles(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    with pytest.raises(ValueError, match="^invalid_role_grant$"):
        identity.enroll("alice", roles="security_admin")
    with pytest.raises(ValueError, match=f"^{UNKNOWN_ROLE}$"):
        identity.enroll("alice", roles=["analyst", "root"])
    with pytest.raises(ValueError, match="^role_grant_required$"):
        identity.enroll("alice", roles=[])
    assert db.get("mfa", "alice") is None
    assert db.get(ROLE_GRANTS, "alice") is None
    assert db.list("sessions") == []
    assert db.list(IDENTITY_AUDIT) == []


def test_enrollment_stores_only_explicit_unique_roles(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    identity.enroll("alice", roles=["operator", "analyst", "analyst"])
    assert db.get(ROLE_GRANTS, "alice")["value"]["roles"] == ["analyst", "operator"]


def test_omitted_enrollment_roles_grant_viewer_only(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("carol")
    assert db.get(ROLE_GRANTS, "carol")["value"]["roles"] == ["viewer"]
    with pytest.raises(ValueError, match=f"^{ROLE_NOT_GRANTED}$"):
        identity.login("carol", "security_admin", totp(secret, int(now[0] // 30)), "config")
    assert db.list("sessions") == []
    entry = _audit_entry(db)
    assert entry["reason"] == ROLE_NOT_GRANTED
    assert entry["requested_role"] == "security_admin"
    assert entry["granted_roles"] == ["viewer"]
    assert secret not in json.dumps(entry)
    now[0] += 30
    token = identity.login("carol", "viewer", totp(secret, int(now[0] // 30)), "config")
    session = identity.session(token, "config")
    assert session["role"] == "viewer"
    assert "scopes" not in session
    assert SCOPES[session["role"]] == {"read"}


def test_login_rejects_ungranted_security_admin_after_valid_totp(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("alice", roles=["analyst"])
    code = totp(secret, int(now[0] // 30))
    with pytest.raises(ValueError, match=f"^{ROLE_NOT_GRANTED}$"):
        identity.login("alice", "security_admin", code, "config")
    assert db.get("mfa", "alice")["value"]["confirmed"] is True
    assert db.list("sessions") == []
    entry = _audit_entry(db)
    assert entry["actor"] == "alice"
    assert entry["reason"] == ROLE_NOT_GRANTED
    assert entry["requested_role"] == "security_admin"
    assert entry["granted_roles"] == ["analyst"]
    assert entry["observed_at"] == now[0]
    assert secret not in json.dumps(entry)
    restarted = IdentityService(
        EncryptedSecrets(Database(db.path), b"a" * 32), clock=lambda: now[0]
    )
    assert restarted.db.list("sessions") == []
    now[0] += 30
    token = restarted.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config")
    session = restarted.session(token, "config")
    assert session["actor"] == "alice"
    assert session["role"] == "analyst"
    assert "scopes" not in session
    assert SCOPES[session["role"]] == {"read", "research-read", "research"}
    assert "security" not in SCOPES[session["role"]]
    assert "operations" not in SCOPES[session["role"]]
    assert "review" not in SCOPES[session["role"]]


@pytest.mark.parametrize("role", ["root", None, "", "Security_Admin", 7])
def test_login_rejects_unknown_role_after_valid_totp(tmp_path, role):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("alice", roles=["analyst"])
    with pytest.raises(ValueError, match=f"^{UNKNOWN_ROLE}$"):
        identity.login("alice", role, totp(secret, int(now[0] // 30)), "config")
    assert db.list("sessions") == []
    entry = _audit_entry(db)
    assert entry["reason"] == UNKNOWN_ROLE
    if isinstance(role, str) and 0 < len(role) <= 64:
        assert entry["requested_role"] == role
    else:
        assert entry["requested_role"] is None
    assert secret not in json.dumps(entry)


def test_login_rejects_missing_or_corrupt_role_grant(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("alice", roles=["analyst"])
    grant = db.get(ROLE_GRANTS, "alice")
    db.put(
        ROLE_GRANTS,
        "alice",
        {"roles": ["analyst", "root"]},
        expected_version=grant["version"],
    )
    with pytest.raises(ValueError, match=f"^{ROLE_GRANT_MISSING}$"):
        identity.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config")
    assert db.list("sessions") == []
    assert _audit_entry(db)["reason"] == ROLE_GRANT_MISSING
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM cp_documents WHERE collection=? AND id=?",
            (ROLE_GRANTS, "alice"),
        )
    now[0] += 30
    with pytest.raises(ValueError, match=f"^{ROLE_GRANT_MISSING}$"):
        identity.login("alice", "security_admin", totp(secret, int(now[0] // 30)), "config")
    assert db.list("sessions") == []
    assert len(db.list(IDENTITY_AUDIT)) == 2


def test_invalid_totp_is_not_audited_as_role_escalation(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    identity.enroll("alice", roles=["analyst"])
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.login("alice", "security_admin", "abcdef", "config")
    assert db.list("sessions") == []
    assert db.list(IDENTITY_AUDIT) == []
    assert db.get("mfa", "alice")["value"]["confirmed"] is False


def test_confirmed_actor_cannot_reenroll_a_higher_role(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("alice", roles=["analyst"])
    identity.login("alice", "analyst", totp(secret, int(now[0] // 30)), "config")
    with pytest.raises(ValueError, match="mfa_already_enrolled"):
        identity.enroll("alice", roles=["security_admin"])
    assert db.get(ROLE_GRANTS, "alice")["value"]["roles"] == ["analyst"]
    now[0] += 30
    with pytest.raises(ValueError, match=f"^{ROLE_NOT_GRANTED}$"):
        identity.login("alice", "security_admin", totp(secret, int(now[0] // 30)), "config")
    assert [item["value"]["role"] for item in db.list("sessions")] == ["analyst"]


def test_explicit_security_admin_grant_gets_only_that_role(tmp_path):
    now = [1_800_000_000.0]
    db, identity = _clocked_identity(tmp_path, now)
    secret = identity.enroll("ada", roles=["security_admin"])
    token = identity.login("ada", "security_admin", totp(secret, int(now[0] // 30)), "config")
    session = identity.session(token, "config")
    assert session["role"] == "security_admin"
    assert "scopes" not in session
    assert SCOPES[session["role"]] == {
        "read",
        "research-read",
        "research",
        "review",
        "operations",
        "security",
    }
    assert db.list(IDENTITY_AUDIT) == []
    now[0] += 30
    with pytest.raises(ValueError, match=f"^{ROLE_NOT_GRANTED}$"):
        identity.login("ada", "operator", totp(secret, int(now[0] // 30)), "config")
    assert [item["value"]["role"] for item in db.list("sessions")] == ["security_admin"]


def test_api_login_rejects_caller_chosen_security_admin(api, tmp_path):
    header = {"Authorization": "Bearer test-analyst-token"}
    enrollment = api.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    seed = enrollment.json()["secret"]
    counter = int(time.time() // 30)
    denied = api.post(
        "/control-plane/auth/login",
        headers=header,
        json={"code": totp(seed, counter), "role": "security_admin"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"] == ROLE_NOT_GRANTED
    assert "session_token" not in denied.text
    db = Database(str(tmp_path / "control.db"))
    assert db.list("sessions") == []
    entry = _audit_entry(db)
    assert entry["requested_role"] == "security_admin"
    assert entry["granted_roles"] == ["analyst"]
    assert seed not in json.dumps(entry)
    allowed = api.post(
        "/control-plane/auth/login",
        headers=header,
        json={"code": totp(seed, counter + 1)},
    )
    assert allowed.status_code == 200, allowed.text
    sessions = db.list("sessions")
    assert len(sessions) == 1
    assert sessions[0]["value"]["role"] == "analyst"
    blocked = api.post(
        "/control-plane/models/promote",
        headers={"Authorization": "Session " + allowed.json()["session_token"]},
        json={},
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"] == "permission_denied"


def test_api_login_rejects_unknown_role(api, tmp_path):
    header = {"Authorization": "Bearer test-operator-token"}
    enrollment = api.post("/control-plane/auth/enroll", headers=header)
    assert enrollment.status_code == 200, enrollment.text
    seed = enrollment.json()["secret"]
    denied = api.post(
        "/control-plane/auth/login",
        headers=header,
        json={"code": totp(seed, int(time.time() // 30)), "role": "root"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"] == UNKNOWN_ROLE
    assert "session_token" not in denied.text
    db = Database(str(tmp_path / "control.db"))
    assert db.list("sessions") == []
    assert _audit_entry(db)["requested_role"] == "root"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("actor", None),
        ("role", ["analyst"]),
        ("role", "root"),
        ("expires", "never"),
        ("config_digest", []),
        ("revoked", "false"),
    ],
)
def test_corrupt_persisted_session_records_fail_closed(tmp_path, field, value):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    key = hashlib.sha256(token.encode()).hexdigest()
    stored = db.get("sessions", key)
    record = dict(stored["value"])
    record[field] = value
    db.put("sessions", key, record, expected_version=stored["version"])

    with pytest.raises(ValueError, match="^invalid_session$"):
        identity.session(token, "config")


def test_persisted_session_requires_exact_record_shape(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32), clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    token = identity.login("alice", "analyst", totp(seed, int(now[0] // 30)), "config")
    key = hashlib.sha256(token.encode()).hexdigest()
    stored = db.get("sessions", key)
    record = dict(stored["value"])
    del record["actor"]
    db.put("sessions", key, record, expected_version=stored["version"])

    with pytest.raises(ValueError, match="^invalid_session$"):
        identity.session(token, "config")
