"""#378 Time sync + event ordering — fail-closed on drift or bad input.

Ordering is judged on parsed timestamps (and on ``seq`` when present),
never on raw string comparison: a missing or unparseable ``event_time``
is a violation, not a value that happens to sort first.
"""
import math
from datetime import datetime, timezone
from typing import Dict, Optional


def _finite_number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        return None
    return value if math.isfinite(value) else None


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:  # naive timestamps have no known offset
        return None
    return parsed.astimezone(timezone.utc)


def evaluate(offset_ms: float, max_offset_ms: float = 250.0) -> Dict:
    offset, limit = _finite_number(offset_ms), _finite_number(max_offset_ms)
    if offset is None or limit is None or not 0 < limit <= 60_000:
        return {"status": "degraded", "offset_ms": offset_ms,
                "orders_fail_closed": True, "reason": "invalid_input",
                "live_trading_authorized": False}
    healthy = abs(offset) <= limit
    return {"status": "healthy" if healthy else "degraded",
            "offset_ms": offset, "max_offset_ms": limit,
            "orders_fail_closed": not healthy,
            "reason": "within_tolerance" if healthy else "drift_exceeded",
            "live_trading_authorized": False}


def sequence_check(events) -> Dict:
    """Monotonic event sequencing: timestamps non-decreasing, ``seq``
    (when supplied on any event) strictly increasing on every event."""
    def fail(reason):
        return {"ordered": False, "reason": reason, "events": 0,
                "orders_fail_closed": True,
                "live_trading_authorized": False}

    if not isinstance(events, (list, tuple)) or not events \
            or len(events) > 100_000:
        return fail("empty_or_invalid")
    times, seqs = [], []
    for event in events:
        if not isinstance(event, dict):
            return fail("invalid_event")
        parsed = _parse_time(event.get("event_time"))
        if parsed is None:
            return fail("invalid_event_time")
        times.append(parsed)
        seqs.append(event.get("seq"))
    if any(b < a for a, b in zip(times, times[1:])):
        return {**fail("timestamp_regression"), "events": len(events)}
    ids = [event.get("event_id") for event in events]
    if any(event_id is not None for event_id in ids):
        if any(not isinstance(i, str) or not i.strip() or len(i) > 128
               or i != i.strip()
               or any(ord(c) < 32 or ord(c) == 127 for c in i)
               for i in ids):
            return {**fail("invalid_event_id"), "events": len(events)}
        if len(set(ids)) != len(ids):
            return {**fail("duplicate_event_id"), "events": len(events)}
    if any(seq is not None for seq in seqs):
        if any(isinstance(s, bool) or not isinstance(s, int) or s < 1
               or s > 2**63 - 1 for s in seqs):
            # seq persists in signed-64 stores downstream; an unbounded
            # seq accepted here crashes/overflows that write later.
            return {**fail("invalid_seq"), "events": len(events)}
        if any(b <= a for a, b in zip(seqs, seqs[1:])):
            return {**fail("seq_regression_or_duplicate"),
                    "events": len(events)}
        if any(b != a + 1 for a, b in zip(seqs, seqs[1:])):
            return {**fail("seq_gap"), "events": len(events)}
    return {"ordered": True, "reason": "ok", "events": len(events),
            "orders_fail_closed": False, "live_trading_authorized": False}


def ordered(events) -> bool:
    return sequence_check(events)["ordered"]


def skew_gate(event_time: str, received_time: str,
              max_skew_ms: float = 1000.0) -> Dict:
    """Reject events stamped implausibly far from when they were received."""
    event, received = _parse_time(event_time), _parse_time(received_time)
    limit = _finite_number(max_skew_ms)
    if event is None or received is None or limit is None or not 0 <= limit <= 300_000:
        return {"accepted": False, "reason": "invalid_input",
                "orders_fail_closed": True,
                "live_trading_authorized": False}
    skew_ms = (received - event).total_seconds() * 1000.0
    accepted = abs(skew_ms) <= limit
    return {"accepted": accepted, "skew_ms": skew_ms,
            "reason": "within_tolerance" if accepted else "skew_exceeded",
            "orders_fail_closed": not accepted,
            "live_trading_authorized": False}
