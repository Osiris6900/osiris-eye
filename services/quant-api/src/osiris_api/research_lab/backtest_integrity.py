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


_PLACEHOLDER_REFS = frozenset({
    "todo", "tbd", "placeholder", "unknown", "none", "null", "n/a",
    "changeme", "example", "dummy", "latest", "main", "master", "head",
})
_MAX_CONFIG_DEPTH = 32
_MAX_CONFIG_NODES = 10_000


def _validate_config(value, depth=0, counter=None) -> None:
    """Strict JSON-shaped config only.

    ``json.dumps(..., default=str)`` laundered distinct configs into one
    fingerprint: int keys collided with string keys ({1: "a"} vs
    {"1": "a"}), tuples with lists, and arbitrary objects with their
    repr; NaN/Infinity were emitted as non-JSON tokens.  A fingerprint
    that two different runs can share proves nothing, so anything that
    is not exactly JSON-shaped (string keys, finite numbers) fails.
    """
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > _MAX_CONFIG_NODES or depth > _MAX_CONFIG_DEPTH:
        raise ValueError("config is too large or nested too deeply")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("config keys must be strings")
            _validate_config(item, depth + 1, counter)
    elif isinstance(value, list):
        for item in value:
            _validate_config(item, depth + 1, counter)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("config numbers must be finite")
    elif value is None or isinstance(value, (bool, int, str)):
        pass
    else:
        raise ValueError("config must contain only JSON values")


def reproducibility_fingerprint(config, dataset_hash, code_version) -> str:
    """SHA-256 over canonical config + dataset hash + code version."""
    if not isinstance(config, dict) or not config:
        raise ValueError("config must be a non-empty dict")
    _validate_config(config)
    for name, value in (("dataset_hash", dataset_hash),
                        ("code_version", code_version)):
        if not isinstance(value, str) or not value \
                or value != value.strip() or len(value) > 256 \
                or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
            raise ValueError(f"{name} required")
        # A placeholder / floating ref ("TODO", "latest", "main") pins
        # nothing: the fingerprint would claim reproducibility for a
        # dataset/code state that can change underneath it.
        if value.casefold() in _PLACEHOLDER_REFS:
            raise ValueError(f"{name} must not be a placeholder")
    blob = json.dumps({"config": config, "dataset_hash": dataset_hash,
                       "code_version": code_version},
                      sort_keys=True, allow_nan=False)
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
    violation_count = [0]

    def violate(kind, detail):
        # Bounded report: a hostile/huge input must not produce an
        # unbounded violations list; the count stays exact.
        violation_count[0] += 1
        if len(violations) < 1000:
            violations.append({"kind": kind, "detail": detail})

    def _symbol_key(symbol):
        # "AAPL", "aapl" and " AAPL " are one asset; treating them as
        # distinct let a trade dodge its membership interval (or a
        # padded universe row never match any trade).
        return symbol.strip().casefold()

    intervals: Dict[str, list] = {}
    if not isinstance(universe, (list, tuple)) or not universe:
        violate("universe", "point-in-time universe is required")
        universe = []
    if len(universe) > 100_000:
        violate("universe", "universe exceeds 100000 membership rows")
        universe = universe[:100_000]
    for row in universe:
        if not isinstance(row, dict) \
                or not isinstance(row.get("symbol"), str) \
                or not row["symbol"].strip():
            violate("universe", "membership row needs a symbol")
            continue
        start = _parse(row.get("member_from"))
        # Only an absent/null member_to means "still a member".  A
        # corrupt falsy value (0, False, "", [], {}) was laundered into
        # open-ended membership, so trades after delisting passed the
        # survivorship audit.
        raw_end = row.get("member_to")
        end = None if raw_end is None else _parse(raw_end)
        if start is None or (raw_end is not None and end is None) \
                or (end is not None and end < start):
            violate("universe",
                    f"invalid membership interval for {row['symbol']}")
            continue
        intervals.setdefault(_symbol_key(row["symbol"]), []).append((start, end))

    trades_total = len(trades) if isinstance(trades, (list, tuple)) else 0
    if not isinstance(trades, (list, tuple)):
        violate("trades", "trades must be a sequence")
        trades = []
    if len(trades) > 100_000:
        violate("trades", "trades exceed 100000 rows")
        trades = trades[:100_000]
    total_fees = total_slippage = 0.0
    zero_cost_trades = 0
    for i, trade in enumerate(trades):
        if not isinstance(trade, dict) \
                or not isinstance(trade.get("symbol"), str):
            violate("trade", f"trade {i} malformed")
            continue
        symbol, when = trade["symbol"], _parse(trade.get("time"))
        if when is None:
            violate("trade_time", f"trade {i} ({symbol}) has no valid "
                                  "timezone-aware time")
        elif _symbol_key(symbol) not in intervals:
            violate("survivorship",
                    f"trade {i} in {symbol}: not in point-in-time universe")
        elif not any(start <= when and (end is None or when <= end)
                     for start, end in intervals[_symbol_key(symbol)]):
            violate("survivorship",
                    f"trade {i} in {symbol} at {trade['time']} outside "
                    "membership interval")
        for field in ("fee", "slippage"):
            if field not in trade:
                violate("costs", f"trade {i} ({symbol}) missing {field}")
            elif not _finite_nonnegative(trade[field]):
                violate("costs",
                        f"trade {i} ({symbol}) {field} must be finite >= 0")
            else:
                # Individually finite costs can overflow the total
                # (1e308 + 1e308); publishing total=inf with pass=True
                # is not a cost audit.  Keep the last finite total and
                # record the overflow as a violation.
                current = total_fees if field == "fee" else total_slippage
                updated = current + float(trade[field])
                if not math.isfinite(updated):
                    violate("costs",
                            f"trade {i} ({symbol}) {field} total "
                            "overflowed finite range")
                elif field == "fee":
                    total_fees = updated
                else:
                    total_slippage = updated
        if _finite_nonnegative(trade.get("fee")) \
                and _finite_nonnegative(trade.get("slippage")) \
                and trade["fee"] == 0 and trade["slippage"] == 0:
            zero_cost_trades += 1

    features_total = len(features) if isinstance(features, (list, tuple)) else 0
    if not isinstance(features, (list, tuple)):
        violate("features", "features must be a sequence")
        features = []
    if len(features) > 100_000:
        violate("features", "features exceed 100000 rows")
        features = features[:100_000]
    for feature in features:
        if not isinstance(feature, dict) \
                or not isinstance(feature.get("name"), str) \
                or not feature["name"].strip():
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

    warnings = []
    if zero_cost_trades:
        # Zero fee AND zero slippage may be genuine on some venues,
        # but a cost-free backtest must say so, not pass silently as
        # cost-complete.
        warnings.append(
            f"{zero_cost_trades} trade(s) carry zero fee and zero "
            "slippage (cost-free assumption)")
    return {"pass": violation_count[0] == 0, "violations": violations,
            "violation_count": violation_count[0],
            "violations_truncated": violation_count[0] > len(violations),
            "warnings": warnings,
            "zero_cost_trades": zero_cost_trades,
            "trades_checked": len(trades),
            "trades_submitted": trades_total,
            "features_checked": len(features),
            "features_submitted": features_total,
            "symbols_in_universe": len(intervals),
            "total_fees": total_fees, "total_slippage": total_slippage,
            "fingerprint": fingerprint, "live_execution": False,
            "live_trading_authorized": False}
