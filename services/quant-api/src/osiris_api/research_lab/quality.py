"""#377 Data quality engine — completeness, freshness, outliers, and
duplicate/conflicting observations with deterministic reject policy.

Non-finite or boolean "values" are incomplete data, not numbers; future
timestamps beyond the skew allowance are not fresh; records carrying an
explicit identity (``id``/``seq`` or symbol+source) that repeats are
duplicates, and repeats with a different value are conflicts. Both fail.
"""
import math
from datetime import datetime, timezone
from typing import Dict, Optional


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _identity(record: dict):
    if record.get("id") is not None:
        return ("id", str(record["id"]))
    if record.get("seq") is not None:
        return ("seq", str(record.get("source", "")), str(record["seq"]))
    symbol = record.get("symbol") or record.get("instrument")
    if symbol and record.get("source") and record.get("event_time"):
        return ("obs", str(symbol), str(record["source"]),
                str(record["event_time"]))
    return None


def score(records, as_of: str, max_age_seconds: float = 300.0,
          z: float = 4.0, max_future_skew_seconds: float = 60.0,
          require_provenance: bool = False) -> Dict:
    def fail(reason):
        return {"pass": False, "reason": reason, "live_execution": False,
                "live_trading_authorized": False}

    if not isinstance(records, (list, tuple)) or not records:
        return fail("empty")
    ref = _parse_time(as_of)
    if ref is None:
        return fail("invalid_as_of")
    for param in (max_age_seconds, z, max_future_skew_seconds):
        if isinstance(param, bool) or not isinstance(param, (int, float)) \
                or not math.isfinite(param):
            return fail("invalid_parameters")
    if max_age_seconds < 0 or z <= 0 or max_future_skew_seconds < 0:
        return fail("invalid_parameters")

    vals, fresh, stale, future, invalid = [], 0, 0, 0, 0
    duplicates, conflicts, missing_provenance = 0, 0, 0
    seen = {}
    for record in records:
        if not isinstance(record, dict):
            invalid += 1
            continue
        value = record.get("value")
        numeric = isinstance(value, (int, float)) \
            and not isinstance(value, bool) and math.isfinite(value)
        if numeric:
            vals.append(float(value))
        else:
            invalid += 1
        if not record.get("source"):
            missing_provenance += 1
        identity = _identity(record)
        if identity is not None:
            if identity in seen:
                duplicates += 1
                if seen[identity] != value:
                    conflicts += 1
            else:
                seen[identity] = value
        parsed = _parse_time(record.get("event_time"))
        if parsed is None:
            invalid += 1
            continue
        age = (ref - parsed).total_seconds()
        if age < -max_future_skew_seconds:
            future += 1
        elif age <= max_age_seconds:
            fresh += 1
        else:
            stale += 1

    mean = sum(vals) / len(vals) if vals else 0.0
    var = sum((v - mean) ** 2 for v in vals) / len(vals) if vals else 0.0
    std = var ** 0.5
    outliers = sum(1 for v in vals if std > 0 and abs(v - mean) / std > z)
    total = len(records)
    completeness = len(vals) / total
    freshness = fresh / total
    ok = completeness >= 0.95 and freshness >= 0.95 and outliers == 0 \
        and duplicates == 0 and conflicts == 0 and future == 0 \
        and (not require_provenance or missing_provenance == 0)
    return {"pass": ok, "completeness": round(completeness, 3),
            "freshness": round(freshness, 3), "outliers": outliers,
            "stale": stale, "future": future, "invalid": invalid,
            "duplicates": duplicates, "conflicts": conflicts,
            "missing_provenance": missing_provenance,
            "records": total, "live_execution": False,
            "live_trading_authorized": False}
