"""Team2 security slice: #373 RBAC/MFA, #374 secrets, #380 verification.

Audit of main (e563a52) found the core controls already present (exact-match
role grants, TOTP replay rejection, versioned key ring, fuzz harnesses).
This file pins the gaps that remained:

* #374 redaction missed ``master_key=``/``otp=``/``totp_seed=``-shaped
  inline secrets, hyphenated secret keys in ``redact_obj``, truncated PEM
  bodies, several known token prefixes, and encoded (URL/base64/hex/JSON)
  renderings of a configured secret.
* #373 MFA lockout was a flat 5-tries-per-300s forever; the websocket
  handshake accepted 16+-char placeholder tokens the HTTP middleware
  refuses; RBAC and session checks were separate helpers a caller could
  wire half of.
* #380 deterministic property/mutation regressions for the security
  parsers plus a route-level RBAC drift guard, so a new route cannot ship
  without a scope check unnoticed.

Paper-only: nothing here enables live trading, and none of it is an
independent audit, penetration test, or close-ready evidence for
#373/#374/#380 (production deployment, operator rotation evidence, and an
independent reviewer remain external).
"""
from __future__ import annotations

import base64
import json
import random
import re
import string
from itertools import pairwise
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import IdentityService, totp
from osiris_api.control_plane.secrets import EncryptedSecrets
from osiris_api.research_lab import iam
from osiris_api.secret_redaction import (
    contains_secret,
    env_secret_values,
    redact_obj,
    redact_text,
)

ROOT = Path(__file__).resolve().parents[3]
SECRET = "p@ss w0rd/with+special=chars123"


# --- #374 inline secret shapes ----------------------------------------------

@pytest.mark.parametrize("line,leaked", [
    ("master_key=abcdef123456789", "abcdef123456789"),
    ("signing_key: abcdef123456789", "abcdef123456789"),
    ("encryption_key=abcdef123456789", "abcdef123456789"),
    ("decryption-key=abcdef123456789", "abcdef123456789"),
    ("access_key=abcdef123456789", "abcdef123456789"),
    ("hmac_key=abcdef123456789", "abcdef123456789"),
    ("otp=123456", "123456"),
    ("totp=123456", "123456"),
    ("totp_seed=JBSWY3DPEHPK3PXP", "JBSWY3DPEHPK3PXP"),
    ("mfa_code=123456", "123456"),
    ("auth=abcdef123456789", "abcdef123456789"),
    ("bearer=abcdef123456789", "abcdef123456789"),
    ("gho_abcdefgh12345678", "abcdefgh12345678"),
    # Built dynamically: the literal shape is exactly what
    # scripts/scan_committed_secrets.py rejects in tracked files.
    ("xapp-" + "abcdefgh1234", "abcdefgh1234"),
    ("glpat-abcdefgh12345678", "abcdefgh12345678"),
    ("sk-ant-abcdefgh12345678", "abcdefgh12345678"),
    ("SG.abcdefgh1234.abcdefgh12345678", "abcdefgh12345678"),
    ("AGE-SECRET-KEY-ABCDEFGH12345678", "ABCDEFGH12345678"),
    ("-----BEGIN PRIVATE KEY----- abcdef123456789 truncated",
     "abcdef123456789"),
])
def test_redact_inline_and_known_shapes(line, leaked):
    assert leaked not in redact_text(line, environ={})


@pytest.mark.parametrize("line", [
    "key_id=public-id-123",
    "master_key_id=identity-master-1",
    "access_key_id=AKIDEXAMPLE",
    "public_key=abcdef123456",
    "author: alice",
    '{"token":null,"session":false}',
    "-----BEGIN PRIVATE KEY-----",
])
def test_redact_leaves_public_identifiers_and_mentions(line):
    # Over-redaction breaks artifact gates and audit readability; public
    # identifiers and bare header mentions are not secret material.
    assert redact_text(line, environ={}) == line
    assert contains_secret(line, environ={}) is False


