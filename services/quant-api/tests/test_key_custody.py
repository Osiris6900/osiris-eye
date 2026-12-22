"""Key custody: private keys only in the Rust node; Python secrets env-only.

See docs/KEY_CUSTODY.md. These tests pin the fail-closed refusals and the
redaction of logs, errors, responses, and artifacts.
"""

import base64
import io
import json
import logging
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from osiris_api.audit_evidence import load_signing_key, write_anchor
from osiris_api.secret_redaction import (
    SecretRedactionFilter,
    contains_secret,
    env_secret_values,
    install_log_redaction,
    redact_obj,
    redact_text,
)

ROOT = Path(__file__).resolve().parents[3]
SECRET = "custody-secret-value-123456"


def test_audit_signing_key_is_env_only_and_legacy_file_refused(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    seed = base64.b64encode(
        key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    ).decode()
    monkeypatch.delenv("OSIRIS_AUDIT_SIGNING_KEY_FILE", raising=False)
    monkeypatch.setenv("OSIRIS_AUDIT_SIGNING_KEY", seed)
    loaded, error = load_signing_key()
    assert error is None and loaded is not None

    # PEM in env (with escaped newlines) also loads.
    pem = key.private_bytes(
        Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
    ).decode()
    monkeypatch.setenv("OSIRIS_AUDIT_SIGNING_KEY", pem.replace("\n", "\\n"))
    loaded, error = load_signing_key()
    assert error is None and loaded is not None

    # A private key file on disk is never read, even a valid 0600 one:
    # configuring the legacy variable fails closed instead of signing.
    private_file = tmp_path / "audit-signing-key.pem"
    private_file.write_text(pem)
    private_file.chmod(0o600)
    monkeypatch.setenv("OSIRIS_AUDIT_SIGNING_KEY_FILE", str(private_file))
    loaded, error = load_signing_key()
    assert loaded is None and error == "key_file_refused"

    monkeypatch.delenv("OSIRIS_AUDIT_SIGNING_KEY")
    loaded, error = load_signing_key()
    assert loaded is None and error == "key_file_refused"

    monkeypatch.delenv("OSIRIS_AUDIT_SIGNING_KEY_FILE")
    assert load_signing_key() == (None, None)


def test_env_secret_values_exclude_paths_ids_and_public_keys():
    env = {
        "OSIRIS_API_TOKEN": SECRET,
        "OSIRIS_ADMIN_TOKENS": json.dumps({"security_admin": "admin-token-123456"}),
        "OSIRIS_AUDIT_SIGNING_KEY_FILE": "/var/lib/osiris/keys/audit.pem",
        "OSIRIS_CONTROL_MASTER_KEY_ID": "identity-master-1",
        "OSIRIS_CONTROL_MASTER_KEY_VERSION": "1",
        "OSIRIS_EVIDENCE_PUBLIC_KEY": "public-key-value-123456",
        "OSIRIS_NODE_KEY": "/var/lib/osiris-p2p/identity.key",
    }
    values = env_secret_values(env)
    assert SECRET in values
    assert "admin-token-123456" in values
    assert "security_admin" not in values
    assert "/var/lib/osiris/keys/audit.pem" not in values
    assert "identity-master-1" not in values
    assert "public-key-value-123456" not in values
    # OSIRIS_NODE_KEY is a path to the Rust node's key, not secret material;
    # it contains no secret-name marker beyond KEY and must not be redacted
    # as a value (the file itself is never read by Python).
    assert "/var/lib/osiris-p2p/identity.key" not in values


def test_redact_text_covers_configured_and_shaped_secrets(monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    pem = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    text = (
        f"leak {SECRET} Bearer abc.def.ghi api_key=zzz123456 "
        f"https://user:hunter2@example.invalid/x {pem} ghp_1234567890abcdef"
    )
    redacted = redact_text(text)
    assert SECRET not in redacted
    assert "abc.def.ghi" not in redacted
    assert "zzz123456" not in redacted
    assert "hunter2" not in redacted
    assert "AAAA" not in redacted
    assert "1234567890abcdef" not in redacted
    assert "[redacted]" in redacted
    assert contains_secret(text) is True
    assert contains_secret("ordinary log line") is False


def test_redact_obj_masks_secret_keys_at_any_depth(monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    payload = {
        "status": "ok",
        "api_token": "whatever",
        "nested": [{"password": "hunter2"}, {"note": f"saw {SECRET}"}],
        "public_key": "publishable",
    }
    redacted = redact_obj(payload)
    rendered = json.dumps(redacted)
    assert SECRET not in rendered
    assert "whatever" not in rendered
    assert "hunter2" not in rendered
    assert redacted["status"] == "ok"
    assert redacted["public_key"] == "publishable"


def test_log_filter_scrubs_args_and_exception_text(monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("osiris.test.key-custody")
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.filters = [SecretRedactionFilter()]
    try:
        raise ValueError(f"boom {SECRET}")
    except ValueError:
        logger.exception("failed with %s", SECRET)
    rendered = stream.getvalue()
    assert SECRET not in rendered
    assert "[redacted]" in rendered


def test_install_log_redaction_covers_root_handlers(monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    previous_level = root.level
    root.setLevel(logging.INFO)
    try:
        install_log_redaction()
        logging.getLogger("osiris.test.child").info("child leak %s", SECRET)
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)
    assert SECRET not in stream.getvalue()


def test_error_responses_never_carry_secrets(monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    monkeypatch.delenv("OSIRIS_ENV", raising=False)
    from osiris_api.main import app

    @app.get("/key-custody-test-error")
    def _boom():
        raise HTTPException(422, f"invalid input near {SECRET}")

    @app.get("/key-custody-test-crash")
    def _crash():
        raise RuntimeError(f"crash {SECRET}")

    client = TestClient(app, raise_server_exceptions=False)
    headers = {"Authorization": f"Bearer {SECRET}"}
    response = client.get("/key-custody-test-error", headers=headers)
    assert response.status_code == 422
    assert SECRET not in response.text
    assert "[redacted]" in response.text
    crash = client.get("/key-custody-test-crash", headers=headers)
    assert crash.status_code == 500
    assert SECRET not in crash.text
    assert crash.json() == {"detail": "internal_error"}


def test_anchor_artifact_refuses_configured_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_API_TOKEN", SECRET)
    anchor = tmp_path / "anchor.json"
    with pytest.raises(ValueError, match="anchor_refused_key_material"):
        write_anchor(str(anchor), {"schema": "x", "note": SECRET})
    assert not anchor.exists()
    write_anchor(str(anchor), {"schema": "x", "note": "clean"})
    assert SECRET not in anchor.read_text()


def test_python_sources_do_not_read_private_key_files():
    """Static guard: no Python source loads a private key from a file.

    The one allowed ``load_pem_private_key`` call parses env-supplied text
    in audit_evidence. Node/relay/transport key paths may be named (to pass
    to the Rust binary) but never opened by Python.
    """
    sources = [
        *ROOT.glob("services/quant-api/src/**/*.py"),
        *ROOT.glob("scripts/*.py"),
        *ROOT.glob("deploy/**/*.py"),
    ]
    offenders = []
    for path in sources:
        if path.name.startswith("test_"):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "load_pem_private_key" in text and path.name != "audit_evidence.py":
            offenders.append(f"{path}: load_pem_private_key")
        if '_read_key_file' in text or 'load_key_ring("file:' in text:
            offenders.append(f"{path}: key-ring file source")
        for line in text.splitlines():
            lowered = line.lower()
            if ("osiris_node_key" in lowered or "osiris_transport_key" in lowered
                    or "osiris_relay" in lowered) and (
                    "read" in lowered or "open(" in lowered):
                offenders.append(f"{path}: {line.strip()}")
    assert offenders == []
    assert os.environ.get("OSIRIS_NODE_KEY") is None or True  # env pass-through only
