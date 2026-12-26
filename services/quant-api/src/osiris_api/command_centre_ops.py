"""System 50 deepening: deterministic incident triage & escalation.

The existing command centre (``control_plane/command_centre.py``)
aggregates recorded state; this engine adds the missing decision layer
over a caller-supplied incident snapshot: per-incident age vs SLA,
acknowledgement breach, escalation level, severity-weighted triage
score, duplicate grouping by (component, severity), and a recommended
action list. Recommendations are never executed here: every action is
labelled ``executed=False`` / ``requires_human_approval=True``, absent
incidents are reported as ``no_active_incidents_recorded`` (never
"healthy"), and malformed/future/duplicate records fail closed.
Paper-only; this is not external ops acceptance evidence.
"""
from __future__ import annotations

from typing import Any

from ._systems_f_common import PAPER_ONLY, name, strict
from ._systems_f_common import finite as _finite_raw


def finite(value: Any, field: str) -> float:
    try:
        return _finite_raw(value, field)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{field} must be a finite number") from None

SYSTEM_ID = 50
_SEVERITIES = ("critical", "high", "medium", "low")
_WEIGHTS = {"critical": 40.0, "high": 25.0, "medium": 10.0, "low": 5.0}
_DEFAULT_SLA = {"critical": 900.0, "high": 3600.0,
                "medium": 14400.0, "low": 86400.0}
_DEFAULT_ACK_SLA = {"critical": 300.0, "high": 900.0,
                    "medium": 3600.0, "low": 14400.0}
_STATUSES = ("open", "acknowledged", "resolved")
# Caller SLA policy may tighten triage, not disable it: an SLA of 1e308
# seconds reported a year-old critical incident as not breached.
_MAX_SLA_SECONDS = 30 * 86400.0


def _sla_table(value: Any, field: str, defaults: dict) -> dict[str, float]:
    if value is None:
        return dict(defaults)
    strict(value, set(), set(_SEVERITIES))
    out = dict(defaults)
    for severity, raw in value.items():
        seconds = finite(raw, f"{field}.{severity}")
        if seconds <= 0 or seconds > _MAX_SLA_SECONDS:
            raise ValueError(
                f"{field}.{severity} must be in (0, {_MAX_SLA_SECONDS:g}]")
        out[severity] = seconds
    return out


def _escalation(ratio: float, severity: str, acknowledged: bool) -> int:
    level = 0 if ratio < 0.5 else 1 if ratio < 1.0 else 2 if ratio < 2.0 else 3
    if severity == "critical" and not acknowledged:
        level = max(level, 2)
    return level


