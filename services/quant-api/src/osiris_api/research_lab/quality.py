"""#377 Data quality engine — completeness + freshness + outliers."""
from typing import Dict
from datetime import datetime, timezone
from typing import Dict
def score(records, as_of: str, max_age_seconds: float = 300.0, z: float = 4.0) -> Dict:
    if not records: return {"pass": False, "reason": "empty"}
    ref = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
    vals = [r.get("value") for r in records if isinstance(r.get("value"), (int, float))]
    mean = sum(vals) / len(vals) if vals else 0.0
    var = sum((v - mean) ** 2 for v in vals) / len(vals) if vals else 0.0
    std = var ** 0.5 or 1.0
    outliers = sum(1 for v in vals if abs(v - mean) / std > z)
    fresh = 0
    for r in records:
        try:
            t = datetime.fromisoformat(r["event_time"].replace("Z", "+00:00"))
            if abs((ref - t).total_seconds()) <= max_age_seconds: fresh += 1
        except Exception: pass
    completeness = len(vals) / len(records)
    freshness = fresh / len(records)
    ok = completeness >= 0.95 and freshness >= 0.95 and outliers == 0
    return {"pass": ok, "completeness": round(completeness, 3),
            "freshness": round(freshness, 3), "outliers": outliers, "live_execution": False}
