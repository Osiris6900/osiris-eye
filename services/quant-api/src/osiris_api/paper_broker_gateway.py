"""Python side of the Rust paper-broker credential gateway.

The raw Alpaca PAPER credential never enters Python: it lives in an
operator-owned 0600 file that only the digest-pinned Rust
``paper-broker-gateway`` binary reads
(``crates/risk-kernel/src/broker_gateway.rs``). Python passes the
file *path*, the gateway state directory, the order fingerprint and
an operator-issued single-use approval token; Rust verifies the
token MAC (keyed by the credential secret Python never sees),
consumes it exactly once against a durable ledger, and only then
POSTs to the hardcoded Alpaca paper origin. Python therefore cannot
solely approve a paper-broker submission, and there is no live
routing: the origin is compiled into the Rust binary.

Configuration (all or nothing):
- ``OSIRIS_PAPER_BROKER_GATEWAY_BIN`` + ``..._SHA256``: digest-pinned
  gateway binary.
- ``OSIRIS_PAPER_BROKER_CREDENTIAL_FILE``: path only; Python must
  never open it.
- ``OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR``: consumed-token ledger.
- ``OSIRIS_PAPER_BROKER_GATEWAY_CURL_BIN`` (optional): absolute curl
  path for the Rust binary; defaults to ``/usr/bin/curl`` there.
- ``OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED=1``: the legacy
  credentials-in-Python broker constructor refuses, and gateway
  submissions fail closed when the gateway is not configured.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_PAPER_BROKER_GATEWAY_BIN"
SHA_ENV = "OSIRIS_PAPER_BROKER_GATEWAY_SHA256"
REQUIRED_ENV = "OSIRIS_PAPER_BROKER_GATEWAY_REQUIRED"
CREDENTIAL_FILE_ENV = "OSIRIS_PAPER_BROKER_CREDENTIAL_FILE"
STATE_DIR_ENV = "OSIRIS_PAPER_BROKER_GATEWAY_STATE_DIR"
CURL_BIN_ENV = "OSIRIS_PAPER_BROKER_GATEWAY_CURL_BIN"
_TIMEOUT_SECONDS = 30
_MAX_OUTPUT_BYTES = 256 * 1024 + 4096
_SCHEMA = "osiris.paper-broker-gateway.v1"
_TOKEN_FIELDS = ("token_id", "order_fingerprint", "expires_at", "nonce", "mac")
_REASONS = frozenset({
    "approval_token_consumed",
    "paper_broker_submitted",
    "approval_token_material_invalid",
    "approval_token_tampered",
    "approval_token_expired",
    "approval_token_already_consumed",
    "approval_token_ledger_unavailable",
    "approval_token_expiry_invalid",
    "paper_credential_unavailable",
    "paper_credential_permissions_refused",
    "paper_credential_invalid",
    "paper_broker_body_invalid",
    "paper_broker_gateway_unavailable",
    "paper_broker_send_failed",
})


def paper_broker_gateway_status() -> dict:
    configured = all(os.getenv(name, "").strip() for name in (
        BIN_ENV, SHA_ENV, CREDENTIAL_FILE_ENV, STATE_DIR_ENV))
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_gateway" if configured else "python_credentials",
        "credential_held_by_python": not configured,
        "live_trading_authorized": False,
    }


def _run_gateway(mode: str, stdin: bytes) -> tuple[dict | None, bytes]:
    """Invoke the digest-pinned gateway; (verdict, trailing body)."""
    status = paper_broker_gateway_status()
    if not status["configured"]:
        return None, b""
    argv = [mode,
            "--credential-file", os.environ[CREDENTIAL_FILE_ENV],
            "--state-dir", os.environ[STATE_DIR_ENV]]
    curl_bin = os.getenv(CURL_BIN_ENV, "").strip()
    if curl_bin:
        argv += ["--curl-bin", curl_bin]
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return None, b""
        result = subprocess.run(
            [str(binary), *argv],
            input=stdin, capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, b""
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode != 0:
        return None, b""
    verdict_line, _, body = result.stdout.partition(b"\n")
    try:
        verdict = json.loads(verdict_line)
    except (ValueError, UnicodeDecodeError):
        return None, b""
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != _SCHEMA
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("authorized")) is not bool
            or verdict.get("reason") not in _REASONS
            or not isinstance(verdict.get("credential_fingerprint"), str)):
        return None, b""
    return verdict, body


def _token_stdin(token: object, order_fingerprint: str) -> bytes | None:
    if not isinstance(token, dict) or set(token) != set(_TOKEN_FIELDS):
        return None
    if token.get("order_fingerprint") != order_fingerprint:
        return None
    lines = []
    for field in _TOKEN_FIELDS:
        value = token[field]
        if field == "expires_at":
            if type(value) is not int:
                return None
        elif not isinstance(value, str) or not value \
                or any(char in value for char in "\r\n="):
            return None
        lines.append(f"{field}={value}")
    return ("\n".join(lines) + "\n").encode()


def gateway_consume_approval(token: object, order_fingerprint: str) -> tuple[bool, str]:
    """Consume a single-use approval token in Rust. Fail-closed."""
    stdin = _token_stdin(token, order_fingerprint)
    if stdin is None:
        return False, "approval_token_material_invalid"
    verdict, _body = _run_gateway("consume", stdin)
    if verdict is None:
        return False, "paper_broker_gateway_unavailable"
    return verdict["authorized"], verdict["reason"]


def gateway_submit_paper_order(
    token: object, order_fingerprint: str, body: dict,
) -> tuple[bool, str, dict | None]:
    """Consume the token and submit to the paper origin, in Rust.

    Returns (authorized, reason, broker_response). ``authorized``
    with reason ``paper_broker_send_failed`` means the token was
    burned but the send outcome is unknown: reconcile, never retry
    with the same token. The raw credential is never returned.
    """
    stdin = _token_stdin(token, order_fingerprint)
    if stdin is None:
        return False, "approval_token_material_invalid", None
    payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    if len(payload) > 16 * 1024:
        return False, "paper_broker_body_invalid", None
    verdict, response_body = _run_gateway(
        "submit", stdin + b"---\n" + payload)
    if verdict is None:
        return False, "paper_broker_gateway_unavailable", None
    if not verdict["authorized"]:
        return False, verdict["reason"], None
    if verdict["reason"] != "paper_broker_submitted":
        return True, verdict["reason"], None
    try:
        response = json.loads(response_body)
    except (ValueError, UnicodeDecodeError):
        return True, "paper_broker_send_failed", None
    if not isinstance(response, dict):
        return True, "paper_broker_send_failed", None
    return True, "paper_broker_submitted", response


def gateway_broker_request(method: str, path: str) -> dict:
    """GET/DELETE order lookup/cancel through Rust (no token needed:
    these cannot create exposure; Rust refuses every other path).
    Raises ValueError with a stable reason on any failure."""
    if method not in ("GET", "DELETE") or not isinstance(path, str):
        raise ValueError("paper_broker_body_invalid")
    status = paper_broker_gateway_status()
    if not status["configured"]:
        raise ValueError("paper_broker_gateway_unavailable")
    argv = ["request",
            "--credential-file", os.environ[CREDENTIAL_FILE_ENV],
            "--state-dir", os.environ[STATE_DIR_ENV],
            "--method", method, "--path", path]
    curl_bin = os.getenv(CURL_BIN_ENV, "").strip()
    if curl_bin:
        argv += ["--curl-bin", curl_bin]
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            raise ValueError("paper_broker_gateway_unavailable")
        result = subprocess.run(
            [str(binary), *argv], input=b"", capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("paper_broker_gateway_unavailable") from exc
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode != 0:
        raise ValueError("paper_broker_gateway_unavailable")
    verdict_line, _, body = result.stdout.partition(b"\n")
    try:
        verdict = json.loads(verdict_line)
        response = json.loads(body) if body.strip() else {}
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("paper_broker_send_failed") from exc
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != _SCHEMA
            or verdict.get("live_trading_authorized") is not False
            or verdict.get("authorized") is not True
            or verdict.get("reason") != "paper_broker_submitted"
            or not isinstance(response, dict)):
        raise ValueError("paper_broker_send_failed")
    return response
