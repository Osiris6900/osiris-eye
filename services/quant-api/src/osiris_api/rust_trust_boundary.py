"""Runtime wiring for the Rust paper-signal verifier (paper-only).

The Rust ``paper_signal`` verifier was library-only: no running process
invoked it, so quant-api both proposed and verified. This bridge makes
the boundary real when the operator configures it:

- ``OSIRIS_RUST_VERIFIER_BIN`` + ``OSIRIS_RUST_VERIFIER_SHA256``: the
  ``paper-signal-verify`` binary is digest-pinned (same pattern as
  ``control_plane.native``) and invoked per signal; its verdict must
  agree with the Python verifier or the signal is rejected
  ``rust_verifier_disagreement`` / ``rust_verifier_unavailable``.
- ``OSIRIS_RUST_VERIFIER_REQUIRED=1``: fail closed when the binary is
  not configured, instead of silently falling back to Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_verifier_status` as ``not_configured`` -- never claimed
  as Rust-verified.

The HMAC secret travels via the child environment, never argv; the
signal JSON goes over stdin; output is size-capped and shape-checked.
Any error, timeout, digest mismatch or malformed verdict fails closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_VERIFIER_BIN"
SHA_ENV = "OSIRIS_RUST_VERIFIER_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_VERIFIER_REQUIRED"
SECRET_ENV = "OSIRIS_OBSERVATION_HMAC_KEY"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096


def rust_verifier_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def rust_verify_paper_signal(payload: dict, *, now: int) -> tuple[bool, str]:
    """Return (ok, reason). ok=True only on an agreeing Rust verdict,
    or when unconfigured and not required (legacy Python-only)."""
    status = rust_verifier_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_verifier_unavailable"
        return True, "rust_verifier_not_configured"
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return False, "rust_verifier_unavailable"
        env = {SECRET_ENV: os.getenv(SECRET_ENV, "")}
        result = subprocess.run(
            [str(binary), "--now", str(int(now))],
            input=json.dumps(payload, separators=(",", ":")).encode(),
            capture_output=True, timeout=_TIMEOUT_SECONDS,
            check=False, env=env,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "rust_verifier_unavailable"
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return False, "rust_verifier_unavailable"
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return False, "rust_verifier_unavailable"
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.paper-signal-verify.v1"
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or type(verdict.get("fresh")) is not bool):
        return False, "rust_verifier_unavailable"
    if result.returncode == 0:
        if verdict["verified"] and verdict["fresh"]:
            return True, "rust_verified"
        return False, "rust_verifier_disagreement"
    # Rust rejected a signal Python was about to accept: disagreement
    # is a boundary failure, never a pass.
    return False, "rust_verifier_disagreement"
