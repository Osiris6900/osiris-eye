"""Rust keyless-archive verifier bridge: fail closed on disagreement.

The real Rust strictness (duplicate keys, control chars, tampering)
is covered by ``keyless_archive`` unit tests in services/p2p-node;
here the Python bridge contract is pinned with a fake digest-pinned
binary: agreeing verdict passes, anything else refuses the archive.
"""
import hashlib
import json
import os
import stat

import pytest

from osiris_api.keyless_archive_rust import (
    BIN_ENV,
    REQUIRED_ENV,
    SHA_ENV,
    keyless_archive_verifier_status,
)
from osiris_api.keyless_pipeline import GENESIS_HASH, SCHEMA, _record_hash, read_archive

LABELS = {
    "access": "keyless",
    "licensed": False,
    "vendor_rights_verified": False,
    "redistribution_authorized": False,
    "relay_to_peers_authorized": False,
    "live_trading_authorized": False,
}


def archive_bytes(close=100.5):
    record = {
        "schema": SCHEMA,
        "provider": "coinbase-public",
        "bar": {"symbol": "BTC-USD", "close": close},
        **LABELS,
        "prev_hash": GENESIS_HASH,
    }
    record["record_hash"] = _record_hash(record)
    line = json.dumps(record, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)
    return (line + "\n").encode(), record["record_hash"]


def write_archive(tmp_path, raw):
    path = tmp_path / "archive.jsonl"
    path.write_bytes(raw)
    return path


def install_fake_verifier(tmp_path, monkeypatch, verdict, exit_code=0):
    script = tmp_path / "keyless-archive-verify"
    body = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        f"print({verdict!r})\n"
        f"sys.exit({exit_code})\n"
    )
    script.write_text(body)
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv(BIN_ENV, str(script))
    monkeypatch.setenv(SHA_ENV, hashlib.sha256(script.read_bytes()).hexdigest())
    return script


def verdict_json(records, head, verified=True):
    return json.dumps({
        "schema": "osiris.keyless-archive-verify.v1",
        "verified": verified,
        "records": records,
        "head_hash": head,
        "reason": "ok" if verified else "chain_broken",
        "licensed": False,
        "live_trading_authorized": False,
    })


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (BIN_ENV, SHA_ENV, REQUIRED_ENV):
        monkeypatch.delenv(name, raising=False)


def test_unconfigured_is_honest_python_only(tmp_path):
    raw, _ = archive_bytes()
    assert len(read_archive(write_archive(tmp_path, raw))) == 1
    status = keyless_archive_verifier_status()
    assert status["mode"] == "python_only" and status["configured"] is False
    assert status["live_trading_authorized"] is False


def test_required_but_unconfigured_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(REQUIRED_ENV, "1")
    raw, _ = archive_bytes()
    with pytest.raises(ValueError, match="rust_archive_verifier_unavailable"):
        read_archive(write_archive(tmp_path, raw))


def test_agreeing_rust_verdict_passes(tmp_path, monkeypatch):
    raw, head = archive_bytes()
    install_fake_verifier(tmp_path, monkeypatch, verdict_json(1, head))
    assert len(read_archive(write_archive(tmp_path, raw))) == 1
    assert keyless_archive_verifier_status()["mode"] == "rust_and_python"


@pytest.mark.parametrize("verdict,exit_code", [
    ("rejected", 2),          # Rust rejects what Python accepted
    ("wrong_head", 0),        # count/head disagreement
    ("garbage", 0),           # malformed verdict
    ("crash", 3),             # config/input error exit
])
def test_disagreement_or_malformed_verdict_fails_closed(
        tmp_path, monkeypatch, verdict, exit_code):
    raw, _head = archive_bytes()
    bodies = {
        "rejected": verdict_json(0, GENESIS_HASH, verified=False),
        "wrong_head": verdict_json(1, GENESIS_HASH),
        "garbage": "not json",
        "crash": verdict_json(0, GENESIS_HASH, verified=False),
    }
    install_fake_verifier(tmp_path, monkeypatch, bodies[verdict], exit_code)
    with pytest.raises(ValueError, match="rust_archive_verifier_"):
        read_archive(write_archive(tmp_path, raw))


def test_digest_mismatch_fails_closed(tmp_path, monkeypatch):
    raw, head = archive_bytes()
    install_fake_verifier(tmp_path, monkeypatch, verdict_json(1, head))
    monkeypatch.setenv(SHA_ENV, "0" * 64)
    with pytest.raises(ValueError, match="rust_archive_verifier_unavailable"):
        read_archive(write_archive(tmp_path, raw))


def test_duplicate_keys_rejected_python_side(tmp_path):
    # Last-wins parsing would hash-verify this; ambiguity must refuse.
    raw, _ = archive_bytes()
    dup = raw.replace(b'"close":100.5', b'"close":1.0,"close":100.5')
    assert dup != raw
    with pytest.raises(ValueError, match="invalid_keyless_archive_record"):
        read_archive(write_archive(tmp_path, dup))


def test_nan_token_rejected_python_side(tmp_path):
    raw, _ = archive_bytes()
    poisoned = raw.replace(b'"close":100.5', b'"close":NaN')
    with pytest.raises(ValueError, match="invalid_keyless_archive_record"):
        read_archive(write_archive(tmp_path, poisoned))


def test_env_names_do_not_collide_with_signal_verifier():
    # Distinct from rust_trust_boundary's OSIRIS_RUST_VERIFIER_* so the
    # two binaries are pinned independently.
    assert "KEYLESS_ARCHIVE" in BIN_ENV and os.getenv(BIN_ENV) is None
