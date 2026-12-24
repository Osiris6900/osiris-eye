"""Validate point-in-time market observations before research admission.

Input JSON array fields: symbol, source, event_time, available_time,
received_time, price, and optional entitlement. All times ISO-8601 with zone.
This is a strict offline gate, not a vendor feed adapter.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import re

MAX_EVIDENCE_BYTES = 1_048_576
MAX_OBSERVATIONS = 100_000
# Canonical decimal only: no underscores, whitespace, sign, hex, or
# leading-zero padding that different parsers read differently.
_PRICE_RE = re.compile(r"(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?\Z")


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _load_evidence(path):
    with open(path, "rb") as handle:
        raw = handle.read(MAX_EVIDENCE_BYTES + 1)
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence file too large")
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def _price(value):
    """Finite positive price of credible magnitude, else None.

    Decimal("1e999999") is finite and positive yet non-canonical: any
    downstream fixed-point/quantize arithmetic on it blows up. Bound the
    adjusted exponent and digit count, and reject non-canonical strings.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    if isinstance(value, str) and not _PRICE_RE.match(value):
        return None
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 0:
        return None
    if not -12 <= price.adjusted() <= 12 or len(price.as_tuple().digits) > 30:
        return None
    return price

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must include timezone")
    return dt.astimezone(timezone.utc)

def validate(rows, max_delay_seconds=300):
    errors = []
    if not isinstance(rows, list) or not rows or len(rows) > MAX_OBSERVATIONS:
        return ["observations must be a non-empty array"]
    # NaN/inf would silently disable the stale-feed comparison below
    # (delay > NaN is False; delay > inf is False), so reject non-finite.
    if (not isinstance(max_delay_seconds, (int, float))
            or isinstance(max_delay_seconds, bool)
            or not _finite(max_delay_seconds)
            or max_delay_seconds < 0):
        return ["max_delay_seconds must be finite and nonnegative"]
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"{index}: observation must be an object")
            continue
        if not all(isinstance(row.get(k), str) and row[k].strip() for k in ("symbol", "source")):
            errors.append(f"{index}: symbol and source required")
        if row.get("entitlement") != "authorized":
            errors.append(f"{index}: explicit authorized entitlement required")
        try:
            event = timestamp(row.get("event_time"))
            available = timestamp(row.get("available_time"))
            received = timestamp(row.get("received_time"))
            if not event <= available <= received:
                errors.append(f"{index}: event <= available <= received violated")
            if (received - available).total_seconds() > max_delay_seconds:
                errors.append(f"{index}: stale feed")
        except (ValueError, TypeError, OverflowError) as exc:
            errors.append(f"{index}: invalid timestamp: {exc}")
        if _price(row.get("price")) is None:
            errors.append(f"{index}: price must be finite and positive")
    return errors

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("observations", type=Path)
    p.add_argument("--max-delay-seconds", type=int, default=300)
    a = p.parse_args()
    if a.max_delay_seconds < 0:
        p.error("max-delay-seconds must be nonnegative")
    try:
        failures = validate(_load_evidence(a.observations), a.max_delay_seconds)
    except (OSError, ValueError) as exc:
        failures = [f"unreadable observations: {exc}"]
    print(json.dumps({"passed": not failures, "errors": failures}))
    raise SystemExit(bool(failures))
