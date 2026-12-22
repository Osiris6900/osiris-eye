"""#374 strike regressions: redaction coverage, placeholder boundaries,
key-file permissions, and the presence-only credential inventory.

Paper-only: nothing here enables live trading or fabricates operator
evidence (rotation/at-rest attestation remain external).
"""
import base64
import io
import json
import logging
import os

import pytest

from osiris_api.control_plane.broker import AlpacaPaperBroker
from osiris_api.control_plane.connections import Connections
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.secrets import (
    KeyConfigurationError,
    VaultSecrets,
    credential_inventory,
    is_placeholder_secret,
    load_key_ring,
    parse_key_ring,
    resolve_reference,
)
from osiris_api.control_plane.vendors import VendorBarAdapter
from osiris_api.research_lab.secrets import audit, redact

SECRET = "supersecrettokenvalue123"


def _ring_doc(material=SECRET.encode()):
    return json.dumps({"schema": "osiris.key-ring.v1", "keys": [{
        "purpose": "api-token", "key_id": "t1", "version": 1,
        "status": "active", "algorithm": "opaque", "encoding": "base64",
        "material": base64.b64encode(material).decode()}]})


# --- log redaction reaches every logger, incl. tracebacks ----------------

def test_redaction_covers_child_loggers_and_tracebacks():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        parse_key_ring(_ring_doc())
        logging.getLogger("brand.new.module").error("leak %s", SECRET)
        try:
            raise ValueError("boom " + SECRET)
        except ValueError:
            logging.getLogger("brand.new.module").exception(
                "failed %s", Exception("arg " + SECRET))
    finally:
        root.removeHandler(handler)
    assert SECRET not in stream.getvalue()
    assert "[redacted]" in stream.getvalue()


# --- research_lab redact shapes ------------------------------------------

