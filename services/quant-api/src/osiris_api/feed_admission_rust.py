"""Runtime wiring for the Rust feed-admission verifier.

Untrusted market-feed / peer prints are proposed by Python (mapping,
instrument-master consistency, sequence cursors) but the strict
print-level validation -- field shapes, numeric bounds, timestamp
ordering/freshness, provenance honesty (keyless is never licensed) --
is re-decided by the Rust trust boundary
(``crates/risk-kernel/src/feed_admission.rs``) when configured,
mirroring ``attestation_rust_bridge``:

- ``OSIRIS_RUST_FEED_ADMISSION_BIN`` + ``OSIRIS_RUST_FEED_ADMISSION_SHA256``:
  the ``feed-admission-verify`` binary is digest-pinned and invoked
  for every otherwise-admissible print. Any disagreement rejects
  ``rust_feed_admission_disagreement``; an unavailable/malformed
  verdict rejects ``rust_feed_admission_verifier_unavailable``.
- ``OSIRIS_RUST_FEED_ADMISSION_REQUIRED=1``: fail closed when the
  binary is not configured, instead of silently falling back to
  Python-only validation.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_feed_admission_status` as ``python_only`` -- never
  claimed as Rust-verified.

The payload goes over stdin in the strict tab-separated protocol
documented in ``feed-admission-verify.rs``; fields that could break
field boundaries fail closed here before spawning. Output is
size-capped and shape-checked, including ``licensed=false`` for
keyless provenance and every redistribution/relay/live flag false.
Paper-only: admission never authorizes live trading.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_FEED_ADMISSION_BIN"
SHA_ENV = "OSIRIS_RUST_FEED_ADMISSION_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_FEED_ADMISSION_REQUIRED"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,127}\Z")


def rust_feed_admission_status() -> dict:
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
    if any(ord(c) < 33 or ord(c) == 127 for c in value):
        return None
    return value


def _amount(value) -> str | None:
    # repr() round-trips an IEEE-754 double exactly, so Rust parses
    # the identical value Python validated.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return repr(float(value))


def _encode_payload(payload: dict) -> bytes | None:
    """Strict tab-separated protocol; None on any malformed field."""
    try:
        provenance = payload["provenance"]
        if provenance not in ("keyless", "licensed"):
            return None
        price = _amount(payload["price"])
        size = payload.get("size")
        size_field = "-" if size is None else _amount(size)
        entitlement = payload.get("entitlement_ref")
        entitlement_field = "-" if entitlement is None else _clean_field(entitlement)
        fields = [
            _clean_field(payload["provider"]),
            _clean_field(payload["instrument"]),
        ]
        if price is None or size_field is None or entitlement_field is None \
                or None in fields:
            return None
        for flag in ("licensed_claim", "redistribution_claim"):
            if type(payload[flag]) is not bool:
                return None
        line = "\t".join([
            "osiris.feed-admission.v1",
            str(int(payload["now_us"])), str(int(payload["max_age_us"])),
            fields[0], fields[1], price, size_field,
            str(int(payload["event_us"])), str(int(payload["available_us"])),
            str(int(payload["sequence"])), provenance,
            "1" if payload["licensed_claim"] else "0",
            "1" if payload["redistribution_claim"] else "0",
            entitlement_field,
        ])
    except (KeyError, TypeError, ValueError):
        return None
    return (line + "\n").encode("utf-8")


def rust_verify_feed_print(payload: dict) -> tuple[bool, str, list]:
    """Return (ok, reason, rust_reasons).

    ok=True only on an agreeing Rust verdict, or when unconfigured
    and not required (legacy Python-only, reported as such)."""
    status = rust_feed_admission_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_feed_admission_verifier_unavailable", []
        return True, "rust_feed_admission_not_configured", []
    encoded = _encode_payload(payload)
    if encoded is None:
        return False, "rust_feed_admission_verifier_unavailable", []
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return False, "rust_feed_admission_verifier_unavailable", []
        result = subprocess.run(
            [str(binary)], input=encoded, capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "rust_feed_admission_verifier_unavailable", []
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return False, "rust_feed_admission_verifier_unavailable", []
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return False, "rust_feed_admission_verifier_unavailable", []
    reasons = verdict.get("reasons") if isinstance(verdict, dict) else None
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.feed-admission.v1"
            or verdict.get("license_verified") is not False
            or verdict.get("redistribution_authorized") is not False
            or verdict.get("relay_to_peers_authorized") is not False
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("admitted")) is not bool
            or type(verdict.get("licensed")) is not bool
            or not isinstance(reasons, list) or len(reasons) > 32
            or any(not isinstance(r, str) or not _REASON_PATTERN.match(r)
                   for r in reasons)):
        return False, "rust_feed_admission_verifier_unavailable", []
    # Keyless provenance can never come back licensed, whatever the
    # binary claims; that is a boundary failure, not a pass.
    if payload.get("provenance") == "keyless" and verdict["licensed"]:
        return False, "rust_feed_admission_disagreement", reasons
    if result.returncode == 0 and verdict["admitted"] and not reasons:
        return True, "rust_feed_admission_verified", []
    # Rust rejected a print Python was about to admit (or returned an
    # inconsistent verdict): disagreement is never a pass.
    return False, "rust_feed_admission_disagreement", reasons
