"""Runtime wiring for the Rust risk-primitives verifier (paper-only).

``risk-primitives-verify`` (``crates/risk-kernel/src/bin/``) exposes
the risk-kernel modules that were library-only -- ``identity_session``,
``network_recovery`` and ``platform`` -- over a tab-separated stdin
protocol (``osiris.risk-primitives.v1``): session shape, network
outage, VaR/ES, PSI, TCA, Amihud, signal aggregation, state
transition, clock, deploy, compliance and lineage checks. Until now
no Python bridge could digest-pin it, so it was absent from
``config/rust_verifier_bridges.json`` and a deployment could not force
it with ``REQUIRED=1``. This bridge closes that gap, following the
``rust_kill_switch`` pattern:

- ``OSIRIS_RUST_RISK_PRIMITIVES_BIN`` +
  ``OSIRIS_RUST_RISK_PRIMITIVES_SHA256``: the binary is digest-pinned
  and invoked per check; the verdict is shape-checked before it is
  trusted.
- ``OSIRIS_RUST_RISK_PRIMITIVES_REQUIRED=1``: fail closed
  (``unavailable``) when the binary is not configured, instead of
  silently falling back to Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_risk_primitives_status` as ``not_configured`` -- never
  claimed as Rust-verified.

Honest limits, carried from the binary: ``session-shape`` checks
presence/shape/freshness only (the signature is NOT verified there;
``signature_verified:false``) and ``lineage`` is an FNV-1a checksum,
not tamper evidence. Paper-only: every verdict carries
``live_trading_authorized:false`` and nothing here submits, routes or
authorizes an order.

Fields travel over stdin (never argv), are rejected if they could
break the tab/newline framing, output is size-capped, and the exit
code must agree with the verdict (0 only when ``ok`` is true, 2 on
rejection). Any error, timeout, digest mismatch or malformed verdict
fails closed as ``unavailable``.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_RISK_PRIMITIVES_BIN"
SHA_ENV = "OSIRIS_RUST_RISK_PRIMITIVES_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_RISK_PRIMITIVES_REQUIRED"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_MAX_INPUT_BYTES = 65_536
_SCHEMA = "osiris.risk-primitives.v1"
MODES = frozenset({
    "session-shape", "network-outage", "var-es", "psi", "tca",
    "amihud", "signals", "transition", "clock", "deploy",
    "compliance", "lineage",
})


def rust_risk_primitives_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def _framing_safe(value: object) -> bool:
    return (isinstance(value, str) and value != ""
            and not any(ch in value for ch in "\t\n\r\x00"))


def rust_risk_primitives_verify(
    mode: str,
    fields: list[str] | tuple[str, ...] = (),
    *,
    extra_lines: list[str] | tuple[str, ...] = (),
) -> tuple[str, dict | None]:
    """Return (status, verdict) for one risk-primitives check.

    ``status`` is ``not_configured`` (legacy Python-only, only when
    not required), ``ok`` with the shape-checked Rust verdict -- the
    caller must still honour ``verdict["ok"]``, a rejection verdict
    is a successful bridge call -- or ``unavailable``
    (configured-but-broken, required-but-missing, or framing-unsafe
    input): the caller must treat ``unavailable`` as a failed check,
    never as a pass. ``extra_lines`` carries the record lines only
    ``network-outage`` consumes; each must already be tab-joined
    fields with no newline.
    """
    status = rust_risk_primitives_status()
    if not status["configured"]:
        if status["required"]:
            return "unavailable", None
        return "not_configured", None
    if mode not in MODES or not all(_framing_safe(f) for f in fields):
        return "unavailable", None
    if extra_lines and mode != "network-outage":
        return "unavailable", None
    if not all(isinstance(line, str) and line != ""
               and not any(ch in line for ch in "\n\r\x00")
               and all(part != "" for part in line.split("\t"))
               for line in extra_lines):
        return "unavailable", None
    payload = "\t".join([_SCHEMA, mode, *fields])
    if extra_lines:
        payload += "\n" + "\n".join(extra_lines)
    raw = (payload + "\n").encode("utf-8")
    if len(raw) > _MAX_INPUT_BYTES:
        return "unavailable", None
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return "unavailable", None
        result = subprocess.run(
            [str(binary)],
            input=raw,
            capture_output=True, timeout=_TIMEOUT_SECONDS,
            check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unavailable", None
    if len(result.stdout) > _MAX_OUTPUT_BYTES:
        return "unavailable", None
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return "unavailable", None
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != _SCHEMA
            or verdict.get("mode") != mode
            or type(verdict.get("ok")) is not bool
            or verdict.get("paper_only") is not True
            or verdict.get("live_trading_authorized") is not False):
        return "unavailable", None
    # Exit code must agree with the verdict: 0 only when affirmative,
    # 2 on rejection/alarm/malformed. Anything else is tampered or
    # broken, never a pass.
    if result.returncode != (0 if verdict["ok"] else 2):
        return "unavailable", None
    return "ok", verdict
