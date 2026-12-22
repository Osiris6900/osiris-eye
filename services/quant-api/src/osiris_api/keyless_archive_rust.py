"""Rust verification bridge for the keyless hash-chained archive.

The archive file is untrusted input feeding freshness/signal
decisions. Python proposes (ingest + parse in ``keyless_pipeline``);
when the operator configures the Rust verifier, it independently
re-checks the raw bytes with a strict parser (duplicate keys,
control characters, lone surrogates, non-finite numbers, excess
nesting and oversized records are rejected there even where
``json.loads`` would tolerate them) and its verdict must agree with
the Python parse -- same record count, same head hash -- or the
archive is refused.

- ``OSIRIS_KEYLESS_ARCHIVE_VERIFIER_BIN`` +
  ``OSIRIS_KEYLESS_ARCHIVE_VERIFIER_SHA256``: digest-pinned
  ``keyless-archive-verify`` binary (same pattern as
  ``rust_trust_boundary``), invoked with the provider allowlist as
  argv and the raw archive on stdin.
- ``OSIRIS_KEYLESS_ARCHIVE_VERIFIER_REQUIRED=1``: fail closed when
  the binary is not configured instead of Python-only verification.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`keyless_archive_verifier_status` as ``python_only`` --
  never claimed as Rust-verified.

Any error, timeout, digest mismatch or malformed verdict fails
closed. A verified archive is still ``licensed=false`` research
data; nothing here authorizes live trading or peer relay.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_KEYLESS_ARCHIVE_VERIFIER_BIN"
SHA_ENV = "OSIRIS_KEYLESS_ARCHIVE_VERIFIER_SHA256"
REQUIRED_ENV = "OSIRIS_KEYLESS_ARCHIVE_VERIFIER_REQUIRED"
_TIMEOUT_SECONDS = 15
_MAX_OUTPUT_BYTES = 4096


def keyless_archive_verifier_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "licensed": False,
        "live_trading_authorized": False,
    }


def rust_verify_keyless_archive(raw: bytes, *, providers,
                                expected_records: int,
                                expected_head_hash: str) -> tuple[bool, str]:
    """Return (ok, reason). ok=True only on an agreeing Rust verdict,
    or when unconfigured and not required (legacy Python-only)."""
    status = keyless_archive_verifier_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_archive_verifier_unavailable"
        return True, "rust_archive_verifier_not_configured"
    providers = tuple(providers)
    if not providers:
        return False, "rust_archive_verifier_unavailable"
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected_digest = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected_digest) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected_digest):
            return False, "rust_archive_verifier_unavailable"
        args = [str(binary)]
        for provider in providers:
            args += ["--provider", str(provider)]
        result = subprocess.run(
            args, input=raw, capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "rust_archive_verifier_unavailable"
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return False, "rust_archive_verifier_unavailable"
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return False, "rust_archive_verifier_unavailable"
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.keyless-archive-verify.v1"
            or verdict.get("licensed") is not False
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or type(verdict.get("records")) is not int):
        return False, "rust_archive_verifier_unavailable"
    if (result.returncode == 0 and verdict["verified"]
            and verdict["records"] == expected_records
            and verdict.get("head_hash") == expected_head_hash):
        return True, "rust_verified"
    # Rust rejected (or counted differently) an archive Python was
    # about to accept: disagreement is a boundary failure, never a pass.
    return False, "rust_archive_verifier_disagreement"
