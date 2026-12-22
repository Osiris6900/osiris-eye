"""Fail-closed operator policy for feed provenance and quality admission.

The policy is an operator attestation, not proof that OSIRIS independently
verified a vendor contract, redistribution license, or reviewer identity.
"""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
from typing import Any, Mapping

DEFAULT_MAX_REVIEW_AGE_SECONDS = 30 * 24 * 60 * 60.0
MAX_REVIEW_FUTURE_SKEW_SECONDS = 60.0


class FeedAdmissionRejection(ValueError):
    """Raised when feed provenance, rights, coverage, or quality is insufficient."""


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 200:
        raise FeedAdmissionRejection("feed_" + field + "_required")
    return value.strip()


def _reviewed_at(value: Any) -> datetime:
    if not isinstance(value, str):
        raise FeedAdmissionRejection("feed_quality_reviewed_at_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FeedAdmissionRejection("feed_quality_reviewed_at_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FeedAdmissionRejection("feed_quality_reviewed_at_invalid")
    return parsed.astimezone(timezone.utc)


def admit_feed(
    *,
    provider: str,
    instrument: str,
    policy: Mapping[str, Any],
    now: datetime | None = None,
    max_review_age_seconds: float = DEFAULT_MAX_REVIEW_AGE_SECONDS,
) -> dict[str, Any]:
    """Return an auditable admission report or reject without admitting data."""
    provider = _text(provider, "provider")
    instrument = _text(instrument, "instrument")
    if not isinstance(policy, Mapping):
        raise FeedAdmissionRejection("feed_policy_required")
    if isinstance(max_review_age_seconds, bool) or not isinstance(
        max_review_age_seconds, (int, float)
    ) or not isfinite(max_review_age_seconds) or not 0 < max_review_age_seconds <= 366 * 24 * 60 * 60:
        raise FeedAdmissionRejection("feed_quality_review_age_bound_invalid")
    record = policy.get(provider)
    if not isinstance(record, Mapping):
        raise FeedAdmissionRejection("feed_provider_policy_missing")

    authorized_source = _text(record.get("authorized_source"), "authorized_source")
    entitlement_reference = _text(
        record.get("entitlement_reference"), "entitlement_reference"
    )
    if record.get("redistribution_rights") != "permitted":
        raise FeedAdmissionRejection("feed_redistribution_not_permitted")
    if record.get("availability_timestamps_required") is not True:
        raise FeedAdmissionRejection("feed_availability_timestamps_required")

    instruments = record.get("instruments")
    if (not isinstance(instruments, (list, tuple, set, frozenset))
            or not instruments or instrument not in instruments):
        raise FeedAdmissionRejection("feed_instrument_not_authorized")

    quality = record.get("quality_review")
    if not isinstance(quality, Mapping) or quality.get("status") != "passed":
        raise FeedAdmissionRejection("feed_quality_review_not_passed")
    reviewer = _text(quality.get("reviewer"), "quality_reviewer")
    reviewed_at = _reviewed_at(quality.get("reviewed_at"))
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise FeedAdmissionRejection("feed_admission_time_missing_timezone")
    current = current.astimezone(timezone.utc)
    review_age = (current - reviewed_at).total_seconds()
    if review_age > max_review_age_seconds:
        raise FeedAdmissionRejection("feed_quality_review_stale")
    if review_age < -MAX_REVIEW_FUTURE_SKEW_SECONDS:
        raise FeedAdmissionRejection("feed_quality_review_future_dated")

    return {
        "status": "admitted",
        "provider": provider,
        "instrument": instrument,
        "authorized_source": authorized_source,
        "entitlement_reference": entitlement_reference,
        "redistribution_rights": "permitted",
        "availability_timestamps": "event_time_and_available_at_required",
        "quality_review": {
            "status": "passed", "reviewer": reviewer,
            "reviewed_at": reviewed_at.isoformat(),
        },
        "verification_boundary": "operator_attestation_not_independent_verification",
    }


# ---------------------------------------------------------------------------
# Untrusted print admission (strict parsing/bounds/freshness/provenance).
#
# Python mirrors the Rust trust-boundary rules in
# crates/risk-kernel/src/feed_admission.rs exactly; when the Rust
# verifier is configured its vote is authoritative and any
# disagreement rejects. Keyless provenance is admitted only as
# licensed=false local paper/research data; a licensed/redistribution
# claim on a keyless print rejects the print, it is never relabelled.

import re as _re

from .feed_admission_rust import rust_feed_admission_status, rust_verify_feed_print

_MAX_PRINT_MAGNITUDE = 1e15
_MAX_FUTURE_SKEW_US = 60_000_000
_MAX_AGE_LIMIT_US = 86_400_000_000
_STRICT_FIELD = _re.compile(r"[A-Za-z0-9._:-]+\Z")


def _strict_field(value: Any, max_len: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= max_len
            and _STRICT_FIELD.match(value) is not None)


def _bounded_positive(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and isfinite(value) and 0 < value <= _MAX_PRINT_MAGNITUDE)


def _uint(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 2**64 - 1


def admit_untrusted_feed_print(
    *,
    provider: str,
    instrument: str,
    price: float,
    size: float | None = None,
    event_us: int,
    available_us: int,
    sequence: int,
    now_us: int,
    max_age_us: int,
    provenance: str = "keyless",
    licensed_claim: bool = False,
    redistribution_claim: bool = False,
    entitlement_ref: str | None = None,
) -> dict[str, Any]:
    """Admit one untrusted print or raise FeedAdmissionRejection.

    Timestamps are integer microseconds. The returned report always
    carries licensed=false for keyless provenance,
    license_verified=false (a licensed claim is an operator claim,
    not a verified contract), and redistribution/relay/live false.
    """
    reasons: list[str] = []
    if not _uint(max_age_us) or not 0 < max_age_us <= _MAX_AGE_LIMIT_US:
        reasons.append("feed_max_age_bound_invalid")
    if not _uint(now_us) or now_us == 0:
        reasons.append("feed_now_invalid")
    if not _strict_field(provider, 64):
        reasons.append("feed_provider_invalid")
    if not _strict_field(instrument, 128):
        reasons.append("feed_instrument_invalid")
    if not _bounded_positive(price):
        reasons.append("feed_price_invalid")
    if size is not None and not _bounded_positive(size):
        reasons.append("feed_size_invalid")
    if not _uint(sequence) or sequence == 0:
        reasons.append("feed_sequence_invalid")
    if not _uint(event_us) or not _uint(available_us) \
            or event_us == 0 or available_us == 0:
        reasons.append("feed_timestamp_invalid")
    elif _uint(now_us) and _uint(max_age_us):
        if available_us < event_us:
            reasons.append("feed_available_before_event")
        if event_us > now_us + _MAX_FUTURE_SKEW_US:
            reasons.append("feed_event_future_dated")
        if available_us > now_us + _MAX_FUTURE_SKEW_US:
            reasons.append("feed_available_future_dated")
        if now_us > available_us and now_us - available_us > max_age_us:
            reasons.append("feed_print_stale")
        if available_us >= event_us and available_us - event_us > max_age_us:
            reasons.append("feed_availability_lag_excessive")
    if provenance not in ("keyless", "licensed"):
        reasons.append("feed_provenance_invalid")
    elif provenance == "keyless":
        if licensed_claim is not False:
            reasons.append("keyless_licensed_claim_rejected")
        if redistribution_claim is not False:
            reasons.append("keyless_redistribution_claim_rejected")
        if entitlement_ref is not None:
            reasons.append("keyless_entitlement_claim_rejected")
    else:
        if licensed_claim is not True:
            reasons.append("feed_licensed_claim_missing")
        if not _strict_field(entitlement_ref, 200):
            reasons.append("feed_entitlement_ref_invalid")
    if reasons:
        raise FeedAdmissionRejection(reasons[0])

    payload = {
        "provider": provider, "instrument": instrument,
        "price": float(price), "size": None if size is None else float(size),
        "event_us": event_us, "available_us": available_us,
        "sequence": sequence, "now_us": now_us, "max_age_us": max_age_us,
        "provenance": provenance, "licensed_claim": licensed_claim,
        "redistribution_claim": redistribution_claim,
        "entitlement_ref": entitlement_ref,
    }
    ok, reason, rust_reasons = rust_verify_feed_print(payload)
    if not ok:
        detail = reason + (":" + ",".join(rust_reasons) if rust_reasons else "")
        raise FeedAdmissionRejection(detail)
    return {
        "status": "admitted",
        "provider": provider,
        "instrument": instrument,
        "provenance": provenance,
        "licensed": provenance == "licensed",
        "license_verified": False,
        "redistribution_authorized": False,
        "relay_to_peers_authorized": False,
        "live_trading_authorized": False,
        "rust_verification": reason,
        "rust_mode": rust_feed_admission_status()["mode"],
    }
