"""#415 Federated learning slice — authorized, poisoning-resistant aggregation.

Deterministic pure functions over caller-supplied update vectors (no
network, no training, no participant data leaves this process):

* only allow-listed participants may contribute; everyone else is
  rejected and named, never silently included;
* malformed, non-finite, dimension-mismatched or over-norm updates are
  rejected (an unbounded-norm update is the classic poisoning vector);
* aggregation is coordinate-wise median or trimmed mean, so a minority of
  Byzantine participants cannot drag the result the way a plain mean
  allows;
* a quorum of accepted participants is required — below it the result is
  an explicit failure with no aggregate (fail-closed), not a best effort.
"""
import math
import statistics
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False




def _vector(value):
    if not isinstance(value, (list, tuple)) or not value:
        return None
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) \
                or not _finite(item):
            return None
        out.append(float(item))
    return out


def aggregate(updates, authorized, *, method="median", max_norm=10.0,
              min_participants=3, trim_fraction=0.25) -> Dict:
    """Robustly aggregate federated updates from authorized participants.

    ``updates``: [{participant, vector}]; ``authorized``: iterable of
    participant ids.  Returns the aggregate plus accepted/rejected lists
    with reasons; ``pass`` is False (and no aggregate) below quorum or on
    invalid parameters.
    """
    def fail(reason, accepted=(), rejected=()):
        return {"pass": False, "reason": reason, "aggregate": None,
                "accepted": list(accepted), "rejected": list(rejected),
                "live_execution": False, "live_trading_authorized": False}

    if method not in ("median", "trimmed_mean"):
        return fail("unknown_method")
    for name, value in (("max_norm", max_norm),
                        ("trim_fraction", trim_fraction)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _finite(value):
            return fail(f"invalid_{name}")
    if max_norm <= 0 or not 0.0 <= trim_fraction < 0.5:
        return fail("invalid_parameters")
    if isinstance(min_participants, bool) \
            or not isinstance(min_participants, int) \
            or min_participants < 1:
        return fail("invalid_min_participants")
    if isinstance(authorized, (str, bytes)) or not hasattr(
            authorized, "__iter__"):
        return fail("invalid_authorized")
    allowed = {p for p in authorized if isinstance(p, str) and p.strip()}
    if not allowed:
        return fail("no_authorized_participants")
    if not isinstance(updates, (list, tuple)):
        return fail("invalid_updates")

    accepted: List[str] = []
    rejected: List[Dict] = []
    vectors: List[List[float]] = []
    seen = set()
    dimension = None
    for update in updates:
        if not isinstance(update, dict):
            rejected.append({"participant": None, "reason": "malformed"})
            continue
        participant = update.get("participant")
        if not isinstance(participant, str) or participant not in allowed:
            rejected.append({"participant": participant,
                             "reason": "unauthorized"})
            continue
        if participant in seen:
            rejected.append({"participant": participant,
                             "reason": "duplicate_update"})
            continue
        vector = _vector(update.get("vector"))
        if vector is None:
            rejected.append({"participant": participant,
                             "reason": "malformed_vector"})
            continue
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            rejected.append({"participant": participant,
                             "reason": "dimension_mismatch"})
            continue
        if math.sqrt(sum(v * v for v in vector)) > max_norm:
            rejected.append({"participant": participant,
                             "reason": "norm_exceeded"})
            continue
        seen.add(participant)
        accepted.append(participant)
        vectors.append(vector)

    if len(accepted) < min_participants:
        return fail("quorum_not_met", accepted, rejected)

    result = []
    for coord in range(dimension):
        column = sorted(v[coord] for v in vectors)
        if method == "median":
            result.append(statistics.median(column))
        else:
            trim = int(len(column) * trim_fraction)
            kept = column[trim:len(column) - trim] if trim else column
            result.append(sum(kept) / len(kept))
    return {"pass": True, "reason": "ok", "aggregate": result,
            "method": method, "accepted": accepted, "rejected": rejected,
            "live_execution": False, "live_trading_authorized": False}


def poisoning_screen(updates, *, max_distance) -> Dict:
    """Flag participants far from the coordinate-wise median update.

    A diagnostic, not an authorization decision: flagged participants are
    reported for review; aggregation above remains the enforcement point.
    """
    if isinstance(max_distance, bool) \
            or not isinstance(max_distance, (int, float)) \
            or not _finite(max_distance) or max_distance < 0:
        raise ValueError("max_distance must be finite and >= 0")
    if not isinstance(updates, (list, tuple)) or not updates:
        return {"pass": False, "reason": "empty", "flagged": [],
                "live_execution": False, "live_trading_authorized": False}
    parsed, dimension = [], None
    for update in updates:
        if not isinstance(update, dict) \
                or not isinstance(update.get("participant"), str):
            return {"pass": False, "reason": "malformed", "flagged": [],
                    "live_execution": False,
                    "live_trading_authorized": False}
        vector = _vector(update.get("vector"))
        if vector is None or (dimension is not None
                              and len(vector) != dimension):
            return {"pass": False, "reason": "malformed_vector",
                    "flagged": [], "live_execution": False,
                    "live_trading_authorized": False}
        dimension = len(vector)
        parsed.append((update["participant"], vector))
    median = [statistics.median(v[c] for _p, v in parsed)
              for c in range(dimension)]
    flagged = []
    for participant, vector in parsed:
        distance = math.sqrt(sum((a - b) ** 2
                                 for a, b in zip(vector, median)))
        if distance > max_distance:
            flagged.append({"participant": participant,
                            "distance": distance})
    return {"pass": True, "reason": "ok", "median": median,
            "flagged": flagged, "screened": len(parsed),
            "live_execution": False, "live_trading_authorized": False}
