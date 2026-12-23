"""Ed25519 (v2) audit checkpoints: Rust-custody signing, Rust-only
verification, fail-closed everywhere. Paper-only; synthetic fixtures.

The golden signature was computed independently with the RFC 8032
reference implementation (seed = RFC 8032 TEST 1) and is pinned in
the Rust suite too (crates/risk-kernel/src/audit_checkpoint.rs), so
Python and Rust canonical encodings cannot drift apart silently.
"""
import hashlib
import json

import pytest

from osiris_api import audit_checkpoint_signing as acs
from osiris_api import key_custody_rust_bridge as custody
from osiris_api import p1_rust_bridge as p1

NOW_US = 1_800_000_100_000_000
SIGNER = "audit-signer-1"
PUBLIC_KEY = ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a"
              "68f707511a")
GOLDEN_SIGNATURE = (
    "c0ccd342ff5a517db0330f6fb977adc928413d2e89e6e9ea8fa4120c6679f06"
    "8173f5b489856609b4d3b1c8ea1bd4a42e976b543a58f6ff8a6cd98cb3b14ce0b")
GOLDEN_HASH = ("918089c0ee7c12686a94845058522f1050f23f98c04361e720efe0"
               "db4492e34e")

_ALL_ENVS = (
    custody.BIN_ENV, custody.SHA_ENV, custody.REQUIRED_ENV,
    custody.AUDIT_CHECKPOINT_KEY_FILE_ENV,
    p1.BIN_ENV, p1.SHA_ENV, p1.REQUIRED_ENV, p1.SECRET_ENV,
    p1.VERIFYING_KEY_ENV, p1.SIGNER_ID_ENV,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for env in _ALL_ENVS:
        monkeypatch.delenv(env, raising=False)


def _checkpoint(sequence=41, head="ab" * 32):
    return {"anchor_id": "anchor-1", "sequence": sequence,
            "event_count": sequence + 1, "head_hash": head}


def _golden_record():
    return {
        "schema": acs.ED25519_SCHEMA, "anchor_id": "anchor-1",
        "signer_id": SIGNER, "sequence": 41, "event_count": 42,
        "head_hash": "ab" * 32,
        "prev_checkpoint_hash": acs.GENESIS_PREV_HASH,
        "anchored_us": 1_800_000_000_000_000,
        "signature": GOLDEN_SIGNATURE, "public_key_hex": PUBLIC_KEY,
        "checkpoint_hash": GOLDEN_HASH,
        "live_trading_authorized": False,
    }


def _fake_binary(tmp_path, monkeypatch, bin_env, sha_env, verdict,
                 returncode=0, name="fake-bin"):
    capture = tmp_path / f"{name}-capture.json"
    script = tmp_path / name
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "data = sys.stdin.read()\n"
        f"open({str(capture)!r}, 'w').write(json.dumps("
        "{'argv': sys.argv, 'env': dict(os.environ), 'stdin': data}))\n"
        f"print({json.dumps(verdict)!r})\n"
        f"sys.exit({returncode})\n")
    script.chmod(0o755)
    monkeypatch.setenv(bin_env, str(script))
    monkeypatch.setenv(sha_env, hashlib.sha256(
        script.read_bytes()).hexdigest())
    return capture


def test_golden_vector_message_and_hash():
    record = _golden_record()
    assert acs.checkpoint_message_ed25519(record) == (
        "osiris.audit-checkpoint.v2-ed25519|anchor-1|audit-signer-1"
        "|41|42|" + "ab" * 32 + "|" + "0" * 64 + "|1800000000000000")
    assert acs.checkpoint_hash_ed25519(record) == GOLDEN_HASH
    # v1 and v2 canonical forms / hashes are domain-separated.
    assert acs.checkpoint_hash(record) != GOLDEN_HASH


def test_sign_fails_closed_without_rust_custody():
    # No custody binary, no key file: no Python/HMAC fallback signer.
    with pytest.raises(ValueError, match="custody_input_malformed"):
        acs.sign_checkpoint_ed25519(
            _checkpoint(), signer_id=SIGNER,
            anchored_us=1_800_000_000_000_000)


def test_sign_delegates_to_rust_custody_path_only(tmp_path, monkeypatch):
    key_file = tmp_path / "audit-signer.seed"
    key_file.write_text("0123456789abcdef" * 4 + "\n")
    key_file.chmod(0o600)
    monkeypatch.setenv(custody.AUDIT_CHECKPOINT_KEY_FILE_ENV, str(key_file))
    capture = _fake_binary(
        tmp_path, monkeypatch, custody.BIN_ENV, custody.SHA_ENV, {
            "schema": "osiris.key-custody.v1", "verified": True,
            "reasons": [], "public_key_hex": PUBLIC_KEY,
            "signature_hex": GOLDEN_SIGNATURE,
            "checkpoint_hash": GOLDEN_HASH,
            "live_trading_authorized": False}, name="key-custody-fake")
    signed = acs.sign_checkpoint_ed25519(
        _checkpoint(), signer_id=SIGNER,
        anchored_us=1_800_000_000_000_000)
    assert signed["signature"] == GOLDEN_SIGNATURE
    assert signed["public_key_hex"] == PUBLIC_KEY
    assert signed["checkpoint_hash"] == GOLDEN_HASH
    assert signed["schema"] == acs.ED25519_SCHEMA
    assert signed["live_trading_authorized"] is False
    seen = json.loads(capture.read_text())
    # Only the key *path* crosses into Rust; seed bytes never appear
    # in argv, stdin or the child environment values Python built.
    assert seen["env"][custody.AUDIT_CHECKPOINT_KEY_FILE_ENV] == str(key_file)
    assert "0123456789abcdef" * 4 not in seen["stdin"]
    assert "0123456789abcdef" * 4 not in json.dumps(seen["env"])
    assert seen["stdin"].startswith(
        "osiris.key-custody.v1\taudit-checkpoint-sign\taudit-signer-1"
        "\tanchor-1\t41\t42\t")


