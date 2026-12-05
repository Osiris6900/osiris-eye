"""Proposed risk-budget and limit record bound to a frozen model lineage.

Process-level governance record for issue #369 (gate T13). The proposal names
limits and the walk-forward report it refers to. It cannot name an approver,
cannot accept itself, and is not read by the paper pretrade gateway.

Independent ownership of these limits is external. Until that decision exists,
``independent_risk_approval`` and ``t13_accepted`` stay false and live
trading stays unauthorized.
"""
from __future__ import annotations

import math

from .control_plane.database import Database, digest, identifier
from .model_feature_lineage import verify_frozen_lineage

SCHEMA = "osiris.model_risk_governance.v1"
COLLECTION = "model-risk-governance"
EVIDENCE_CLASS = "process_level_risk_governance_record"
EXCEPTION_POLICY = "no_exceptions_without_independent_approval"
OOS_SCHEMA = "osiris.leakage_adjusted_oos.v1"
LIMIT_FIELDS = (
    "max_order_notional",
    "max_position_notional",
    "max_gross_exposure",
    "max_daily_loss",
    "max_strategy_risk_budget",
    "max_concentration",
    "max_drawdown_stop",
)


def _positive(value: object, reason: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(reason)
    return float(value)


def _unit_interval(value: object, reason: str) -> float:
    number = _positive(value, reason)
    if number > 1:
        raise ValueError(reason)
    return number


def _limits(limits: object) -> dict:
    if not isinstance(limits, dict) or set(limits) != set(LIMIT_FIELDS):
        raise ValueError("invalid_risk_limits")
    parsed = {field: _positive(limits[field], "invalid_risk_limits") for field in LIMIT_FIELDS[:5]}
    parsed["max_concentration"] = _unit_interval(limits["max_concentration"], "invalid_concentration")
    parsed["max_drawdown_stop"] = _unit_interval(limits["max_drawdown_stop"], "invalid_drawdown_stop")
    if not parsed["max_order_notional"] <= parsed["max_position_notional"] <= parsed["max_gross_exposure"]:
        raise ValueError("limit_ordering_violated")
    if parsed["max_strategy_risk_budget"] > parsed["max_gross_exposure"]:
        raise ValueError("risk_budget_above_gross_exposure")
    return parsed


def _checked_report(report: object, lineage: dict) -> str:
    if not isinstance(report, dict) or report.get("schema") != OOS_SCHEMA:
        raise ValueError("governance_requires_oos_report")
    expected = report.get("report_sha256")
    body = {key: value for key, value in report.items() if key != "report_sha256"}
    if not isinstance(expected, str) or digest(body) != expected:
        raise ValueError("oos_report_digest_mismatch")
    if (
        report.get("lineage_sha256") != lineage["lineage_sha256"]
        or report.get("model_id") != lineage["model_id"]
        or report.get("t12_accepted") is not False
        or report.get("blinded_holdout") is not False
        or report.get("calibrated_execution_costs") is not False
        or report.get("live_trading_authorized") is not False
        or report.get("live_execution") is not False
    ):
        raise ValueError("oos_report_safety_flags_invalid")
    return expected


def _body(lineage: dict, *, proposed_by: str, report_sha256: str, limits: dict) -> dict:
    return {
        "schema": SCHEMA,
        "evidence_class": EVIDENCE_CLASS,
        "model_id": lineage["model_id"],
        "proposed_by": proposed_by,
        "approver": None,
        "approval_status": "pending_independent_review",
        "self_approval_permitted": False,
        "lineage_sha256": lineage["lineage_sha256"],
        "frozen_artifact_sha256": lineage["artifact_sha256"],
        "report_sha256": report_sha256,
        "limits": limits,
        "exception_policy": EXCEPTION_POLICY,
        "enforced_by_paper_gateway": False,
        "independent_risk_approval": False,
        "t13_accepted": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "limitations": [
            "this record proposes limits; it does not approve them",
            "the paper pretrade gateway does not read this proposal",
            "no independent risk owner has accepted the budget or the exceptions policy",
            "no live trading is authorized",
        ],
    }


def _verified(item: dict | None) -> dict:
    if not item or item.get("version") != 1 or not isinstance(item.get("value"), dict):
        raise ValueError("risk_governance_missing")
    record = dict(item["value"])
    expected = record.pop("governance_sha256", None)
    if expected != digest(record):
        raise ValueError("risk_governance_tampered")
    record["governance_sha256"] = expected
    if (
        record.get("schema") != SCHEMA
        or record.get("evidence_class") != EVIDENCE_CLASS
        or record.get("approver") is not None
        or record.get("approval_status") != "pending_independent_review"
        or record.get("self_approval_permitted") is not False
        or record.get("exception_policy") != EXCEPTION_POLICY
        or record.get("enforced_by_paper_gateway") is not False
        or record.get("independent_risk_approval") is not False
        or record.get("t13_accepted") is not False
        or record.get("live_execution") is not False
        or record.get("live_trading_authorized") is not False
    ):
        raise ValueError("risk_governance_safety_flags_invalid")
    return record


def _fingerprint(record: dict) -> str:
    return digest({
        "proposed_by": record["proposed_by"],
        "lineage_sha256": record["lineage_sha256"],
        "report_sha256": record["report_sha256"],
        "limits": record["limits"],
        "exception_policy": record["exception_policy"],
    })


def propose_risk_governance(
    db: Database,
    *,
    proposed_by: str,
    model_id: str,
    report: dict,
    limits: dict,
    exception_policy: str,
) -> dict:
    """Store one pending limit proposal. An identical proposal replays.

    ``exception_policy`` must be the module constant. Any other policy,
    including a blanket exception, is rejected.
    """
    if exception_policy != EXCEPTION_POLICY:
        raise ValueError("exception_policy_not_allowed")
    proposed_by = identifier(proposed_by)
    lineage = verify_frozen_lineage(db, model_id)
    parsed = _limits(limits)
    report_sha256 = _checked_report(report, lineage)
    record = _body(
        lineage, proposed_by=proposed_by, report_sha256=report_sha256, limits=parsed
    )
    fingerprint = _fingerprint(record)
    record["request_fingerprint"] = fingerprint
    record["governance_sha256"] = digest(record)
    existing = db.get(COLLECTION, lineage["model_id"])
    if existing is not None:
        stored = _verified(existing)
        if stored["request_fingerprint"] != fingerprint or stored["model_id"] != lineage["model_id"]:
            raise ValueError("risk_governance_conflict")
        return {"governance": stored, "replayed": True, "live_execution": False}
    version = db.put(COLLECTION, lineage["model_id"], record)
    if version != 1:
        raise ValueError("risk_governance_tampered")
    return {
        "governance": assess_risk_governance(db, lineage["model_id"], report=report)["governance"],
        "replayed": False,
        "live_execution": False,
    }


def assess_risk_governance(db: Database, model_id: str, *, report: dict | None = None) -> dict:
    """Reload the proposal and refuse any stored approval bit.

    The returned decision is always pending. This function does not grant
    independent risk approval.
    """
    lineage = verify_frozen_lineage(db, model_id)
    record = _verified(db.get(COLLECTION, lineage["model_id"]))
    if (
        record["model_id"] != lineage["model_id"]
        or record["lineage_sha256"] != lineage["lineage_sha256"]
        or record["frozen_artifact_sha256"] != lineage["artifact_sha256"]
    ):
        raise ValueError("governance_lineage_mismatch")
    if report is not None and _checked_report(report, lineage) != record["report_sha256"]:
        raise ValueError("governance_report_mismatch")
    _limits(record["limits"])
    return {
        "consistent": True,
        "governance": record,
        "approval_status": "pending_independent_review",
        "independent_risk_approval": False,
        "t13_accepted": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_gateway_unchanged": True,
    }
