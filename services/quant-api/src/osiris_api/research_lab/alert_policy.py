"""System 67 (Alerting & Notifications) deepening — alert policy engine.

The alert store records what was raised; nothing decided what *should*
be emitted.  This pure policy function takes raised alert events and
decides, per event, emit / suppress / escalate:

* deduplication — repeats of the same key inside the dedup window of
  the last emitted alert are suppressed (counted, not lost), unless
  that emitted alert was acknowledged: an ack closes the incident,
  so the next raise is a recurrence and must emit/escalate rather
  than be swallowed as a duplicate of an already-handled alert;
* flap suppression — a key raising at/above the flap threshold inside
  the flap window is suppressed as flapping instead of paging repeatedly;
* escalation — an unacknowledged high/critical alert older than the
  ack timeout escalates; acknowledged or low-severity alerts do not;
* severity routing label (page / ticket / log).

Honest limits: this decides policy only.  No message is sent, no
external channel is touched, and ``delivery_authorized`` /
``external_delivery`` are always False — external delivery-channel
evidence remains the external blocker for system 67.  Paper-only.
"""
from collections import deque
from datetime import datetime, timezone
from typing import Dict, List, Optional

MAX_EVENTS = 10_000
MAX_KEY_LENGTH = 256
MAX_WINDOW_SECONDS = 366 * 86_400
_EVENT_FIELDS = frozenset({"key", "severity", "raised_at",
                           "acknowledged_at"})
_SEVERITIES = ("critical", "high", "medium", "low")
_ROUTE = {"critical": "page", "high": "page",
          "medium": "ticket", "low": "log"}
_SEVERITY_RANK = {name: rank for rank, name in enumerate(reversed(_SEVERITIES))}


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


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 0 < value <= MAX_WINDOW_SECONDS:
        raise ValueError(
            f"{name} must be an integer in [1, {MAX_WINDOW_SECONDS}]")
    return value


def decide_alerts(events, *, now, dedup_window_seconds=900,
                  ack_timeout_seconds=1800, flap_threshold=5,
                  flap_window_seconds=3600) -> Dict:
    """Decide emit/suppress/escalate for raised alert events.

    events: [{"key", "severity", "raised_at",
              "acknowledged_at"|None}, ...].  ``now`` is an explicit
    timezone-aware timestamp so decisions are reproducible.
    """
    moment = _parse(now)
    if moment is None:
        raise ValueError("now must be timezone-aware ISO-8601")
    dedup = _positive_int(dedup_window_seconds, "dedup_window_seconds")
    ack_timeout = _positive_int(ack_timeout_seconds, "ack_timeout_seconds")
    flap_window = _positive_int(flap_window_seconds, "flap_window_seconds")
    if isinstance(flap_threshold, bool) \
            or not isinstance(flap_threshold, int) \
            or not 2 <= flap_threshold <= MAX_EVENTS:
        raise ValueError(
            f"flap_threshold must be an integer in [2, {MAX_EVENTS}]")
    if not isinstance(events, (list, tuple)):
        raise ValueError("events must be a sequence")
    if len(events) > MAX_EVENTS:
        raise ValueError(f"at most {MAX_EVENTS} events")

    parsed = []
    for i, event in enumerate(events):
        if not isinstance(event, dict) \
                or not set(event) <= _EVENT_FIELDS \
                or not {"key", "severity", "raised_at"} <= set(event):
            raise ValueError(
                f"event {i} must have exactly key/severity/raised_at"
                " and optional acknowledged_at")
        key = event["key"]
        if not isinstance(key, str) or not key or key != key.strip() \
                or len(key) > MAX_KEY_LENGTH \
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
            raise ValueError(
                f"event {i} key must be a non-blank string without"
                f" padding/control characters, at most"
                f" {MAX_KEY_LENGTH} characters")
        if event.get("severity") not in _SEVERITIES:
            raise ValueError(
                f"event {i} severity must be one of {_SEVERITIES}")
        raised = _parse(event.get("raised_at"))
        if raised is None:
            raise ValueError(
                f"event {i} raised_at must be timezone-aware ISO-8601")
        if raised > moment:
            raise ValueError(f"event {i} raised_at is in the future")
        acked = None
        if event.get("acknowledged_at") is not None:
            acked = _parse(event["acknowledged_at"])
            if acked is None or acked < raised or acked > moment:
                raise ValueError(
                    f"event {i} acknowledged_at invalid, before raise,"
                    " or in the future")
        parsed.append({"index": i, "key": key,
                       "severity": event["severity"], "raised": raised,
                       "acked": acked})
    parsed.sort(key=lambda e: (e["raised"], e["index"]))

    decisions: List[Dict] = []
    # key -> (raised, severity rank, acknowledged)
    last_emitted: Dict[str, tuple] = {}
    raises_by_key: Dict[str, deque] = {}
    suppressed_duplicates = 0
    suppressed_flapping = 0
    for event in parsed:
        key = event["key"]
        # Events are time-sorted, so a deque pruned to the flap window
        # keeps this O(1) amortised instead of rescanning the key's
        # whole history per event (quadratic at the 10k-event bound).
        history = raises_by_key.setdefault(key, deque())
        history.append(event["raised"])
        while (event["raised"] - history[0]).total_seconds() \
                > flap_window:
            history.popleft()
        flapping = len(history) >= flap_threshold
        # A severity upgrade is not a duplicate: a low "log" emit must not
        # dedup-suppress the critical page for the same key minutes later.
        # Neither is a recurrence after acknowledgement: the ack closed
        # that incident, so suppressing the next raise would hide a
        # fresh, unhandled alert behind an already-handled one.
        duplicate = key in last_emitted and (
            event["raised"] - last_emitted[key][0]).total_seconds() < dedup \
            and _SEVERITY_RANK[event["severity"]] <= last_emitted[key][1] \
            and not last_emitted[key][2]
        age = (moment - event["raised"]).total_seconds()
        escalate = (event["acked"] is None
                    and event["severity"] in ("critical", "high")
                    and age > ack_timeout)
        if flapping:
            action, reason = "suppress", "flapping"
            suppressed_flapping += 1
        elif duplicate:
            # Escalation does not bypass dedup: repeated raises of the
            # same unacked alert inside the window escalate once, not
            # once per raise.
            action, reason = "suppress", "duplicate_within_dedup_window"
            suppressed_duplicates += 1
        elif escalate:
            action, reason = "escalate", "unacknowledged_past_ack_timeout"
            last_emitted[key] = (event["raised"],
                                 _SEVERITY_RANK[event["severity"]],
                                 event["acked"] is not None)
        else:
            action, reason = "emit", "new_alert"
            last_emitted[key] = (event["raised"],
                                 _SEVERITY_RANK[event["severity"]],
                                 event["acked"] is not None)
        decisions.append({
            "index": event["index"], "key": key,
            "severity": event["severity"], "action": action,
            "reason": reason, "route": _ROUTE[event["severity"]],
            "age_seconds": age,
            "acknowledged": event["acked"] is not None,
        })
    decisions.sort(key=lambda d: d["index"])
    counts = {a: sum(1 for d in decisions if d["action"] == a)
              for a in ("emit", "suppress", "escalate")}
    return {
        "decisions": decisions,
        "counts": counts,
        "suppressed_duplicates": suppressed_duplicates,
        "suppressed_flapping": suppressed_flapping,
        "flapping_keys": sorted(
            {d["key"] for d in decisions if d["reason"] == "flapping"}),
        "delivery_authorized": False,
        "external_delivery": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
