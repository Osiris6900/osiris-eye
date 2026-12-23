"""P1 slice: auth floor + Rust feed admission. Paper-only throughout."""
import hashlib
import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from osiris_api.auth_floor import (
    configured_token_acceptable,
    shared_token_misconfiguration,
    tokenless_allowed,
    verify_session_record,
)
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import IdentityService, totp
from osiris_api.control_plane.secrets import EncryptedSecrets
from osiris_api.env_policy import is_development_env, is_weak_token
from osiris_api.feed_admission import (
    FeedAdmissionRejection,
    admit_untrusted_feed_print,
)
from osiris_api.main import app

NOW_US = 1_800_000_000_000_000
client = TestClient(app, raise_server_exceptions=False)


# --- Auth floor: explicit dev env, token strength, sharing ---------------

def test_tokenless_only_in_explicit_development_env():
    assert tokenless_allowed({"OSIRIS_ENV": "development"})
    assert tokenless_allowed({"OSIRIS_ENV": "test"})
    # Unset/empty/unknown is production-like, never an implicit default.
    assert not tokenless_allowed({})
    assert not tokenless_allowed({"OSIRIS_ENV": ""})
    assert not tokenless_allowed({"OSIRIS_ENV": "staging"})
    assert not is_development_env({})


def test_unset_env_without_token_fails_closed(monkeypatch):
    monkeypatch.delenv("OSIRIS_ENV", raising=False)
    monkeypatch.delenv("OSIRIS_API_TOKEN", raising=False)
    # Shared-token probe on a shared-contract POST (/platform/modules
    # is role-RBAC now and exempt from this middleware).
    assert client.post("/research/portfolio/weights",
                       json={"volatilities": [0.1, 0.2]}).status_code == 503
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("weak", [
    "short", "fifteenchars123", "changemechangeme", "abcdabcdabcdabcd",
    "aaaaaaaaaaaaaaaa", "placeholder-token-x", "your-token-here-1234",
    "has space in token value", "1234567890123456",
])
def test_weak_or_short_tokens_rejected(weak):
    assert is_weak_token(weak)
    assert not configured_token_acceptable(weak)


def test_strong_token_accepted():
    assert configured_token_acceptable("fixture-api-token-9f27c1")
    assert not is_weak_token("fixture-api-token-9f27c1")


def test_shared_api_admin_token_is_misconfiguration(monkeypatch):
    shared = "shared-fixture-token-123"
    env = {"OSIRIS_API_TOKEN": shared,
           "OSIRIS_ADMIN_TOKENS": json.dumps({"viewer": shared})}
    assert shared_token_misconfiguration(env)
    env["OSIRIS_ADMIN_TOKENS"] = json.dumps({"viewer": "other-fixture-token-456"})
    assert not shared_token_misconfiguration(env)
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN", shared)
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({"viewer": shared}))
    response = client.post("/research/portfolio/weights",
                           json={"volatilities": [0.1, 0.2]},
                           headers={"Authorization": f"Bearer {shared}"})
    assert response.status_code == 503


# --- Auth floor: session expiry / revocation ------------------------------

def _session(**overrides):
    record = {
        "session_id": "session-fixture-0001",
        "actor": "alice",
        "role": "operator",
        "issued_at": 1_000.0,
        "expires_at": 1_900.0,
        "revoked": False,
    }
    record.update(overrides)
    return record


def test_session_record_valid_within_window():
    out = verify_session_record(_session(), now=1_500.0)
    assert out["valid"] and out["role"] == "operator"
    assert out["live_trading_authorized"] is False


@pytest.mark.parametrize("record,now,reason", [
    (_session(), 1_900.0, "session_expired"),
    (_session(revoked=True), 1_500.0, "session_revoked"),
    (_session(role="superuser"), 1_500.0, "session_role_unknown"),
    (_session(issued_at=2_000.0, expires_at=2_900.0), 1_500.0,
     "session_issued_in_future"),
    (_session(expires_at=1_000.0), 1_500.0, "session_expiry_not_after_issue"),
    (_session(expires_at=1_000.0 + 9 * 3600), 1_500.0,
     "session_lifetime_exceeds_cap"),
    (None, 1_500.0, "session_record_invalid"),
    (_session(), float("nan"), "session_clock_invalid"),
])
def test_session_record_fails_closed(record, now, reason):
    out = verify_session_record(record, now=now)
    assert not out["valid"] and out["reason"] == reason


