"""Rust trust-boundary vote for audit checkpoints and promotion approvals.

Mirrors ``attestation_rust_bridge``: when ``OSIRIS_P1_RUST_BIN`` +
``OSIRIS_P1_RUST_SHA256`` pin the ``p1-trust-verify`` binary, Rust
re-verifies the signed record (signature, chain link / hash binding,
separation of duties, expiry) and any disagreement or unavailable
verdict fails closed. ``OSIRIS_P1_RUST_REQUIRED=1`` fails closed when
unconfigured. Neither set: legacy Python-only, reported honestly as
``python_only`` -- never claimed as Rust-verified.

Promotion stages are labelled non-live only (``shadow``/``canary``/
``rollback`` hooks); there is no live stage and a valid verdict never
authorizes live deployment or live trading. The secret travels via the
child environment, never argv; payloads are strict tab-separated and
output is size-capped and shape-checked.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BIN_ENV = "OSIRIS_P1_RUST_BIN"
SHA_ENV = "OSIRIS_P1_RUST_SHA256"
REQUIRED_ENV = "OSIRIS_P1_RUST_REQUIRED"
SECRET_ENV = "OSIRIS_P1_TRUST_SECRET"
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_REASON_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,127}\Z")
PROMOTION_STAGES = ("shadow", "canary", "rollback")
MAX_PROMOTION_LIFETIME_US = 7 * 24 * 3600 * 1_000_000


def p1_rust_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_deployment_authorized": False,
        "live_trading_authorized": False,
    }


def _clean(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


VERIFYING_KEY_ENV = "OSIRIS_AUDIT_CHECKPOINT_VERIFYING_KEY_HEX"
SIGNER_ID_ENV = "OSIRIS_AUDIT_CHECKPOINT_SIGNER_ID"
_HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
_HEX128 = re.compile(r"^[0-9a-f]{128}\Z")


def _run(mode: str, now_us: int, line: str, *,
         env_extra: dict | None = None,
         require_rust: bool = False) -> dict:
    """Invoke the pinned Rust verifier; fail closed on any anomaly."""
    status = p1_rust_status()
    if not status["configured"]:
        if status["required"] or require_rust:
            return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                    "mode": "rust_required_unconfigured"}
        return {"ok": True, "reason": "rust_p1_not_configured",
                "mode": "python_only"}
    payload = f"osiris.p1-trust-verify.v1\t{mode}\t{now_us}\n{line}\n"
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                    "mode": "rust_and_python"}
        child_env = {SECRET_ENV: os.getenv(SECRET_ENV, "")}
        if env_extra:
            child_env.update(env_extra)
        result = subprocess.run(
            [str(binary)], input=payload.encode("utf-8"),
            capture_output=True, timeout=_TIMEOUT_SECONDS, check=False,
            env=child_env,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                "mode": "rust_and_python"}
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode not in (0, 2):
        return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                "mode": "rust_and_python"}
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                "mode": "rust_and_python"}
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != "osiris.p1-trust-verify.v1"
            or verdict.get("live_trading_authorized") is not False
            or verdict.get("live_deployment_authorized") is not False
            or type(verdict.get("verified")) is not bool
            or not isinstance(verdict.get("reason"), str)
            or not _REASON_PATTERN.match(verdict["reason"])):
        return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                "mode": "rust_and_python"}
    if result.returncode == 0 and verdict["verified"]:
        return {"ok": True, "reason": "rust_p1_verified",
                "mode": "rust_and_python", "stage": verdict.get("stage")}
    # Rust rejected a record Python was about to accept: disagreement is
    # a boundary failure, never a pass. Surface Rust's reason code.
    return {"ok": False, "reason": verdict["reason"],
            "mode": "rust_and_python"}


def rust_verify_checkpoint(cp: dict, expected_prev_hash: str,
                           prev_sequence: int, now_us: int) -> dict:
    fields = [_clean(cp.get(k)) for k in
              ("anchor_id", "head_hash", "prev_checkpoint_hash", "signature")]
    if None in fields or _clean(expected_prev_hash) is None:
        return {"ok": False, "reason": "rust_p1_verifier_unavailable",
                "mode": "rust_and_python"}
    line = "\t".join([
        "checkpoint", fields[0], str(int(cp["sequence"])),
        str(int(cp["event_count"])), fields[1], fields[2],
        str(int(cp["anchored_us"])), fields[3],
        expected_prev_hash, str(int(prev_sequence)),
    ])
    return _run("audit-checkpoint", now_us, line)


def rust_verify_checkpoint_ed25519(cp: dict, expected_prev_hash: str,
                                   prev_sequence: int, now_us: int) -> dict:
    """Ed25519 (v2) checkpoint verdict; Rust is the only verifier.

    There is deliberately no Python-only fallback for v2: Python holds
    no private key and does not re-implement Ed25519 verification, so
    an unconfigured Rust verifier fails closed. The pinned public key
    and expected signer id travel via the child environment from
    operator configuration, never from the checkpoint record.
    """
    fields = [_clean(cp.get(k)) for k in
              ("anchor_id", "signer_id", "head_hash",
               "prev_checkpoint_hash", "signature")]
    if None in fields or _clean(expected_prev_hash) is None \
            or not _HEX128.match(fields[4]):
        return {"ok": False, "reason": "audit_checkpoint_malformed",
                "mode": "rust_and_python"}
    verifying_key = os.getenv(VERIFYING_KEY_ENV, "").strip().lower()
    expected_signer = os.getenv(SIGNER_ID_ENV, "").strip()
    if not _HEX64.match(verifying_key) or _clean(expected_signer) is None:
        return {"ok": False, "reason": "trust_not_configured",
                "mode": "rust_and_python"}
    line = "\t".join([
        "checkpoint", fields[0], fields[1], str(int(cp["sequence"])),
        str(int(cp["event_count"])), fields[2], fields[3],
        str(int(cp["anchored_us"])), fields[4],
        expected_prev_hash, str(int(prev_sequence)),
    ])
    return _run("audit-checkpoint-ed25519", now_us, line,
                env_extra={VERIFYING_KEY_ENV: verifying_key,
                           SIGNER_ID_ENV: expected_signer},
                require_rust=True)


def promotion_message(ap: dict) -> str:
    return (
        "osiris.promotion-approval.v1|{model_id}|{artifact_sha256}"
        "|{author}|{reviewer}|{stage}|{issued_us}|{expires_us}"
    ).format(**ap)


def sign_promotion_approval(approval: dict, *, secret: str | None = None) -> dict:
    """Sign a promotion approval record (reviewer signs; see verify)."""
    value = os.getenv(SECRET_ENV, "") if secret is None else secret
    if not isinstance(value, str) or len(value) < 16:
        raise ValueError("trust_not_configured")
    signed = dict(approval)
    signed["signature"] = hmac.new(
        value.encode("utf-8"),
        promotion_message(signed).encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    signed["live_deployment_authorized"] = False
    signed["live_trading_authorized"] = False
    return signed


def verify_promotion_approval(ap: dict, *, expected_artifact_sha256: str,
                              now_us: int | None = None,
                              secret: str | None = None) -> dict:
    """Fail-closed promotion verification; Rust vote when configured.

    Independent reviewer != author, expiry/lifetime, and hash binding to
    the exact artifact are checked in Python and re-verified in Rust.
    Only shadow/canary/rollback stages exist; no live deployment.
    """
    value = os.getenv(SECRET_ENV, "") if secret is None else secret
    if not isinstance(value, str) or len(value) < 16:
        raise ValueError("trust_not_configured")
    if not isinstance(ap, dict) or ap.get("stage") not in PROMOTION_STAGES:
        raise ValueError("promotion_stage_not_allowed")
    for field, limit in (("model_id", 128), ("author", 128), ("reviewer", 128)):
        v = ap.get(field)
        if (not isinstance(v, str) or not 1 <= len(v) <= limit
                or v != v.strip() or "|" in v
                or any(ord(c) < 32 or ord(c) == 127 for c in v)):
            raise ValueError("promotion_approval_malformed")
    def hex64(v: Any) -> bool:
        return (isinstance(v, str) and len(v) == 64
                and all(c in "0123456789abcdef" for c in v))
    if not hex64(ap.get("artifact_sha256")) or not hex64(expected_artifact_sha256) \
            or not hex64(ap.get("signature")) \
            or type(ap.get("issued_us")) is not int \
            or type(ap.get("expires_us")) is not int:
        raise ValueError("promotion_approval_malformed")
    expected_sig = hmac.new(
        value.encode("utf-8"),
        promotion_message(ap).encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_sig, ap["signature"]):
        raise ValueError("promotion_signature_invalid")
    # Signature valid: fields may now be believed.
    if ap["author"].casefold() == ap["reviewer"].casefold():
        raise ValueError("promotion_self_approval_refused")
    if not hmac.compare_digest(ap["artifact_sha256"], expected_artifact_sha256):
        raise ValueError("promotion_artifact_hash_mismatch")
    if ap["expires_us"] <= ap["issued_us"] or \
            ap["expires_us"] - ap["issued_us"] > MAX_PROMOTION_LIFETIME_US:
        raise ValueError("promotion_lifetime_invalid")
    now = now_us if now_us is not None else int(
        datetime.now(timezone.utc).timestamp() * 1_000_000)
    if ap["issued_us"] > now + 5_000_000:
        raise ValueError("promotion_issued_in_future")
    if now >= ap["expires_us"]:
        raise ValueError("promotion_approval_expired")
    fields = [_clean(ap[k]) for k in
              ("model_id", "artifact_sha256", "author", "reviewer", "signature")]
    line = "\t".join([
        "promotion", fields[0], fields[1], fields[2], fields[3],
        ap["stage"], str(ap["issued_us"]), str(ap["expires_us"]),
        fields[4], expected_artifact_sha256,
    ])
    rust = _run("promotion", now, line)
    if not rust["ok"]:
        raise ValueError(rust["reason"])
    return {
        "status": "verified",
        "model_id": ap["model_id"],
        "stage": ap["stage"],
        "reviewer": ap["reviewer"],
        "verification_mode": rust["mode"],
        "live_deployment_authorized": False,
        "live_trading_authorized": False,
    }
