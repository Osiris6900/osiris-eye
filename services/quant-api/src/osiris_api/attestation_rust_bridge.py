"""Runtime wiring for the Rust integration-gate attestation verifier.

The Rust ``attestation`` verifier (``crates/risk-kernel``) was
library-only: no running process invoked it, so quant-api both
proposed and verified all four gate attestations (observation,
license, model approval, risk approval) in Python. This bridge makes
the boundary real when the operator configures it, mirroring
``rust_trust_boundary`` for paper signals:

- ``OSIRIS_RUST_ATTESTATION_BIN`` + ``OSIRIS_RUST_ATTESTATION_SHA256``:
  the ``attestation-verify`` binary is digest-pinned and invoked for
  an otherwise-eligible paper gate; Rust re-verifies every HMAC,
  lifetime/freshness window, trusted-actor and subject binding, and
  recomputes the observation / paper-intent artifact hashes from the
  raw fields. Any disagreement rejects the gate
  ``rust_attestation_disagreement``; an unavailable/malformed verdict
  rejects ``rust_attestation_verifier_unavailable``.
- ``OSIRIS_RUST_ATTESTATION_REQUIRED=1``: fail closed when the binary
  is not configured, instead of silently falling back to Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_attestation_status` as ``python_only`` -- never claimed
  as Rust-verified.

The HMAC secret travels via the child environment, never argv; the
attestation payload goes over stdin in the strict tab-separated
protocol documented in ``attestation-verify.rs`` (tab/newline/control
characters can never appear in a signed field; any that do fail
closed here before spawning). Output is size-capped and shape-checked.
Gate policy that is not cryptography (separation of duties,
observation actor == source, kill switch, single-use claim) stays in
``integration_gate``; this bridge is only the Rust verification vote.
Paper-only: a valid verdict never authorizes live trading.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_ATTESTATION_BIN"
SHA_ENV = "OSIRIS_RUST_ATTESTATION_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_ATTESTATION_REQUIRED"
SECRET_ENV = "OSIRIS_INTEGRATION_GATE_SECRET"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,127}\Z")
_EXPECTED_ROLES = ("observation", "license", "model_approval",
                   "risk_approval")
_EXPECTED_KINDS = ("observation", "none", "none", "intent")


def rust_attestation_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def _clean_field(value) -> str | None:
    """A protocol field, or None if it could break field boundaries."""
    if not isinstance(value, str) or not value:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


def _amount(value) -> str | None:
    # repr() round-trips an IEEE-754 double exactly, so Rust formats
    # the identical value Python canonicalized.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return repr(float(value))


def _encode_payload(payload: dict) -> bytes | None:
    """Strict tab-separated protocol; None on any malformed field."""
    try:
        lines = [f"osiris.attestation-verify.v1\t{int(payload['now_us'])}"]
        obs = payload["observation_artifact"]
        price = _amount(obs["price"])
        fields = [_clean_field(obs["source"]), _clean_field(obs["instrument"])]
        if price is None or None in fields:
            return None
        lines.append(
            f"observation-artifact\t{fields[0]}\t{fields[1]}\t"
            f"{int(obs['event_us'])}\t{int(obs['available_us'])}\t{price}")
        intent = payload["intent_artifact"]
        quantity, max_notional = (_amount(intent["quantity"]),
                                  _amount(intent["max_notional"]))
        fields = [_clean_field(intent["model_id"]),
                  _clean_field(intent["instrument"])]
        if quantity is None or max_notional is None or None in fields:
            return None
        lines.append(
            f"intent-artifact\t{fields[0]}\t{fields[1]}\t"
            f"{quantity}\t{max_notional}")
        checks = payload["attestations"]
        if len(checks) != len(_EXPECTED_ROLES):
            return None
        for check, role, kind in zip(checks, _EXPECTED_ROLES,
                                     _EXPECTED_KINDS):
            att = check["attestation"]
            trusted = [_clean_field(actor) for actor in check["trusted"]]
            fields = [
                _clean_field(check["expected_subject"]),
                _clean_field(att["role"]), _clean_field(att["actor"]),
                _clean_field(att["subject"]),
                _clean_field(att["artifact_sha256"]),
                _clean_field(att["signature"]),
            ]
            if (check["expected_role"] != role
                    or check["artifact_kind"] != kind
                    or not trusted or None in trusted or None in fields):
                return None
            lines.append("\t".join([
                "attestation", role, fields[0], kind, fields[1], fields[2],
                fields[3], fields[4], str(int(att["issued_us"])),
                str(int(att["expires_us"])), fields[5], *trusted,
            ]))
    except (KeyError, TypeError, ValueError):
        return None
    return ("\n".join(lines) + "\n").encode("utf-8")


def rust_verify_gate_attestations(payload: dict) -> tuple[bool, str, list]:
    """Return (ok, reason, rust_reasons).

    ok=True only on an agreeing Rust verdict, or when unconfigured and
    not required (legacy Python-only, reported as such)."""
    status = rust_attestation_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_attestation_verifier_unavailable", []
        return True, "rust_attestation_not_configured", []
    encoded = _encode_payload(payload)
    if encoded is None:
        return False, "rust_attestation_verifier_unavailable", []
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return False, "rust_attestation_verifier_unavailable", []
        env = {SECRET_ENV: os.getenv(SECRET_ENV, "")}
        result = subprocess.run(
            [str(binary)], input=encoded, capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env=env,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "rust_attestation_verifier_unavailable", []
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return False, "rust_attestation_verifier_unavailable", []
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return False, "rust_attestation_verifier_unavailable", []
    reasons = verdict.get("reasons") if isinstance(verdict, dict) else None
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.attestation-verify.v1"
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or not isinstance(reasons, list) or len(reasons) > 32
            or any(not isinstance(r, str) or not _REASON_PATTERN.match(r)
                   for r in reasons)):
        return False, "rust_attestation_verifier_unavailable", []
    if result.returncode == 0 and verdict["verified"] and not reasons:
        return True, "rust_attestation_verified", []
    # Rust rejected evidence Python was about to accept (or returned an
    # inconsistent verdict): disagreement is a boundary failure, never
    # a pass.
    return False, "rust_attestation_disagreement", reasons