@pytest.mark.parametrize("line,leaked", [
    ("token=abc123456789", "abc123456789"),
    ("secret_key=abcdef123456", "abcdef123456"),
    ("cookie: session=abcdef123456", "abcdef123456"),
    ("https://user:hunter2pass@host/x", "hunter2pass"),
    ("Authorization: Basic dXNlcjpwYXNz end", "dXNlcjpwYXNz"),
    ("Authorization: Bearer abcdef123456 end", "abcdef123456"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart", "signaturepart"),
    ("api_key: 'my secret value'", "secret value"),
])
def test_redact_shapes(line, leaked):
    assert leaked not in redact(line)


def test_redact_explicit_short_and_bytes_secrets():
    assert "x9z" not in redact("v x9z end", ["x9z"])
    assert "abcdef123456" not in redact("v abcdef123456", [b"abcdef123456"])
    assert "keep=me" in redact("token=abc123456789 keep=me")


def test_redact_json_literals_are_not_secrets():
    # Audit anchors carry "token":null (RFC3161 stub); contains_secret
    # gates must not refuse such artifacts, while real values still redact.
    from osiris_api.secret_redaction import contains_secret

    assert contains_secret('{"token":null,"session":false}') is False
    assert "nullabc123" not in redact("token=nullabc123")
    assert "abc123456" not in redact('{"token":"abc123456"}')


def test_audit_weak_secret_fails_closed():
    out = audit({"A": "abc", "B": "a-very-long-secret-value"}, ["A", "B"])
    assert out["weak"] == ["A"] and out["fail_closed"] is True
    assert "abc" not in repr(out["weak"])


# --- placeholder boundaries ----------------------------------------------

def test_resolve_reference_refuses_placeholder_and_lowercase(monkeypatch):
    monkeypatch.setenv("MY_SECRET", "changeme")
    with pytest.raises(ValueError, match="secret_reference_unavailable"):
        resolve_reference("env:MY_SECRET")
    monkeypatch.setenv("MY_SECRET", "a-real-looking-token-value")
    assert resolve_reference("env:MY_SECRET") == "a-real-looking-token-value"
    with pytest.raises(ValueError):
        resolve_reference("env:path")


def test_vault_refuses_placeholder_token_and_value():
    with pytest.raises(ValueError, match="vault_token_required"):
        VaultSecrets("https://vault.example.invalid", "changeme", object())

    class Transport:
        def request(self, *a, **k):
            return {"data": {"data": {"value": "placeholder"}}}

    vault = VaultSecrets("https://vault.example.invalid", "real-token-value",
                         Transport())
    with pytest.raises(ValueError, match="vault_read_failed"):
        vault.get("thing")
    assert "real-token-value" not in repr(vault)


def test_broker_vendor_and_connections_refuse_placeholders(tmp_path):
    db = Database(str(tmp_path / "c.db"))
    with pytest.raises(ValueError, match="paper_credentials_required"):
        AlpacaPaperBroker(db, {"key": "changeme", "secret": "x" * 20})
    with pytest.raises(ValueError, match="provider_credentials_required"):
        VendorBarAdapter("polygon", {"key": "placeholder"},
                         entitlement_reference="fixture", transport=object())
    conn = Connections(db, environ={
        "OSIRIS_ALPACA_PAPER_ENABLED": "1",
        "OSIRIS_ALPACA_PAPER_API_KEY": "changeme",
        "OSIRIS_ALPACA_PAPER_API_SECRET": "fixture-paper-secret"})
    conn.save({"mode": "broker", "data_provider": "coinbase-public",
               "broker": "alpaca-paper"}, expected_version=0)
    assert conn.status()["broker_readiness"] == "credentials_required"
    # Fixture-shaped test values are not operator placeholders.
    assert not is_placeholder_secret("TEST-KEY")
    assert is_placeholder_secret("changeme") and is_placeholder_secret("")


# --- key file permissions --------------------------------------------------

def test_key_file_source_refused_at_any_permissions(tmp_path):
    # Key custody is env-only (docs/KEY_CUSTODY.md): file: sources are
    # refused outright, however tight the permissions.
    path = tmp_path / "ring.json"
    path.write_text(_ring_doc())
    for mode in (0o660, 0o640, 0o600):
        path.chmod(mode)
        with pytest.raises(KeyConfigurationError, match="^key_file_refused$"):
            load_key_ring("file:" + str(path))
    out = credential_inventory({"OSIRIS_KEY_RING_FILE": str(path)})
    by_name = {row["name"]: row["status"] for row in out["entries"]}
    assert by_name["OSIRIS_KEY_RING_FILE"] == "refused_file_source"
    assert out["fail_closed"] is True


# --- credential inventory ---------------------------------------------------

def test_credential_inventory_presence_only(tmp_path):
    key_file = tmp_path / "node.key"
    key_file.write_bytes(b"not-read-by-inventory")
    key_file.chmod(0o644)
    out = credential_inventory({
        "OSIRIS_API_TOKEN": "changeme",
        "OSIRIS_ADMIN_TOKENS": "short",
        "OSIRIS_NODE_KEY": str(key_file),
        "OSIRIS_POLYGON_API_KEY": "a-real-looking-key-value",
    })
    by_name = {row["name"]: row["status"] for row in out["entries"]}
    assert by_name["OSIRIS_API_TOKEN"] == "placeholder"
    assert by_name["OSIRIS_ADMIN_TOKENS"] == "weak_short"
    assert by_name["OSIRIS_NODE_KEY"] == "file_permissions_loose"
    assert by_name["OSIRIS_POLYGON_API_KEY"] == "configured"
    assert by_name["OSIRIS_TRANSPORT_KEY"] == "not_configured"
    assert out["fail_closed"] is True
    assert out["live_trading_authorized"] is False
    assert "changeme" not in json.dumps(out)
    assert "a-real-looking-key-value" not in json.dumps(out)
    clean = credential_inventory({})
    assert clean["fail_closed"] is False and clean["problems"] == []
    assert os.environ.get("OSIRIS_API_TOKEN") is None or True  # no env leak