def test_sign_rejects_rust_hash_disagreement(tmp_path, monkeypatch):
    monkeypatch.setenv(custody.AUDIT_CHECKPOINT_KEY_FILE_ENV, "/tmp/x.seed")
    _fake_binary(
        tmp_path, monkeypatch, custody.BIN_ENV, custody.SHA_ENV, {
            "schema": "osiris.key-custody.v1", "verified": True,
            "reasons": [], "public_key_hex": PUBLIC_KEY,
            "signature_hex": GOLDEN_SIGNATURE,
            "checkpoint_hash": "cd" * 32,
            "live_trading_authorized": False}, name="key-custody-fake")
    with pytest.raises(ValueError, match="disagreement"):
        acs.sign_checkpoint_ed25519(
            _checkpoint(), signer_id=SIGNER,
            anchored_us=1_800_000_000_000_000)


def test_verify_fails_closed_without_rust_verifier(monkeypatch):
    # Pinned key/signer configured but no Rust binary: v2 has no
    # python_only mode, so this must fail closed, never pass.
    monkeypatch.setenv(p1.VERIFYING_KEY_ENV, PUBLIC_KEY)
    monkeypatch.setenv(p1.SIGNER_ID_ENV, SIGNER)
    with pytest.raises(ValueError, match="rust_p1_verifier_unavailable"):
        acs.verify_signed_checkpoint_ed25519(
            _golden_record(), now_us=NOW_US)


def test_verify_fails_closed_without_pinned_key():
    with pytest.raises(ValueError, match="trust_not_configured"):
        acs.verify_signed_checkpoint_ed25519(
            _golden_record(), now_us=NOW_US)


def test_verify_rust_verdict_and_pinned_env(tmp_path, monkeypatch):
    monkeypatch.setenv(p1.VERIFYING_KEY_ENV, PUBLIC_KEY)
    monkeypatch.setenv(p1.SIGNER_ID_ENV, SIGNER)
    capture = _fake_binary(
        tmp_path, monkeypatch, p1.BIN_ENV, p1.SHA_ENV, {
            "schema": "osiris.p1-trust-verify.v1", "verified": True,
            "reason": "verified", "live_deployment_authorized": False,
            "live_trading_authorized": False}, name="p1-fake")
    ok = acs.verify_signed_checkpoint_ed25519(
        _golden_record(), now_us=NOW_US)
    assert ok["status"] == "verified"
    assert ok["verification_mode"] == "rust_and_python"
    assert ok["checkpoint_hash"] == GOLDEN_HASH
    assert ok["live_trading_authorized"] is False
    seen = json.loads(capture.read_text())
    # Pinned trust anchors travel via env from operator config; the
    # record itself cannot nominate its key or signer.
    assert seen["env"][p1.VERIFYING_KEY_ENV] == PUBLIC_KEY
    assert seen["env"][p1.SIGNER_ID_ENV] == SIGNER
    assert seen["stdin"].startswith(
        f"osiris.p1-trust-verify.v1\taudit-checkpoint-ed25519\t{NOW_US}\n"
        "checkpoint\tanchor-1\taudit-signer-1\t41\t42\t")


def test_verify_surfaces_rust_rejection(tmp_path, monkeypatch):
    monkeypatch.setenv(p1.VERIFYING_KEY_ENV, PUBLIC_KEY)
    monkeypatch.setenv(p1.SIGNER_ID_ENV, SIGNER)
    _fake_binary(
        tmp_path, monkeypatch, p1.BIN_ENV, p1.SHA_ENV, {
            "schema": "osiris.p1-trust-verify.v1", "verified": False,
            "reason": "audit_checkpoint_signature_invalid",
            "live_deployment_authorized": False,
            "live_trading_authorized": False},
        returncode=2, name="p1-fake")
    tampered = dict(_golden_record(), head_hash="ef" * 32)
    with pytest.raises(ValueError, match="signature_invalid"):
        acs.verify_signed_checkpoint_ed25519(tampered, now_us=NOW_US)


def test_verify_rejects_confusion_before_rust(monkeypatch):
    monkeypatch.setenv(p1.VERIFYING_KEY_ENV, PUBLIC_KEY)
    monkeypatch.setenv(p1.SIGNER_ID_ENV, SIGNER)
    # v1 HMAC record presented as v2 (algorithm confusion).
    v1 = dict(_golden_record(), schema="osiris.audit-checkpoint.v1",
              signature="1e24dc49d2211f840618c07a3d702165e402eb70a540403"
                        "dc33ab0d142e97f3a")
    with pytest.raises(ValueError, match="malformed"):
        acs.verify_signed_checkpoint_ed25519(v1, now_us=NOW_US)
    # Record nominating a different public key than the pin.
    foreign = dict(_golden_record(), public_key_hex="cd" * 32)
    with pytest.raises(ValueError, match="signer_mismatch"):
        acs.verify_signed_checkpoint_ed25519(foreign, now_us=NOW_US)
    # Separator-bearing signer id can never be a valid record.
    bad = dict(_golden_record(), signer_id="a|b")
    with pytest.raises(ValueError, match="malformed"):
        acs.verify_signed_checkpoint_ed25519(bad, now_us=NOW_US)
