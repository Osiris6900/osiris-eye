"""P0 Rust key-custody bridge: digest pinning, fail-closed verdicts,
no Python secret reads on wired paths. Paper-only; independent
crypto review (T06) still pending and not claimed here."""
import hashlib
import json
import os
import stat

import pytest

from osiris_api import key_custody_rust_bridge as bridge
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.identity import IdentityService
from osiris_api.control_plane.secrets import EncryptedSecrets

NOW = 1_800_000_000.0


def _fake_binary(tmp_path, monkeypatch, verdict, returncode=0):
    capture = tmp_path / "capture.json"
    script = tmp_path / "key-custody-fake"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "data = sys.stdin.read()\n"
        f"open({str(capture)!r}, 'w').write(json.dumps("
        "{'argv': sys.argv, 'env': dict(os.environ), 'stdin': data}))\n"
        f"print({json.dumps(verdict)!r})\n"
        f"sys.exit({returncode})\n")
    script.chmod(0o755)
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    monkeypatch.setenv(bridge.BIN_ENV, str(script))
    monkeypatch.setenv(bridge.SHA_ENV, digest)
    return script, capture


def _totp_env(tmp_path, monkeypatch):
    secret_dir = tmp_path / "totp-secrets"
    secret_dir.mkdir()
    seed_file = secret_dir / "alice.totp"
    seed_file.write_text("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ\n")
    seed_file.chmod(0o600)
    monkeypatch.setenv(bridge.TOTP_DIR_ENV, str(secret_dir))
    return seed_file


def test_status_honest_when_unconfigured(monkeypatch):
    for env in (bridge.BIN_ENV, bridge.SHA_ENV, bridge.REQUIRED_ENV,
                bridge.TOTP_DIR_ENV):
        monkeypatch.delenv(env, raising=False)
    status = bridge.rust_key_custody_status()
    assert status["mode"] == "python_only"
    assert status["independent_crypto_review"] == "pending_t06"
    assert status["live_trading_authorized"] is False
    assert bridge.rust_totp_verify("alice", "287082", 59, 0) == (
        False, "rust_key_custody_not_configured", None)
    monkeypatch.setenv(bridge.REQUIRED_ENV, "1")
    assert bridge.rust_totp_verify("alice", "287082", 59, 0) == (
        False, "rust_key_custody_unavailable", None)


def test_totp_verify_passes_path_never_secret(tmp_path, monkeypatch):
    seed_file = _totp_env(tmp_path, monkeypatch)
    _script, capture = _fake_binary(tmp_path, monkeypatch, {
        "schema": "osiris.key-custody.v1", "verified": True,
        "reasons": [], "matched_counter": 1,
        "live_trading_authorized": False})
    ok, reason, matched = bridge.rust_totp_verify("alice", "287082", 59, 0)
    assert (ok, reason, matched) == (True, "rust_totp_verified", 1)
    seen = json.loads(capture.read_text())
    assert seen["env"]["OSIRIS_TOTP_SECRET_FILE"] == str(seed_file)
    assert "GEZDGNBV" not in json.dumps(seen)  # seed never leaves Rust
    assert seen["argv"][1:] == []
    assert stat.S_IMODE(seed_file.stat().st_mode) == 0o600


def test_totp_replay_disagreement_and_digest_mismatch(tmp_path, monkeypatch):
    _totp_env(tmp_path, monkeypatch)
    # Rust claims verified but counter does not advance past replay
    # state: disagreement must reject, never accept.
    _fake_binary(tmp_path, monkeypatch, {
        "schema": "osiris.key-custody.v1", "verified": True,
        "reasons": [], "matched_counter": 5,
        "live_trading_authorized": False})
    assert bridge.rust_totp_verify("alice", "287082", 59, 5) == (
        False, "rust_key_custody_disagreement", None)
    # Digest mismatch: binary is never invoked.
    monkeypatch.setenv(bridge.SHA_ENV, "0" * 64)
    assert bridge.rust_totp_verify("alice", "287082", 59, 0) == (
        False, "rust_key_custody_unavailable", None)
    # Path traversal actor is refused before spawning.
    assert bridge.rust_totp_verify("../alice", "287082", 59, 0)[0] is False


