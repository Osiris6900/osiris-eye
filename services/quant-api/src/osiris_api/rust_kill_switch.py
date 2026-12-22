"""Runtime wiring for the Rust kill-switch evaluator (paper-only).

The operator paper kill switch (``OSIRIS_PAPER_KILL_SWITCH``) is
consulted on every paper approval and fill path, and its two readings
(approval vs execution, garbage fails closed) were decided solely by
Python string parsing. The Rust risk kernel now mirrors that decision
(``crates/risk-kernel/src/kill_switch.rs``, shared vectors in
``tests/kill_switch_conformance.csv``) and this bridge makes the
boundary real when the operator configures it, following the
``rust_trust_boundary`` pattern:

- ``OSIRIS_RUST_KILL_SWITCH_BIN`` + ``OSIRIS_RUST_KILL_SWITCH_SHA256``:
  the ``kill-switch-eval`` binary is digest-pinned and invoked per
  reading; its verdict must agree with the Python reading or the
  switch is treated as engaged under both readings.
- ``OSIRIS_RUST_KILL_SWITCH_REQUIRED=1``: fail closed (engaged) when
  the binary is not configured, instead of silently falling back to
  Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_kill_switch_status` as ``not_configured`` -- never
  claimed as Rust-verified.

The raw environment value travels over stdin (never argv), output is
size-capped and shape-checked, and the verdict's internal consistency
(execution-engaged implies approval-engaged; the effective composition
recomputed in Python) is verified before it is trusted. Any error,
timeout, digest mismatch or malformed verdict fails closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_KILL_SWITCH_BIN"
SHA_ENV = "OSIRIS_RUST_KILL_SWITCH_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_KILL_SWITCH_REQUIRED"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_SCHEMA = "osiris.kill-switch-eval.v1"


def rust_kill_switch_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def rust_kill_switch_reading(
    raw_value: str | None,
    *,
    persisted: bool = False,
    caller_kill_claim: object = False,
) -> tuple[str, dict | None]:
    """Return (status, verdict).

    ``status`` is ``not_configured`` (legacy Python-only, only when not
    required), ``ok`` with the shape-checked Rust verdict, or
    ``unavailable`` (configured-but-broken, or required-but-missing):
    the caller must treat ``unavailable`` as engaged.
    """
    status = rust_kill_switch_status()
    if not status["configured"]:
        if status["required"]:
            return "unavailable", None
        return "not_configured", None
    if caller_kill_claim is True:
        caller = "true"
    elif caller_kill_claim is False:
        caller = "false"
    else:  # anything else is not exactly False: it engages
        caller = "absent"
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return "unavailable", None
        # surrogateescape round-trips the exact bytes os.getenv decoded,
        # so Rust judges the same value the operator set.
        raw = b"" if raw_value is None else raw_value.encode(
            "utf-8", "surrogateescape")
        result = subprocess.run(
            [str(binary),
             "--env-present", "0" if raw_value is None else "1",
             "--persisted", "1" if persisted is True else "0",
             "--caller", caller],
            input=raw,
            capture_output=True, timeout=_TIMEOUT_SECONDS,
            check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unavailable", None
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode != 0:
        return "unavailable", None
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return "unavailable", None
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != _SCHEMA
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("approval_engaged")) is not bool
            or type(verdict.get("execution_engaged")) is not bool
            or type(verdict.get("effective_execution_kill")) is not bool):
        return "unavailable", None
    # Internal consistency: a verdict that contradicts the decision
    # rules is tampered or broken, never a pass.
    if verdict["execution_engaged"] and not verdict["approval_engaged"]:
        return "unavailable", None
    expected_effective = bool(
        persisted is True
        or verdict["execution_engaged"]
        or caller_kill_claim is not False
    )
    if verdict["effective_execution_kill"] is not expected_effective:
        return "unavailable", None
    return "ok", verdict
