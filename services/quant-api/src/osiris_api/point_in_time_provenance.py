"""Fail-closed point-in-time admission for macro and news records.

The caller supplies the record. This module does not fetch a source, does not
invent a missing value, and does not treat an operator label as a licence.
``t09_accepted`` and ``t10_accepted`` stay false. A synthetic flag cannot be
admitted. Live orders stay disabled.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.parse import urlsplit


class ProvenanceRejected(ValueError):
    """Record cannot be used as a point-in-time macro or news observation."""


_ENVELOPE = frozenset({
    "kind",
    "source",
    "subject",
    "event_time",
    "available_at",
    "entitlement_reference",
    "redistribution_rights",
    "payload",
    "payload_sha256",
})


def payload_sha256(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(payload)).hexdigest()


def admit_point_in_time_record(record: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """Return an admitted copy, or reject the record with no partial result."""
    if not isinstance(record, Mapping) or set(record) != _ENVELOPE:
        raise ProvenanceRejected("invalid_provenance_shape")
    kind = record["kind"]
    if kind not in {"macro", "news"}:
        raise ProvenanceRejected("invalid_provenance_kind")
    source = _label(record["source"], "source")
    subject = _label(record["subject"], "subject")
    if record["redistribution_rights"] != "permitted":
        raise ProvenanceRejected("feed_redistribution_not_permitted")
    reference = _label(record["entitlement_reference"], "entitlement_reference")
    event = _instant(record["event_time"], "event_time")
    available = _instant(record["available_at"], "available_at")
    clock = _instant_value(now, "now")
    if event > available or available > clock:
        raise ProvenanceRejected("point_in_time_order_violated")
    payload = record["payload"]
    if not isinstance(payload, dict):
        raise ProvenanceRejected("invalid_payload")
    _check_payload(kind, payload)
    digest = record["payload_sha256"]
    if not isinstance(digest, str) or digest != payload_sha256(payload):
        raise ProvenanceRejected("payload_digest_mismatch")
    payload = json.loads(_canonical(payload))
    admitted = {
        "kind": kind,
        "source": source,
        "subject": subject,
        "event_time": event.isoformat(),
        "available_at": available.isoformat(),
        "entitlement_reference": reference,
        "redistribution_rights": "permitted",
        "payload": payload,
        "payload_sha256": digest,
        "vendor_rights_verified": False,
        "t09_accepted": False,
        "t10_accepted": False,
        "release_evidence": False,
        "synthesized": False,
        "live_orders_enabled": False,
    }
    admitted["record_sha256"] = hashlib.sha256(_canonical({
        key: value for key, value in admitted.items() if key != "record_sha256"
    })).hexdigest()
    return admitted


def admit_point_in_time_batch(records: object, *, now: datetime) -> dict[str, Any]:
    """Admit every record or admit none. An empty batch is refused."""
    if not isinstance(records, list) or not records:
        raise ProvenanceRejected("records_required")
    admitted = [admit_point_in_time_record(record, now=now) for record in records]
    return {
        "count": len(admitted),
        "records": admitted,
        "vendor_rights_verified": False,
        "t09_accepted": False,
        "t10_accepted": False,
        "release_evidence": False,
        "live_orders_enabled": False,
    }


def _check_payload(kind: str, payload: dict[str, Any]) -> None:
    if kind == "macro":
        if set(payload) not in (
            {"series_id", "value"},
            {"series_id", "value", "value_status"},
        ):
            raise ProvenanceRejected("invalid_macro_payload")
        _label(payload.get("series_id"), "series_id")
        status = payload.get("value_status")
        if status == "unavailable":
            if payload.get("value") is not None:
                raise ProvenanceRejected("unavailable_macro_value_must_be_null")
            return
        if "value_status" in payload:
            raise ProvenanceRejected("invalid_macro_value_status")
        value = payload.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ProvenanceRejected("invalid_macro_value")
        return
    if set(payload) != {"title", "url"}:
        raise ProvenanceRejected("invalid_news_payload")
    _label(payload.get("title"), "title", limit=500)
    url = payload.get("url")
    if not isinstance(url, str) or len(url) > 2048:
        raise ProvenanceRejected("https_news_link_required")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.port not in {None, 443}
    ):
        raise ProvenanceRejected("https_news_link_required")


def _label(value: object, field: str, *, limit: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise ProvenanceRejected(f"invalid_{field}")
    if any(char in value for char in "\r\n"):
        raise ProvenanceRejected(f"invalid_{field}")
    return value.strip()


def _instant(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise ProvenanceRejected(f"invalid_{field}")
    return _instant_value(_parse(value, field), field)


def _instant_value(value: object, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ProvenanceRejected(f"invalid_{field}")
    return value.astimezone(timezone.utc)


def _parse(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProvenanceRejected(f"invalid_{field}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ProvenanceRejected(f"invalid_{field}")
    return parsed


def _canonical(payload: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            payload, allow_nan=False, sort_keys=True, separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError) as exc:
        raise ProvenanceRejected("payload_not_canonical") from exc