def test_ed25519_verify_and_sign_shapes(tmp_path, monkeypatch):
    attestation = {
        "role": "risk_approval", "actor": "risk-actor-1",
        "subject": "paper-intent-42", "artifact_sha256": "a" * 64,
        "issued_us": 1_000_000_000, "expires_us": 4_600_000_000,
        "nonce": "nonce-0001", "signature_hex": "b" * 128}
    registry = [{"actor": "risk-actor-1", "public_key_hex": "c" * 64,
                 "roles": ["risk_approval"], "revoked": True}]
    _script, capture = _fake_binary(tmp_path, monkeypatch, {
        "schema": "osiris.key-custody.v1", "verified": False,
        "reasons": ["risk_approval_actor_revoked"],
        "live_trading_authorized": False}, returncode=2)
    ok, reason, reasons = bridge.rust_ed25519_verify(
        registry=registry, verifier_actor="gate-verifier",
        expected_role="risk_approval", expected_subject="paper-intent-42",
        attestation=attestation, now_us=1_000_100_000)
    assert (ok, reason) == (False, "rust_ed25519_rejected")
    assert reasons == ["risk_approval_actor_revoked"]
    seen = json.loads(capture.read_text())
    assert "\t1\trisk_approval" in seen["stdin"]  # revocation forwarded

    _fake_binary(tmp_path, monkeypatch, {
        "schema": "osiris.key-custody.v1", "verified": True, "reasons": [],
        "public_key_hex": "c" * 64, "signature_hex": "d" * 128,
        "live_trading_authorized": False})
    ok, reason, signed = bridge.rust_ed25519_sign(
        "/custody/risk-actor-1.key", role="risk_approval",
        actor="risk-actor-1", subject="paper-intent-42",
        artifact_sha256="a" * 64, issued_us=1_000_000_000,
        expires_us=4_600_000_000, nonce="nonce-0001")
    assert ok and signed["signature_hex"] == "d" * 128
    # Separator-bearing fields never reach the binary.
    ok, _reason, _signed = bridge.rust_ed25519_sign(
        "/custody/k", role="risk_approval", actor="a|b",
        subject="s", artifact_sha256="a" * 64, issued_us=1,
        expires_us=2, nonce="n")
    assert not ok


def test_identity_verify_delegates_to_rust_without_opening_seed(
        tmp_path, monkeypatch):
    _totp_env(tmp_path, monkeypatch)
    counter = int(NOW // 30)
    _fake_binary(tmp_path, monkeypatch, {
        "schema": "osiris.key-custody.v1", "verified": True,
        "reasons": [], "matched_counter": counter,
        "live_trading_authorized": False})
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: NOW)
    identity.enroll("alice", roles=["operator"])

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("Python must not open the TOTP seed")

    monkeypatch.setattr(identity.secrets, "open", _forbidden)
    assert identity.verify("alice", "287082") == NOW
    # Replay: same counter no longer advances -> rejected.
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.verify("alice", "287082")


def test_identity_required_but_unavailable_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv(bridge.BIN_ENV, raising=False)
    monkeypatch.delenv(bridge.SHA_ENV, raising=False)
    monkeypatch.setenv(bridge.REQUIRED_ENV, "1")
    db = Database(str(tmp_path / "identity.db"))
    identity = IdentityService(EncryptedSecrets(db, b"a" * 32),
                               clock=lambda: NOW)
    # Enroll before required-mode verification; enroll itself does not
    # verify a code.
    identity.enroll("alice", roles=["operator"])
    with pytest.raises(ValueError, match="invalid_or_replayed_totp"):
        identity.verify("alice", "287082")
    assert os.getenv(bridge.REQUIRED_ENV) == "1"
