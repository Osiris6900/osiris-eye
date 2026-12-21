"""Round-2 bug hunt: sessions must honour current role grants.

A session kept its login-time role for its full 15 minutes even after the
actor's stored grant was downgraded/revoked, and a malformed session record
(string expiry, non-bool revoked, unknown role) raised TypeError/KeyError
(500) or was trusted instead of a clean invalid_session denial.
"""
import hashlib

import pytest

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import ROLE_GRANTS, IdentityService, totp
from osiris_api.control_plane.secrets import EncryptedSecrets

NOW = 1_800_000_000.0


def _login(tmp_path):
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: NOW)
    seed = identity.enroll("alice", roles=["operator"])
    token = identity.login("alice", "operator",
                           totp(seed, int(NOW // 30)), "config")
    return db, identity, token


def test_session_dies_when_grant_downgraded(tmp_path):
    db, identity, token = _login(tmp_path)
    assert identity.session(token, "config")["role"] == "operator"
    grant = db.get(ROLE_GRANTS, "alice")
    db.put(ROLE_GRANTS, "alice", {"roles": ["viewer"]},
           expected_version=grant["version"])
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "config")


def test_malformed_session_record_is_invalid_not_crash(tmp_path):
    db, identity, token = _login(tmp_path)
    key = hashlib.sha256(token.encode()).hexdigest()
    row = db.get("sessions", key)
    for mutated in (
        {**row["value"], "expires": "soon"},
        {**row["value"], "revoked": "false"},
        {**row["value"], "role": "superuser"},
        {**row["value"], "config_digest": 123},
        {"actor": "alice"},
    ):
        current = db.get("sessions", key)
        db.put("sessions", key, mutated, expected_version=current["version"])
        with pytest.raises(ValueError, match="invalid_session"):
            identity.session(token, "config")
