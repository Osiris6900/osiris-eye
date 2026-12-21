"""#383 Compliance & surveillance — rule eval on caller events.

Report-only: a flag means "review required", never an automated legal
determination, and empty/invalid evidence is never reported as clear.
Jurisdiction-aware review itself remains a human/legal gate.
"""
import math
from typing import Dict

KNOWN_JURISDICTIONS = frozenset({"IN", "US", "EU", "UK"})


def review(events, cancel_ratio_threshold: float = 0.8,
           burst_window_s: float = 1.0, burst_min_events: int = 5,
           jurisdiction=None) -> Dict:
    def result(flags, count):
        flags = sorted(set(flags))
        return {"flags": flags, "events": count,
                "determination": "review_required" if flags else "clear",
                "live_execution": False, "research_primitive": True,
                "live_trading_authorized": False}

    if not isinstance(events, (list, tuple)) or not events:
        return result(["insufficient_evidence"], 0)
    for param in (cancel_ratio_threshold, burst_window_s):
        if isinstance(param, bool) or not isinstance(param, (int, float)) \
                or not math.isfinite(param):
            return result(["invalid_input"], len(events))
    if not 0.0 <= cancel_ratio_threshold <= 1.0 or burst_window_s < 0 \
            or isinstance(burst_min_events, bool) \
            or not isinstance(burst_min_events, int) \
            or burst_min_events < 2:
        return result(["invalid_input"], len(events))

    flags = []
    if jurisdiction is not None and (
            not isinstance(jurisdiction, str)
            or jurisdiction not in KNOWN_JURISDICTIONS):
        flags.append("unknown_jurisdiction")
    cancels, times = 0, []
    for event in events:
        if not isinstance(event, dict):
            flags.append("invalid_event")
            continue
        if event.get("type") not in ("order", "submit", "cancel", "fill",
                                      "amend", "reject"):
            # Unrecognised activity is not evidence of a clean book.
            flags.append("unknown_event_type")
        if event.get("type") == "cancel":
            cancels += 1
        ts = event.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) \
                or not math.isfinite(ts):
            flags.append("invalid_timestamp")
        else:
            times.append(float(ts))
    if cancels / len(events) > cancel_ratio_threshold:
        flags.append("high_cancel_ratio")
    times.sort()
    # Burst = burst_min_events inside one window, not any adjacent pair.
    for i in range(len(times) - burst_min_events + 1):
        if times[i + burst_min_events - 1] - times[i] <= burst_window_s:
            flags.append("burst")
            break
    return result(flags, len(events))
