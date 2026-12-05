"""Process-level tests for pending risk-budget governance records.

A stored proposal is not an independent risk approval and is not T13 acceptance.
"""

import pytest

from osiris_api.control_plane.database import Database, digest
from osiris_api.control_plane.features import FeatureStore
from osiris_api.model_feature_lineage import freeze_model_feature_lineage
from osiris_api.model_oos_harness import run_leakage_adjusted_walk_forward
from osiris_api.model_risk_governance import (
    EXCEPTION_POLICY,
    assess_risk_governance,
    propose_risk_governance,
)

LIMITS = {
    "max_order_notional": 1_000.0,
    "max_position_notional": 5_000.0,
    "max_gross_exposure": 10_000.0,
    "max_daily_loss": 250.0,
    "max_strategy_risk_budget": 2_000.0,
    "max_concentration": 0.25,
    "max_drawdown_stop": 0.1,
}


def _source(index: int) -> str:
    return f"{index:064x}"


def _bundle(tmp_path):
    db = Database(str(tmp_path / "risk.db"))
    store = FeatureStore(db)
    joins = []
    for index in range(17):
        as_of = 1_000 + index * 100
        store.put("x", "BTC", as_of, as_of, float(index), _source(index))
        joins.append({"entity": "BTC", "as_of_ms": as_of})
    snapshot = store.create_snapshot(
        "snap-risk", "alice", {"feature_names": ["x"], "joins": joins}
    )["snapshot"]
    labels = [
        {"target": 0.01 + 0.001 * row["values"][0], "label_available_ms": row["as_of_ms"] + 50}
        for row in snapshot["rows"]
    ]
    freeze_model_feature_lineage(
        db, snapshot=snapshot, labels=labels, model_id="ridge-risk",
        frozen_by="researcher", holdout=4,
    )
    report = run_leakage_adjusted_walk_forward(
        db, model_id="ridge-risk", snapshot=snapshot, labels=labels,
        holdout=4, frozen_by="researcher",
    )
    return db, report


def _propose(db, report, **overrides):
    params = {
        "proposed_by": "researcher",
        "model_id": "ridge-risk",
        "report": report,
        "limits": LIMITS,
        "exception_policy": EXCEPTION_POLICY,
    }
    params.update(overrides)
    return propose_risk_governance(db, **params)


def test_proposal_stays_pending_and_replays(tmp_path):
    db, report = _bundle(tmp_path)
    first = _propose(db, report)
    record = first["governance"]
    assert first["replayed"] is False
    assert record["approver"] is None
    assert record["approval_status"] == "pending_independent_review"
    assert record["self_approval_permitted"] is False
    assert record["independent_risk_approval"] is False
    assert record["t13_accepted"] is False
    assert record["enforced_by_paper_gateway"] is False
    assert record["live_trading_authorized"] is False
    assert record["report_sha256"] == report["report_sha256"]
    assert record["evidence_class"] == "process_level_risk_governance_record"
    replay = _propose(db, report)
    assert replay["replayed"] is True
    assert replay["governance"] == record
    assessed = assess_risk_governance(db, "ridge-risk", report=report)
    assert assessed["consistent"] is True
    assert assessed["independent_risk_approval"] is False
    assert assessed["t13_accepted"] is False
    assert assessed["paper_gateway_unchanged"] is True
    assert assessed["live_trading_authorized"] is False


def test_loose_limits_and_exception_policies_are_rejected(tmp_path):
    db, report = _bundle(tmp_path)
    over_position = dict(LIMITS, max_order_notional=9_000.0)
    with pytest.raises(ValueError, match="limit_ordering_violated"):
        _propose(db, report, limits=over_position)
    over_budget = dict(LIMITS, max_strategy_risk_budget=50_000.0)
    with pytest.raises(ValueError, match="risk_budget_above_gross_exposure"):
        _propose(db, report, limits=over_budget)
    concentrated = dict(LIMITS, max_concentration=1.5)
    with pytest.raises(ValueError, match="invalid_concentration"):
        _propose(db, report, limits=concentrated)
    with pytest.raises(ValueError, match="exception_policy_not_allowed"):
        _propose(db, report, exception_policy="desk_head_may_override")
    assert db.get("model-risk-governance", "ridge-risk") is None


def test_changed_limits_conflict_and_forged_approval_fails(tmp_path):
    db, report = _bundle(tmp_path)
    original = _propose(db, report)["governance"]["governance_sha256"]
    tighter = dict(LIMITS, max_daily_loss=100.0)
    with pytest.raises(ValueError, match="risk_governance_conflict"):
        _propose(db, report, limits=tighter)
    assert assess_risk_governance(db, "ridge-risk")["governance"]["governance_sha256"] == original

    stored = db.get("model-risk-governance", "ridge-risk")
    forged = dict(stored["value"])
    forged["approver"] = "researcher"
    forged["independent_risk_approval"] = True
    forged["t13_accepted"] = True
    forged.pop("governance_sha256")
    forged["governance_sha256"] = digest(forged)
    db.put("model-risk-governance", "ridge-risk", forged, expected_version=stored["version"])
    with pytest.raises(ValueError, match="risk_governance_missing|risk_governance_tampered|risk_governance_safety_flags_invalid"):
        assess_risk_governance(db, "ridge-risk")


def test_report_that_does_not_match_its_digest_is_rejected(tmp_path):
    db, report = _bundle(tmp_path)
    forged = dict(report)
    forged["t12_accepted"] = True
    with pytest.raises(ValueError, match="oos_report_digest_mismatch|oos_report_safety_flags_invalid"):
        _propose(db, report=forged)
    assert db.get("model-risk-governance", "ridge-risk") is None
