"""#413 Historical backtesting slice — integrity audit, not a backtester.

The repo already runs walk-forward/OOS backtests; what was missing is an
independent audit that a backtest's *inputs* were honest:

* survivorship / point-in-time universe: every trade must fall inside a
  membership interval for that symbol (trading a name before it joined
  the index, or after it was removed/delisted, is lookahead);
* feature lookahead: a feature used for a decision must have been
  available at or before the decision time;
* cost completeness: every trade carries non-negative fee and slippage
  (a missing cost field is a violation, not a zero);
* reproducibility: config + dataset hash + code version fingerprint, so
  two runs claiming the same result can be compared exactly.

Malformed records are violations (fail-closed), never skipped silently.
Timestamps are ISO-8601 with timezone; naive timestamps are rejected.
"""
import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Dict, List, Optional

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False




def _parse(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _finite_nonnegative(value) -> bool:
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool) and _finite(value) \
        and value >= 0


def reproducibility_fingerprint(config, dataset_hash, code_version) -> str:
    """SHA-256 over canonical config + dataset hash + code version."""
    if not isinstance(config, dict):
        raise ValueError("config must be a dict")
    for name, value in (("dataset_hash", dataset_hash),
                        ("code_version", code_version)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} required")
    blob = json.dumps({"config": config, "dataset_hash": dataset_hash,
                       "code_version": code_version},
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def audit(universe, trades, features=(), *, config=None,
          dataset_hash=None, code_version=None) -> Dict:
    """Audit backtest inputs; returns pass + itemised violations.

    universe: [{symbol, member_from, member_to|None}]
    trades:   [{symbol, time, fee, slippage}]
    features: [{name, available_at, decision_time}]
    When any of config/dataset_hash/code_version is supplied, all three
    are required and the reproducibility fingerprint is included.
    """
    violations: List[Dict] = []

    def violate(kind, detail):
        violations.append({"kind": kind, "detail": detail})

    intervals: Dict[str, list] = {}
    if not isinstance(universe, (list, tuple)) or not universe:
        violate("universe", "point-in-time universe is required")
        universe = []
    for row in universe:
        if not isinstance(row, dict) \
                or not isinstance(row.get("symbol"), str) \
                or not row["symbol"].strip():
            violate("universe", "membership row needs a symbol")
            continue
        start = _parse(row.get("member_from"))
        end = _parse(row["member_to"]) if row.get("member_to") else None
        if start is None or (row.get("member_to") and end is None) \
                or (end is not None and end < start):
            violate("universe",
                    f"invalid membership interval for {row['symbol']}")
            continue
        intervals.setdefault(row["symbol"], []).append((start, end))

    if not isinstance(trades, (list, tuple)):
        violate("trades", "trades must be a sequence")
        trades = []
    total_fees = total_slippage = 0.0
    for i, trade in enumerate(trades):
        if not isinstance(trade, dict) \
                or not isinstance(trade.get("symbol"), str):
            violate("trade", f"trade {i} malformed")
            continue
        symbol, when = trade["symbol"], _parse(trade.get("time"))
        if when is None:
            violate("trade_time", f"trade {i} ({symbol}) has no valid "
                                  "timezone-aware time")
        elif symbol not in intervals:
            violate("survivorship",
                    f"trade {i} in {symbol}: not in point-in-time universe")
        elif not any(start <= when and (end is None or when <= end)
                     for start, end in intervals[symbol]):
            violate("survivorship",
                    f"trade {i} in {symbol} at {trade['time']} outside "
                    "membership interval")
        for field in ("fee", "slippage"):
            if field not in trade:
                violate("costs", f"trade {i} ({symbol}) missing {field}")
            elif not _finite_nonnegative(trade[field]):
                violate("costs",
                        f"trade {i} ({symbol}) {field} must be finite >= 0")
            elif field == "fee":
                total_fees += float(trade[field])
            else:
                total_slippage += float(trade[field])

    if not isinstance(features, (list, tuple)):
        violate("features", "features must be a sequence")
        features = []
    for feature in features:
        if not isinstance(feature, dict) \
                or not isinstance(feature.get("name"), str):
            violate("feature", "feature row needs a name")
            continue
        available = _parse(feature.get("available_at"))
        decision = _parse(feature.get("decision_time"))
        if available is None or decision is None:
            violate("feature_time",
                    f"feature {feature['name']} needs timezone-aware "
                    "available_at and decision_time")
        elif available > decision:
            violate("lookahead",
                    f"feature {feature['name']} available after decision")

    fingerprint = None
    if config is not None or dataset_hash is not None \
            or code_version is not None:
        try:
            fingerprint = reproducibility_fingerprint(
                config, dataset_hash, code_version)
        except ValueError as exc:
            violate("reproducibility", str(exc))

    return {"pass": not violations, "violations": violations,
            "trades_checked": len(trades),
            "features_checked": len(features),
            "symbols_in_universe": len(intervals),
            "total_fees": total_fees, "total_slippage": total_slippage,
            "fingerprint": fingerprint, "live_execution": False,
            "live_trading_authorized": False}