def test_redact_obj_hyphenated_and_segment_keys():
    out = redact_obj({
        "x-api-key": "plainvalue123", "private-key": "plainvalue123",
        "master-key": "plainvalue123", "cookie": "plainvalue123",
        "otp": "123456", "totp_seed": "JBSWY3DPEHPK3PXP",
        "auth": "plainvalue123", "bearer": "plainvalue123",
        "seed": "JBSWY3DPEHPK3PXP",
        "nested": {"api-key": "plainvalue123"},
        "author": "alice", "authenticated": True, "key_id": "k-1",
    }, environ={})
    dumped = json.dumps(out)
    assert "plainvalue123" not in dumped
    assert "JBSWY3DPEHPK3PXP" not in dumped
    assert out["author"] == "alice"
    assert out["authenticated"] is True
    assert out["key_id"] == "k-1"


def test_redact_encoded_renderings_of_known_secret():
    renderings = [
        SECRET,
        quote(SECRET, safe=""),
        quote_plus(SECRET, safe=""),
        base64.b64encode(SECRET.encode()).decode(),
        base64.urlsafe_b64encode(SECRET.encode()).decode(),
        base64.b64encode(SECRET.encode()).decode().rstrip("="),
        SECRET.encode().hex(),
        SECRET.encode().hex().upper(),
        json.dumps(SECRET)[1:-1],
    ]
    for rendering in renderings:
        line = f"callback failed value={rendering} retry=1"
        assert rendering not in redact_text(line, [SECRET], environ={}), rendering
        # Same via environment discovery, no explicit list.
        assert rendering not in redact_text(
            line, environ={"OSIRIS_API_TOKEN": SECRET}), rendering


def test_env_discovery_covers_encryption_and_totp_names():
    values = env_secret_values({
        "OSIRIS_ENCRYPTION_KEY": "encryption-material-123",
        "OSIRIS_TOTP_SEED": "totp-seed-material-123",
        "OSIRIS_ENCRYPTION_KEY_ID": "public-id-123",
        "OSIRIS_TOTP_SEED_FILE": "/run/secrets/totp",
    })
    assert "encryption-material-123" in values
    assert "totp-seed-material-123" in values
    assert "public-id-123" not in values
    assert "/run/secrets/totp" not in values


# --- #373 combined RBAC + session gate ---------------------------------------

def test_authorize_session_requires_rbac_and_mfa_and_freshness():
    now = 1_800_000_000.0
    ok = iam.authorize_session("trader", "submit_paper_order",
                               issued_at=now - 60, now=now, mfa_verified=True)
    assert ok["allowed"] is True and ok["live_trading_authorized"] is False
    # Role alone is not enough: trader/admin need MFA.
    no_mfa = iam.authorize_session("trader", "submit_paper_order",
                                   issued_at=now - 60, now=now)
    assert no_mfa["allowed"] is False and no_mfa["reason"] == "mfa_required"
    # Fresh MFA is not enough: analyst may never submit, even paper.
    analyst = iam.authorize_session("analyst", "submit_paper_order",
                                    issued_at=now - 60, now=now,
                                    mfa_verified=True)
    assert analyst["allowed"] is False
    assert analyst["reason"] == "action_not_permitted"
    # Expired session denies even a permitted role/action.
    expired = iam.authorize_session("admin", "manage_users",
                                    issued_at=now - 7200, now=now,
                                    mfa_verified=True)
    assert expired["allowed"] is False and expired["reason"] == "session_expired"
    # Nobody may trade live, whatever the session.
    for role in iam.ROLE_ACTIONS:
        live = iam.authorize_session(role, "submit_live_order",
                                     issued_at=now, now=now, mfa_verified=True)
        assert live["allowed"] is False
        assert live["live_trading_authorized"] is False
    # Auditor is read-only and needs no MFA for audit reads.
    audit = iam.authorize_session("auditor", "view_audit",
                                  issued_at=now - 60, now=now)
    assert audit["allowed"] is True


