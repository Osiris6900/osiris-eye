"""#383 Compliance & surveillance — rule eval on caller events (report-only)."""
from typing import Dict
def review(events, cancel_ratio_threshold: float = 0.8, burst_window_s: float = 1.0) -> Dict:
    flags = []
    cancels = sum(1 for e in events if e.get("type") == "cancel")
    total = len(events) or 1
    if cancels / total > cancel_ratio_threshold:
        flags.append("high_cancel_ratio")
    times = sorted(e.get("ts", 0) for e in events)
    for a, b in zip(times, times[1:]):
        if b - a <= burst_window_s:
            flags.append("burst"); break
    return {"flags": sorted(set(flags)), "events": len(events),
            "determination": "review_required" if flags else "clear",
            "live_execution": False, "research_primitive": True}
