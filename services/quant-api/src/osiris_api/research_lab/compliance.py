"""#383 Compliance & surveillance — rule eval on caller events.

Report-only: a flag means "review required", never an automated legal
determination, and empty/invalid evidence is never reported as clear.
A review with no stated jurisdiction is never clear either: surveillance
is jurisdiction-aware, so an unstated or unknown jurisdiction is itself a
review flag.  Jurisdiction-aware legal review remains a human/counsel
gate; ``legal_review_required`` is therefore always true and no result
here is a legal/compliance sign-off.  Every result carries a SHA-256
digest of the exact evidence and parameters reviewed, so a retained
report can be bound to (and re-verified against) its inputs instead of
being silently re-pointed at different events.
"""
import hashlib
import json
import math
from collections import defaultdict
from typing import Dict

KNOWN_JURISDICTIONS = frozenset({"IN", "US", "EU", "UK"})
_EVENT_TYPES = frozenset({"order", "submit", "cancel", "fill",
                          "amend", "reject"})
_SUBMIT_TYPES = frozenset({"order", "submit"})
_SIDES = frozenset({"buy", "sell", "BUY", "SELL"})
# A group needs at least this many cancels before its cancel ratio is
# treated as a pattern rather than noise.
_MIN_GROUP_CANCELS = 3
# Caller evidence is bounded like every other research-lab primitive
# (quality/drift/liquidity cap at 100k observations): an unbounded event
# list is a CPU/memory DoS, and deeply nested evidence crashed the
# recursive digest with RecursionError (a 500, not a review flag).
MAX_EVENTS = 100_000
_MAX_EVIDENCE_DEPTH = 32
_MAX_EVIDENCE_NODES = 200_000
# Ints beyond this cannot be decimal-encoded safely (digit limit) and
# are never credible quantities/timestamps/ids in reviewed evidence.
_MAX_INT_BITS = 4096


def _evidence_too_deep(value) -> bool:
    """Iterative depth/node bound check (recursion would crash first)."""
    pending, visited = [(value, 0)], 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if depth > _MAX_EVIDENCE_DEPTH or visited > _MAX_EVIDENCE_NODES:
            return True
        if type(node) is int and node.bit_length() > _MAX_INT_BITS:
            return True
        if isinstance(node, dict):
            pending.extend((v, depth + 1) for v in node.values())
            pending.extend((k, depth + 1) for k in node)
        elif isinstance(node, (list, tuple, set, frozenset)):
            pending.extend((v, depth + 1) for v in node)
    return False


def _safe_repr(value) -> str:
    """repr() that never crashes on a huge int (digit limit)."""
    if type(value) is int and value.bit_length() > _MAX_INT_BITS:
        return _canonical(value)
    try:
        return repr(value)
    except ValueError:
        return "<unrepresentable>"