def test_mfa_lockout_escalates_without_intervening_success(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["analyst"])
    identity.verify("alice", totp(seed, int(now[0] // 30)))  # confirm
    for _ in range(5):
        with pytest.raises(ValueError):
            identity.verify("alice", "bad")
    now[0] += 301  # first lockout (300s) expired
    for _ in range(5):
        with pytest.raises(ValueError):
            identity.verify("alice", "bad")
    # Second lockout is 600s: still locked after another 301s.
    now[0] += 301
    with pytest.raises(ValueError, match="unavailable"):
        identity.verify("alice", totp(seed, int(now[0] // 30)))
    now[0] += 300  # 601s after the second lockout began
    identity.verify("alice", totp(seed, int(now[0] // 30)))
    # Success resets the escalation ladder.
    assert db.get("mfa", "alice")["value"]["lockouts"] == 0


def test_websocket_refuses_placeholder_token_like_http(monkeypatch):
    from osiris_api.ultra_fast_routes import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)
    # 16+ chars, so the old length-only check accepted it as configured.
    monkeypatch.setenv("OSIRIS_API_TOKEN", "changemechangeme")
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(
            "/ws/market-data/ticks/BTC",
            headers={"authorization": "Bearer changemechangeme"}):
        pass
    assert exc.value.code == 1008
    # A strong token passes auth and then fails only on the missing feed.
    strong = "kX9$mQ2!vR7#zL4&wP8"
    monkeypatch.setenv("OSIRIS_API_TOKEN", strong)
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(
            "/ws/market-data/ticks/BTC",
            headers={"authorization": f"Bearer {strong}"}):
        pass
    assert exc.value.code == 1013


# --- #380 property / mutation regressions (deterministic) --------------------

def test_property_redaction_never_leaks_or_raises_on_mutations():
    rng = random.Random(373374380)
    alphabet = string.printable
    for _ in range(300):
        junk = "".join(rng.choice(alphabet) for _ in range(rng.randrange(80)))
        for line in (junk, f"{junk} {SECRET} {junk}",
                     f"token={junk}", f"master_key={junk}"):
            out = redact_text(line, [SECRET], environ={})
            assert SECRET not in out
            assert quote(SECRET, safe="") not in out
            # Idempotent: redacting a redacted line changes nothing, so
            # contains_secret gates agree with the log filter.
            assert redact_text(out, [SECRET], environ={}) == out


def test_property_unknown_roles_and_actions_never_authorized():
    rng = random.Random(380)
    alphabet = string.ascii_lowercase + "_- "
    for _ in range(300):
        role = "".join(rng.choice(alphabet) for _ in range(rng.randrange(16)))
        action = "".join(rng.choice(alphabet) for _ in range(rng.randrange(20)))
        result = iam.authorize(role, action)
        if role not in iam.ROLE_ACTIONS or action not in iam.ROLE_ACTIONS.get(role, ()):
            assert result["allowed"] is False
            assert result["live_trading_authorized"] is False
        # A bare string is never a grant collection.
        assert iam.can(role, role)["granted"] is False
        session = iam.session_valid(role, issued_at=0.0, now=10**9,
                                    mfa_verified=True)
        assert session["valid"] is False  # expired or unknown, never valid


def test_route_rbac_drift_guard():
    """Every control-plane/admin route carries its scope check (#373/#380).

    Static guard: a new route added without ``principal(...)`` (or the
    ``dashboard_bars`` helper that calls it) / ``_authorize(...)`` fails
    here instead of shipping as viewer-accessible by default.
    """
    def chunks(path):
        src = (ROOT / path).read_text(encoding="utf-8")
        starts = [m.start() for m in re.finditer(r"@router\.", src)]
        starts.append(len(src))
        return [src[a:b] for a, b in pairwise(starts)]

    control = chunks("services/quant-api/src/osiris_api/control_plane/api.py")
    assert len(control) >= 60
    for chunk in control:
        assert "principal(" in chunk or "dashboard_bars(" in chunk, \
            chunk.splitlines()[0]
    admin = chunks("services/quant-api/src/osiris_api/admin_routes.py")
    assert admin
    for chunk in admin:
        assert "_authorize(" in chunk, chunk.splitlines()[0]

    from osiris_api.control_plane.api import SCOPES

    assert SCOPES["viewer"] == {"read"}
    assert {role for role, scopes in SCOPES.items()
            if "security" in scopes} == {"security_admin"}
    assert {role for role, scopes in SCOPES.items()
            if "operations" in scopes} == {"operator", "security_admin"}