def test_session_revocation_lists_and_actor_epoch():
    out = verify_session_record(
        _session(), now=1_500.0,
        revoked_session_ids={"session-fixture-0001"})
    assert not out["valid"] and out["reason"] == "session_revoked"
    out = verify_session_record(_session(), now=1_500.0,
                                actor_revoked_before=1_200.0)
    assert not out["valid"] and out["reason"] == "session_revoked"
    out = verify_session_record(_session(), now=1_500.0,
                                actor_revoked_before=900.0)
    assert out["valid"]


# --- Auth floor: MFA (control-plane IdentityService) ----------------------

def test_mfa_replay_and_session_expiry_revocation(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: now[0])
    seed = identity.enroll("alice", roles=["operator"])
    code = totp(seed, int(now[0] // 30))
    token = identity.login("alice", "operator", code, "config-digest")
    assert identity.session(token, "config-digest")["actor"] == "alice"
    # Same TOTP code cannot be replayed for a second login.
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.login("alice", "operator", code, "config-digest")
    # Session expires (900s) and stays dead.
    now[0] += 901
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "config-digest")


def test_mfa_wrong_code_and_logout_revocation(tmp_path):
    now = [1_800_000_000.0]
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"b" * 32),
                               clock=lambda: now[0])
    seed = identity.enroll("bob", roles=["viewer"])
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.login("bob", "viewer", "000000", "config-digest")
    token = identity.login(
        "bob", "viewer", totp(seed, int(now[0] // 30)), "config-digest")
    identity.logout(token, "config-digest")
    with pytest.raises(ValueError, match="invalid_session"):
        identity.session(token, "config-digest")


# --- Feed admission: Python rules ------------------------------------------

def _print(**overrides):
    payload = dict(
        provider="coinbase-public", instrument="crypto:PAPER:BTC-USD",
        price=100.0, size=1.5, event_us=NOW_US - 1_000_000,
        available_us=NOW_US - 500_000, sequence=7, now_us=NOW_US,
        max_age_us=10_000_000, provenance="keyless",
    )
    payload.update(overrides)
    return payload


def test_keyless_print_admitted_licensed_false(monkeypatch):
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_REQUIRED", raising=False)
    report = admit_untrusted_feed_print(**_print())
    assert report["status"] == "admitted"
    assert report["licensed"] is False
    assert report["license_verified"] is False
    assert report["redistribution_authorized"] is False
    assert report["relay_to_peers_authorized"] is False
    assert report["live_trading_authorized"] is False
    assert report["rust_mode"] == "python_only"


@pytest.mark.parametrize("overrides,reason", [
    ({"licensed_claim": True}, "keyless_licensed_claim_rejected"),
    ({"redistribution_claim": True}, "keyless_redistribution_claim_rejected"),
    ({"entitlement_ref": "vendor-1"}, "keyless_entitlement_claim_rejected"),
    ({"price": 0.0}, "feed_price_invalid"),
    ({"price": float("inf")}, "feed_price_invalid"),
    ({"size": -1.0}, "feed_size_invalid"),
    ({"provider": "bad provider"}, "feed_provider_invalid"),
    ({"sequence": 0}, "feed_sequence_invalid"),
    ({"available_us": NOW_US - 20_000_000, "event_us": NOW_US - 20_000_000},
     "feed_print_stale"),
    ({"available_us": NOW_US - 2_000_000}, "feed_available_before_event"),
    ({"event_us": NOW_US + 120_000_000, "available_us": NOW_US + 120_000_000},
     "feed_event_future_dated"),
    ({"provenance": "licensed"}, "feed_licensed_claim_missing"),
    ({"provenance": "licensed", "licensed_claim": True},
     "feed_entitlement_ref_invalid"),
])
def test_feed_print_rejections(overrides, reason):
    with pytest.raises(FeedAdmissionRejection, match=reason):
        admit_untrusted_feed_print(**_print(**overrides))


def test_licensed_claim_admitted_as_unverified_operator_claim(monkeypatch):
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_REQUIRED", raising=False)
    report = admit_untrusted_feed_print(**_print(
        provenance="licensed", licensed_claim=True,
        entitlement_ref="entitlement:vendor-2026"))
    assert report["licensed"] is True
    assert report["license_verified"] is False
    assert report["redistribution_authorized"] is False


# --- Feed admission: Rust bridge -------------------------------------------

def _fake_verifier(tmp_path, body):
    binary = tmp_path / "feed-admission-verify"
    binary.write_text("#!/bin/sh\ncat >/dev/null\n" + body)
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return binary


def _configure(monkeypatch, binary):
    monkeypatch.setenv("OSIRIS_RUST_FEED_ADMISSION_BIN", str(binary))
    monkeypatch.setenv(
        "OSIRIS_RUST_FEED_ADMISSION_SHA256",
        hashlib.sha256(binary.read_bytes()).hexdigest())
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_REQUIRED", raising=False)


def test_rust_feed_admission_agreement(tmp_path, monkeypatch):
    binary = _fake_verifier(tmp_path, (
        "printf '%s' '{\"schema\":\"osiris.feed-admission.v1\","
        "\"admitted\":true,\"reasons\":[],\"licensed\":false,"
        "\"license_verified\":false,\"redistribution_authorized\":false,"
        "\"relay_to_peers_authorized\":false,"
        "\"live_trading_authorized\":false}'\n"))
    _configure(monkeypatch, binary)
    report = admit_untrusted_feed_print(**_print())
    assert report["rust_verification"] == "rust_feed_admission_verified"
    assert report["rust_mode"] == "rust_and_python"


def test_rust_feed_admission_disagreement_rejects(tmp_path, monkeypatch):
    binary = _fake_verifier(tmp_path, (
        "printf '%s' '{\"schema\":\"osiris.feed-admission.v1\","
        "\"admitted\":false,\"reasons\":[\"feed_print_stale\"],"
        "\"licensed\":false,\"license_verified\":false,"
        "\"redistribution_authorized\":false,"
        "\"relay_to_peers_authorized\":false,"
        "\"live_trading_authorized\":false}'\nexit 2\n"))
    _configure(monkeypatch, binary)
    with pytest.raises(FeedAdmissionRejection,
                       match="rust_feed_admission_disagreement"):
        admit_untrusted_feed_print(**_print())


def test_rust_keyless_licensed_verdict_is_disagreement(tmp_path, monkeypatch):
    binary = _fake_verifier(tmp_path, (
        "printf '%s' '{\"schema\":\"osiris.feed-admission.v1\","
        "\"admitted\":true,\"reasons\":[],\"licensed\":true,"
        "\"license_verified\":false,\"redistribution_authorized\":false,"
        "\"relay_to_peers_authorized\":false,"
        "\"live_trading_authorized\":false}'\n"))
    _configure(monkeypatch, binary)
    with pytest.raises(FeedAdmissionRejection,
                       match="rust_feed_admission_disagreement"):
        admit_untrusted_feed_print(**_print())


def test_rust_feed_admission_required_but_unconfigured_rejects(monkeypatch):
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_BIN", raising=False)
    monkeypatch.delenv("OSIRIS_RUST_FEED_ADMISSION_SHA256", raising=False)
    monkeypatch.setenv("OSIRIS_RUST_FEED_ADMISSION_REQUIRED", "1")
    with pytest.raises(FeedAdmissionRejection,
                       match="rust_feed_admission_verifier_unavailable"):
        admit_untrusted_feed_print(**_print())


def test_rust_feed_admission_digest_mismatch_rejects(tmp_path, monkeypatch):
    binary = _fake_verifier(tmp_path, "exit 0\n")
    monkeypatch.setenv("OSIRIS_RUST_FEED_ADMISSION_BIN", str(binary))
    monkeypatch.setenv("OSIRIS_RUST_FEED_ADMISSION_SHA256", "0" * 64)
    with pytest.raises(FeedAdmissionRejection,
                       match="rust_feed_admission_verifier_unavailable"):
        admit_untrusted_feed_print(**_print())
    assert os.path.exists(binary)