def _canonical(value, _depth=0):
    """Deterministic JSON-able form of arbitrary caller evidence.

    Mixed-type dict keys crashed ``json.dumps(sort_keys=True)`` and
    ``default=repr`` made set/object digests order-dependent; a report
    must bind to its inputs, never crash or drift on them. Depth is
    bounded (callers pre-check with ``_evidence_too_deep``); beyond the
    bound a fixed marker is hashed and the review is flagged, never
    silently treated as the exact evidence."""
    if _depth > _MAX_EVIDENCE_DEPTH:
        return "<evidence-too-deep>"
    if isinstance(value, dict):
        return {_safe_repr(k): _canonical(v, _depth + 1) for k, v in
                sorted(value.items(), key=lambda kv: _safe_repr(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v, _depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(v, _depth + 1) for v in value), key=repr)
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if type(value) is int and value.bit_length() > _MAX_INT_BITS:
        # Bind the digest to the exact huge int without decimal-encoding
        # it (which crashes on the digit limit): sign, size, and a hash
        # of its two's-complement bytes distinguish distinct values.
        raw = value.to_bytes((value.bit_length() + 8) // 8, "big",
                             signed=True)
        return ("<bigint:%d:%d:%s>" % (
            -1 if value < 0 else 1, value.bit_length(),
            hashlib.sha256(raw).hexdigest()))
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return _safe_repr(value)


def _evidence_digest(events, params) -> str:
    if isinstance(events, (list, tuple)) and (
            len(events) > MAX_EVENTS or _evidence_too_deep(events)):
        # Do not canonicalize unbounded evidence just to digest a report
        # that is already flagged invalid; bind the digest to the
        # oversized shape instead (never a clear determination).
        summary = {"events_oversized": True, "events_count": len(events),
                   "params": params}
        canonical = json.dumps(_canonical(summary), sort_keys=True,
                               separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    canonical = json.dumps(_canonical({"events": events, "params": params}),
                           sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _valid_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # huge int is invalid evidence, never a crash
        return False


def review(events, cancel_ratio_threshold: float = 0.8,
           burst_window_s: float = 1.0, burst_min_events: int = 5,
           jurisdiction=None) -> Dict:
    params = {"cancel_ratio_threshold": cancel_ratio_threshold,
              "burst_window_s": burst_window_s,
              "burst_min_events": burst_min_events,
              "jurisdiction": jurisdiction}

    def result(flags, count):
        flags = sorted(set(flags))
        return {"flags": flags, "events": count,
                "determination": "review_required" if flags else "clear",
                "jurisdiction": normalized_jurisdiction,
                "legal_review_required": True,
                "evidence_sha256": _evidence_digest(events, params),
                "live_execution": False, "research_primitive": True,
                "live_trading_authorized": False}

    normalized_jurisdiction = None
    if isinstance(jurisdiction, str) and jurisdiction.strip():
        normalized_jurisdiction = jurisdiction.strip().upper()

    if not isinstance(events, (list, tuple)) or not events:
        return result(["insufficient_evidence"], 0)
    if len(events) > MAX_EVENTS or _evidence_too_deep(events):
        # Oversized/deeply-nested evidence cannot be reviewed or bound
        # to a digest; flag it for review, never report it clear.
        return result(["invalid_input"], len(events))
    for param in (cancel_ratio_threshold, burst_window_s):
        if not _valid_number(param):
            return result(["invalid_input"], len(events))
    if not 0.0 <= cancel_ratio_threshold <= 1.0 or burst_window_s < 0 \
            or isinstance(burst_min_events, bool) \
            or not isinstance(burst_min_events, int) \
            or burst_min_events < 2 or burst_min_events > MAX_EVENTS:
        return result(["invalid_input"], len(events))

    flags = []
    if normalized_jurisdiction is None:
        # Jurisdiction-aware surveillance cannot clear activity whose
        # governing jurisdiction was never stated.
        flags.append("jurisdiction_not_stated")
    elif normalized_jurisdiction not in KNOWN_JURISDICTIONS:
        flags.append("unknown_jurisdiction")

    cancels = submits = 0
    times = []
    seen_ids = set()
    # Per (account, symbol) tallies so clean activity in one name cannot
    # dilute a cancel pattern in another below the threshold.
    groups = defaultdict(lambda: [0, 0])  # key -> [submits, cancels]
    fills = defaultdict(list)  # (account, symbol) -> [(side, price, qty)]
    previous_ts = None
    for event in events:
        if not isinstance(event, dict):
            flags.append("invalid_event")
            continue
        etype = event.get("type")
        if etype not in _EVENT_TYPES:
            # Unrecognised activity is not evidence of a clean book.
            flags.append("unknown_event_type")
        event_id = event.get("id", event.get("event_id"))
        if event_id is not None:
            marker = repr(event_id)
            if marker in seen_ids:
                flags.append("duplicate_event_id")
            seen_ids.add(marker)
        for field in ("quantity", "price"):
            if field in event and (not _valid_number(event[field])
                                   or event[field] <= 0):
                flags.append(f"invalid_{field}")
        side = event.get("side")
        if side is not None and side not in _SIDES:
            flags.append("invalid_side")
        for identity_field in ("account", "symbol"):
            identity = event.get(identity_field)
            if identity is not None and (not isinstance(identity, str)
                                         or not identity.strip()):
                # Present-but-malformed identity cannot be grouped or
                # wash-checked; it is not evidence of a clean book.
                flags.append(f"invalid_{identity_field}")
        if etype == "fill" and (
                side not in _SIDES or "price" not in event
                or "quantity" not in event
                or not isinstance(event.get("account"), str)
                or not event["account"].strip()
                or not isinstance(event.get("symbol"), str)
                or not event["symbol"].strip()):
            # A fill missing side/price/quantity/account/symbol cannot
            # be wash-checked; incomplete evidence is never "clear".
            flags.append("incomplete_fill_evidence")
        ts = event.get("ts")
        if not _valid_number(ts) or ts < 0:
            flags.append("invalid_timestamp")
        else:
            ts = float(ts)
            if previous_ts is not None and ts < previous_ts:
                # Evidence presented out of order cannot be trusted to
                # reconstruct the sequence under review.
                flags.append("events_out_of_order")
            previous_ts = ts
            times.append(ts)
        account = event.get("account")
        symbol = event.get("symbol")
        # "ACC1"/"acc1" and " AAPL"/"AAPL" are one account/symbol:
        # grouping on the raw strings let a wash pair (or a cancel
        # pattern) split across case/whitespace variants and report
        # clear. Non-string identities keep their repr so distinct
        # malformed values never merge into a clean group.
        def _identity(value):
            return value.strip().casefold() if isinstance(value, str) \
                else repr(value)

        group_key = (_identity(account), _identity(symbol)) \
            if account is not None or symbol is not None else None
        if etype in _SUBMIT_TYPES:
            submits += 1
            if group_key is not None:
                groups[group_key][0] += 1
        elif etype == "cancel":
            cancels += 1
            if group_key is not None:
                groups[group_key][1] += 1
        elif etype == "fill" and side in _SIDES \
                and _valid_number(event.get("price")) \
                and _valid_number(event.get("quantity")) \
                and group_key is not None and account is not None:
            fills[group_key].append(
                (str(side).lower(), float(event["price"]),
                 float(event["quantity"])))

    def ratio_flag(group_submits, group_cancels):
        if group_cancels and not group_submits:
            return True
        return group_cancels >= _MIN_GROUP_CANCELS \
            and group_cancels / group_submits >= cancel_ratio_threshold

    if cancels and not submits:
        flags.append("cancel_without_submit")
    elif ratio_flag(submits, cancels):
        flags.append("high_cancel_ratio")
    for group_submits, group_cancels in groups.values():
        if group_cancels and not group_submits:
            flags.append("cancel_without_submit")
        elif ratio_flag(group_submits, group_cancels):
            flags.append("high_cancel_ratio")
    for rows in fills.values():
        buys = {(price, qty) for side, price, qty in rows if side == "buy"}
        sells = {(price, qty) for side, price, qty in rows if side == "sell"}
        if buys & sells:
            # Same account both sides at the same price/quantity is a
            # wash/self-match review indicator, not a determination.
            flags.append("possible_wash_trade")
            break
    times.sort()
    # Burst = burst_min_events inside one window, not any adjacent pair.
    for i in range(len(times) - burst_min_events + 1):
        if times[i + burst_min_events - 1] - times[i] <= burst_window_s:
            flags.append("burst")
            break
    return result(flags, len(events))
