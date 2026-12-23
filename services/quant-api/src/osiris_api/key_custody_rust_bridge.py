"""Digest-pinned Rust key-custody bridge (paper-only).

Private keys and TOTP seeds live only in owner-only (``0600``) files
read by the Rust ``key-custody`` binary (``crates/risk-kernel``).
Python passes a *path* via the child environment, never secret bytes,
and on wired paths performs no private-key / TOTP-seed read itself.

- ``OSIRIS_RUST_KEY_CUSTODY_BIN`` + ``OSIRIS_RUST_KEY_CUSTODY_SHA256``:
  the binary is digest-pinned before every invocation.
- ``OSIRIS_RUST_KEY_CUSTODY_REQUIRED=1``: fail closed when the binary
  is not configured instead of silently using the legacy Python path.
- ``OSIRIS_TOTP_SECRET_DIR``: per-actor seed files ``<actor>.totp``
  in this directory (0600, enforced by Rust). When set together with
  the binary, ``IdentityService.verify`` delegates TOTP verification
  to Rust and never opens the sealed seed in Python.
- Per-actor Ed25519 attestation augments the shared-HMAC gate
  (:mod:`osiris_api.attestation_rust_bridge`): signers hold their own
  key in Rust custody, verifiers hold only the public-key registry
  (with revocation), and verifier != signer is enforced in Rust. The
  HMAC path is unchanged and stays fail-closed during migration.
  Cross-process replay: the caller must claim a verified signature in
  its durable single-use registry before accepting evidence.

Honest limit: internal implementation only; independent
cryptographic review (gate T06) is still pending and not claimed.
A valid verdict never authorizes live trading.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_KEY_CUSTODY_BIN"
SHA_ENV = "OSIRIS_RUST_KEY_CUSTODY_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_KEY_CUSTODY_REQUIRED"
TOTP_DIR_ENV = "OSIRIS_TOTP_SECRET_DIR"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,127}\Z")
_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
_HEX128 = re.compile(r"^[0-9a-f]{128}\Z")
_ROLES = ("observation", "license", "model_approval", "risk_approval")


def rust_key_custody_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "totp_dir_configured": bool(os.getenv(TOTP_DIR_ENV, "").strip()),
        "mode": "rust_custody" if configured else "python_only",
        "independent_crypto_review": "pending_t06",
        "live_trading_authorized": False,
    }


def _clean_field(value) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if any(ord(c) < 32 or ord(c) == 127 or c == "|" for c in value):
        return None
    return value


def _run(payload: bytes, env_extra: dict) -> dict | None:
    """Invoke the digest-pinned binary; None on any unavailability."""
    status = rust_key_custody_status()
    if not status["configured"]:
        return None
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return None
        result = subprocess.run(
            [str(binary)], input=payload, capture_output=True,
            timeout=_TIMEOUT_SECONDS, check=False, env=dict(env_extra),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2, 3):
        return None
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return None
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.key-custody.v1"
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or not isinstance(verdict.get("reasons"), list)
            or len(verdict["reasons"]) > 16
            or any(not isinstance(r, str) or not _REASON_PATTERN.match(r)
                   for r in verdict["reasons"])):
        return None
    verdict["_returncode"] = result.returncode
    return verdict


def rust_totp_configured() -> bool:
    status = rust_key_custody_status()
    return status["configured"] and status["totp_dir_configured"]


def rust_totp_verify(actor: str, code: str, now_secs: float,
                     last_counter: int) -> tuple[bool, str, int | None]:
    """Verify a TOTP code in Rust custody.

    Returns ``(ok, reason, matched_counter)``. ``ok`` is True only on
    an agreeing Rust verdict. When unconfigured and not required the
    caller may use the legacy Python path (reason
    ``rust_key_custody_not_configured``); when required, or when the
    binary is configured but unavailable/disagreeing, this rejects.
    Python never reads the seed file: only its path is passed.
    """
    status = rust_key_custody_status()
    if not rust_totp_configured():
        if status["required"]:
            return False, "rust_key_custody_unavailable", None
        return False, "rust_key_custody_not_configured", None
    actor_field = _clean_field(actor)
    if (actor_field is None or "/" in actor or "\\" in actor
            or actor in (".", "..")
            or not isinstance(code, str) or len(code) != 6
            or not code.isascii() or not code.isdigit()
            or type(last_counter) is not int):
        return False, "invalid_or_replayed_totp", None
    secret_path = Path(os.environ[TOTP_DIR_ENV]) / f"{actor}.totp"
    payload = (
        f"osiris.key-custody.v1\ttotp-verify\t{int(now_secs)}"
        f"\t{last_counter}\t{code}\n"
    ).encode("utf-8")
    verdict = _run(payload, {"OSIRIS_TOTP_SECRET_FILE": str(secret_path)})
    if verdict is None or verdict["_returncode"] == 3:
        return False, "rust_key_custody_unavailable", None
    matched = verdict.get("matched_counter")
    if (verdict["_returncode"] == 0 and verdict["verified"]
            and not verdict["reasons"] and type(matched) is int
            and matched > last_counter):
        return True, "rust_totp_verified", matched
    if verdict["_returncode"] == 2 and not verdict["verified"]:
        return False, "invalid_or_replayed_totp", None
    # Inconsistent verdict (e.g. verified but counter not advancing):
    # disagreement with replay state is a boundary failure.
    return False, "rust_key_custody_disagreement", None


def rust_ed25519_sign(key_file: str, *, role: str, actor: str,
                      subject: str, artifact_sha256: str,
                      issued_us: int, expires_us: int,
                      nonce: str) -> tuple[bool, str, dict]:
    """Sign an attestation with the actor's Rust-custody key.

    ``key_file`` is a path to a 0600 seed file; Python never reads it.
    Returns ``(ok, reason, {"public_key_hex", "signature_hex"})``.
    """
    fields = [_clean_field(v) for v in (role, actor, subject, nonce)]
    if (role not in _ROLES or None in fields
            or not isinstance(artifact_sha256, str)
            or not _HEX64.match(artifact_sha256)
            or type(issued_us) is not int or type(expires_us) is not int
            or not isinstance(key_file, str) or not key_file):
        return False, "custody_input_malformed", {}
    payload = "\t".join([
        "osiris.key-custody.v1", "ed25519-sign", role, actor, subject,
        artifact_sha256, str(issued_us), str(expires_us), nonce,
    ]).encode("utf-8") + b"\n"
    verdict = _run(payload, {"OSIRIS_ACTOR_KEY_FILE": key_file})
    if verdict is None or verdict["_returncode"] != 0 or not verdict["verified"]:
        return False, "rust_key_custody_unavailable", {}
    public_key = verdict.get("public_key_hex")
    signature = verdict.get("signature_hex")
    if (not isinstance(public_key, str) or not _HEX64.match(public_key)
            or not isinstance(signature, str) or not _HEX128.match(signature)):
        return False, "rust_key_custody_disagreement", {}
    return True, "rust_ed25519_signed", {
        "public_key_hex": public_key, "signature_hex": signature}


def rust_ed25519_verify(*, registry: list, verifier_actor: str,
                        expected_role: str, expected_subject: str,
                        attestation: dict, now_us: int,
                        ) -> tuple[bool, str, list]:
    """Verify per-actor Ed25519 evidence in Rust (verifier != signer).

    ``registry`` entries: ``{"actor", "public_key_hex", "roles",
    "revoked"}`` (public data only). Returns ``(ok, reason, reasons)``;
    ok only on an agreeing Rust verdict. The caller must still claim
    the signature in its durable single-use registry (cross-process
    replay) before accepting the evidence.
    """
    status = rust_key_custody_status()
    if not status["configured"]:
        if status["required"]:
            return False, "rust_key_custody_unavailable", []
        return False, "rust_key_custody_not_configured", []
    try:
        lines = ["\t".join([
            "osiris.key-custody.v1", "ed25519-verify", str(int(now_us)),
            verifier_actor, expected_role, expected_subject])]
        for entry in registry:
            roles = entry["roles"]
            if (not isinstance(roles, (list, tuple)) or not roles
                    or any(r not in _ROLES for r in roles)
                    or not _HEX64.match(entry["public_key_hex"])):
                return False, "custody_input_malformed", []
            lines.append("\t".join([
                "actor", entry["actor"], entry["public_key_hex"],
                "1" if entry.get("revoked") else "0", ",".join(roles)]))
        lines.append("\t".join([
            "attestation", attestation["role"], attestation["actor"],
            attestation["subject"], attestation["artifact_sha256"],
            str(int(attestation["issued_us"])),
            str(int(attestation["expires_us"])), attestation["nonce"],
            attestation["signature_hex"]]))
    except (KeyError, TypeError, ValueError):
        return False, "custody_input_malformed", []
    if expected_role not in _ROLES or any(
            _clean_field(field) is None
            for line in lines for field in line.split("\t")[1:]
            if field not in ("0", "1")):
        return False, "custody_input_malformed", []
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    verdict = _run(payload, {})
    if verdict is None or verdict["_returncode"] == 3:
        return False, "rust_key_custody_unavailable", []
    if verdict["_returncode"] == 0 and verdict["verified"] and not verdict["reasons"]:
        return True, "rust_ed25519_verified", []
    if verdict["_returncode"] == 2 and not verdict["verified"] and verdict["reasons"]:
        return False, "rust_ed25519_rejected", verdict["reasons"]
    return False, "rust_key_custody_disagreement", verdict["reasons"]


AUDIT_CHECKPOINT_KEY_FILE_ENV = "OSIRIS_AUDIT_CHECKPOINT_KEY_FILE"


def rust_sign_audit_checkpoint(*, signer_id: str, anchor_id: str,
                               sequence: int, event_count: int,
                               head_hash: str, prev_checkpoint_hash: str,
                               anchored_us: int) -> tuple[bool, str, dict]:
    """Sign an Ed25519 (v2) audit checkpoint in Rust custody.

    The seed file path comes from ``OSIRIS_AUDIT_CHECKPOINT_KEY_FILE``
    (a 0600 file only the Rust binary reads); Python never reads key
    bytes and there is no Python/HMAC fallback — unconfigured custody
    fails closed. Returns ``(ok, reason, {public_key_hex,
    signature_hex, checkpoint_hash})``.
    """
    key_file = os.getenv(AUDIT_CHECKPOINT_KEY_FILE_ENV, "").strip()
    fields = [_clean_field(v) for v in (signer_id, anchor_id)]
    if (None in fields or not key_file
            or not isinstance(head_hash, str)
            or not _HEX64.match(head_hash)
            or not isinstance(prev_checkpoint_hash, str)
            or not _HEX64.match(prev_checkpoint_hash)
            or type(sequence) is not int or type(event_count) is not int
            or type(anchored_us) is not int):
        return False, "custody_input_malformed", {}
    payload = "\t".join([
        "osiris.key-custody.v1", "audit-checkpoint-sign", signer_id,
        anchor_id, str(sequence), str(event_count), head_hash,
        prev_checkpoint_hash, str(anchored_us),
    ]).encode("utf-8") + b"\n"
    verdict = _run(payload, {AUDIT_CHECKPOINT_KEY_FILE_ENV: key_file})
    if verdict is None or verdict["_returncode"] != 0 or not verdict["verified"]:
        return False, "rust_key_custody_unavailable", {}
    public_key = verdict.get("public_key_hex")
    signature = verdict.get("signature_hex")
    checkpoint_hash = verdict.get("checkpoint_hash")
    if (not isinstance(public_key, str) or not _HEX64.match(public_key)
            or not isinstance(signature, str) or not _HEX128.match(signature)
            or not isinstance(checkpoint_hash, str)
            or not _HEX64.match(checkpoint_hash)):
        return False, "rust_key_custody_disagreement", {}
    return True, "rust_audit_checkpoint_signed", {
        "public_key_hex": public_key, "signature_hex": signature,
        "checkpoint_hash": checkpoint_hash}