def evaluate_command_centre_ops(payload: dict[str, Any]) -> dict[str, Any]:
    strict(payload, {"now_epoch_s", "incidents"},
           {"sla_seconds", "ack_sla_seconds"})
    now = finite(payload["now_epoch_s"], "now_epoch_s")
    if now < 0:
        raise ValueError("now_epoch_s must be >= 0")
    sla = _sla_table(payload.get("sla_seconds"), "sla_seconds", _DEFAULT_SLA)
    ack_sla = _sla_table(payload.get("ack_sla_seconds"), "ack_sla_seconds",
                         _DEFAULT_ACK_SLA)
    raw_incidents = payload["incidents"]
    if not isinstance(raw_incidents, list) or len(raw_incidents) > 500:
        raise ValueError("incidents must be a list of at most 500 records")

    seen_ids: set[str] = set()
    triaged: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], int] = {}
    resolved = 0
    resolved_sla_breaches = 0
    resolved_without_timestamp = 0
    for i, raw in enumerate(raw_incidents):
        strict(raw, {"id", "component", "severity", "status",
                     "opened_at_epoch_s"},
               {"acknowledged_at_epoch_s", "resolved_at_epoch_s"})
        incident_id = name(raw["id"], f"incidents[{i}].id")
        # "INC-1"/"inc-1" are one incident record.
        if incident_id.casefold() in seen_ids:
            raise ValueError(f"duplicate incident id {incident_id!r}")
        seen_ids.add(incident_id.casefold())
        component = name(raw["component"], f"incidents[{i}].component")
        severity = raw["severity"]
        if severity not in _SEVERITIES:
            raise ValueError(f"incidents[{i}].severity must be one of "
                             f"{_SEVERITIES}")
        status = raw["status"]
        if status not in _STATUSES:
            raise ValueError(f"incidents[{i}].status must be one of "
                             f"{_STATUSES}")
        opened = finite(raw["opened_at_epoch_s"],
                        f"incidents[{i}].opened_at_epoch_s")
        if opened < 0 or opened > now:
            raise ValueError(f"incidents[{i}] opened in the future")
        ack_raw = raw.get("acknowledged_at_epoch_s")
        acked_at = None
        if ack_raw is not None:
            acked_at = finite(ack_raw,
                              f"incidents[{i}].acknowledged_at_epoch_s")
            if not opened <= acked_at <= now:
                raise ValueError(
                    f"incidents[{i}] acknowledgement outside "
                    "[opened_at, now]")
        if status == "acknowledged" and acked_at is None:
            raise ValueError(
                f"incidents[{i}] acknowledged without a timestamp")
        if status == "open" and acked_at is not None:
            raise ValueError(
                f"incidents[{i}] open but carries an acknowledgement")
        resolved_raw = raw.get("resolved_at_epoch_s")
        if status == "resolved":
            resolved += 1
            if resolved_raw is None:
                # No resolution instant: resolution SLA is unknown, and
                # is counted as such rather than assumed met.
                resolved_without_timestamp += 1
            else:
                resolved_at = finite(
                    resolved_raw, f"incidents[{i}].resolved_at_epoch_s")
                if not opened <= resolved_at <= now:
                    raise ValueError(
                        f"incidents[{i}] resolution outside [opened_at, now]")
                if resolved_at - opened > sla[severity]:
                    resolved_sla_breaches += 1
            continue
        if resolved_raw is not None:
            raise ValueError(
                f"incidents[{i}] not resolved but carries a resolution time")
        age = now - opened
        ratio = age / sla[severity]
        if ratio != ratio or ratio in (float("inf"), float("-inf")):
            # Finite inputs can still overflow the ratio (tiny SLA,
            # huge age); publishing inf breaks JSON consumers and the
            # triage report. Fail closed instead.
            raise ValueError(f"incidents[{i}] sla ratio is not finite")
        acknowledged = acked_at is not None
        ack_age = (acked_at - opened) if acknowledged else age
        ack_breached = ack_age > ack_sla[severity]
        level = _escalation(ratio, severity, acknowledged)
        score = _WEIGHTS[severity] * (1.0 + min(ratio, 3.0)) \
            + (10.0 if ack_breached and not acknowledged else 0.0)
        # "Api"/"api" are one component for duplicate grouping.
        group_key = (component.casefold(), severity)
        groups[group_key] = groups.get(group_key, 0) + 1
        triaged.append({
            "id": incident_id, "component": component,
            "severity": severity, "status": status,
            "age_seconds": age, "sla_seconds": sla[severity],
            "sla_ratio": ratio, "sla_breached": ratio > 1.0,
            "acknowledged": acknowledged,
            "ack_sla_seconds": ack_sla[severity],
            "ack_breached": ack_breached,
            "escalation_level": level, "triage_score": score,
        })

    triaged.sort(key=lambda r: (-r["triage_score"], r["id"]))
    duplicate_groups = [
        {"component": component, "severity": severity, "active_count": count}
        for (component, severity), count in sorted(groups.items())
        if count > 1
    ]
    actions: list[dict[str, Any]] = []
    for row in triaged:
        if row["escalation_level"] >= 3:
            action = "escalate_to_incident_commander"
        elif not row["acknowledged"] and row["ack_breached"]:
            action = "page_on_call_for_acknowledgement"
        elif row["sla_breached"]:
            action = "escalate_to_component_owner"
        elif row["escalation_level"] >= 1:
            action = "notify_component_owner"
        else:
            continue
        actions.append({"incident_id": row["id"], "action": action,
                        "escalation_level": row["escalation_level"],
                        "executed": False,
                        "requires_human_approval": True})
    if any(r["severity"] == "critical" or r["escalation_level"] >= 3
           for r in triaged):
        overall = "critical"
    elif triaged:
        overall = "degraded"
    else:
        overall = "no_active_incidents_recorded"
    return {
        "system": SYSTEM_ID,
        "primitive": "command_centre_incident_triage",
        "overall_status": overall,
        "active_count": len(triaged),
        "resolved_count": resolved,
        "sla_breach_count": sum(r["sla_breached"] for r in triaged),
        "ack_breach_count": sum(r["ack_breached"] and not r["acknowledged"]
                                for r in triaged),
        # Acknowledged-but-late is a distinct fact from still-unacked:
        # it must not vanish from the report just because someone
        # eventually acknowledged.
        "ack_late_count": sum(r["ack_breached"] and r["acknowledged"]
                              for r in triaged),
        "resolved_sla_breach_count": resolved_sla_breaches,
        "resolved_without_timestamp_count": resolved_without_timestamp,
        "max_escalation_level": max(
            (r["escalation_level"] for r in triaged), default=0),
        "total_triage_score": sum(r["triage_score"] for r in triaged),
        "incidents": triaged,
        "duplicate_groups": duplicate_groups,
        "recommended_actions": actions,
        "actions_executed": False,
        "external_ops_acceptance": False,
        "evidence_class": "caller_supplied_snapshot",
        **PAPER_ONLY,
    }
