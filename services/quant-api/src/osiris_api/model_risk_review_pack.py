"""Assemble and check a model-risk review pack for issue #369.

The pack binds the frozen lineage, the leakage-adjusted walk-forward report,
and the pending risk-budget record. It lists the external decisions that are
still required. A structurally valid pack is not model-risk approval and does
not accept T11, T12, or T13.

``check_review_pack`` always reports ``independent_review_verified`` false.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path

from .control_plane.database import Database, digest
from .control_plane.features import FeatureStore
from .model_feature_lineage import freeze_model_feature_lineage, verify_frozen_lineage
from .model_oos_harness import run_leakage_adjusted_walk_forward
from .model_risk_governance import EXCEPTION_POLICY, propose_risk_governance

SCHEMA = "osiris.model_risk_review_pack.v1"
EVIDENCE_CLASS = "process_level_synthetic_fixture"
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
BLOCKERS = (
    {
        "id": "T11",
        "status": "BLOCKED",
        "owner": "external_human",
        "unblock": (
            "Named reviewer independent of the model author, exact commit, "
            "snapshot_sha256, artifact_sha256, and lineage_sha256, plus a genuine "
            "dataset whose source rights and point-in-time provenance that reviewer accepts."
        ),
    },
    {
        "id": "T12",
        "status": "BLOCKED",
        "owner": "external_human",
        "unblock": (
            "Same reviewer examines report_sha256. Reserved labels must have been "
            "withheld by someone other than the model author. Leakage review and "
            "venue-calibrated cost, turnover, impact, and borrow figures are required. "
            "The bps schedule in this pack is an assumption."
        ),
    },
    {
        "id": "T13",
        "status": "BLOCKED",
        "owner": "external_human",
        "unblock": (
            "Named risk owner who is not the model author decides the numeric limits, "
            "concentration, drawdown stop, and escalation path against governance_sha256. "
            "Paper-gateway enforcement is a later change and is not done here."
        ),
    },
    {
        "id": "model_risk_approval",
        "status": "BLOCKED",
        "owner": "external_human",
        "unblock": (
            "Signed model-risk decision naming the commit and the three digests above. "
            "The decision must not authorize live trading. This checker cannot verify "
            "that signature or the reviewer's independence."
        ),
    },
)
FIELDS = {
    "schema", "commit_sha", "evidence_class", "vendor_rights_claimed", "worktree_clean",
    "lineage_sha256", "report_sha256", "governance_sha256", "snapshot_sha256",
    "artifact_sha256", "lineage", "walk_forward_report", "risk_governance", "blockers",
    "decision", "independent_model_risk_review", "t11_accepted", "t12_accepted",
    "t13_accepted", "live_trading_authorized", "limitations", "pack_sha256",
}
LIMITATIONS = (
    "process-level synthetic fixture or caller-supplied records; not independent replication",
    "no blinded holdout and no independent leakage review",
    "cost bps are assumptions, not venue, impact, or borrow calibration",
    "the risk proposal is pending and is not enforced by the paper gateway",
    "a valid pack is not model-risk approval and does not accept T11, T12, or T13",
    "live trading is not authorized",
)


def _sealed(record: dict, field: str) -> dict:
    if not isinstance(record, dict) or field not in record:
        raise ValueError("review_pack_record_incomplete")
    body = {key: value for key, value in record.items() if key != field}
    if digest(body) != record[field]:
        raise ValueError("review_pack_record_digest_mismatch")
    return record


def _safety(pack: dict) -> None:
    if (
        pack.get("schema") != SCHEMA
        or pack.get("evidence_class") != EVIDENCE_CLASS
        or pack.get("vendor_rights_claimed") is not False
        or type(pack.get("worktree_clean")) is not bool
        or pack.get("decision") != "pending"
        or pack.get("independent_model_risk_review") != "PENDING"
        or pack.get("t11_accepted") is not False
        or pack.get("t12_accepted") is not False
        or pack.get("t13_accepted") is not False
        or pack.get("live_trading_authorized") is not False
        or pack.get("blockers") != [dict(item) for item in BLOCKERS]
        or pack.get("limitations") != list(LIMITATIONS)
    ):
        raise ValueError("review_pack_safety_flags_invalid")
    if not isinstance(pack.get("commit_sha"), str) or not SHA40.fullmatch(pack["commit_sha"]):
        raise ValueError("review_pack_commit_invalid")


def check_review_pack(pack: object) -> dict:
    """Validate the pack shape. Never reports an independent review as verified."""
    rejected = {
        "pack_valid": False,
        "independent_review_verified": False,
        "t11_accepted": False,
        "t12_accepted": False,
        "t13_accepted": False,
        "gates_accepted": False,
        "live_trading_authorized": False,
    }
    if not isinstance(pack, dict) or set(pack) != FIELDS:
        return {**rejected, "failures": ["invalid_top_level_shape"]}
    failures: list[str] = []
    try:
        _safety(pack)
    except ValueError as exc:
        failures.append(str(exc))
    expected = pack.get("pack_sha256")
    body = {key: value for key, value in pack.items() if key != "pack_sha256"}
    if not isinstance(expected, str) or digest(body) != expected:
        failures.append("pack_digest_mismatch")
    try:
        lineage = _sealed(pack.get("lineage"), "lineage_sha256")
        report = _sealed(pack.get("walk_forward_report"), "report_sha256")
        governance = _sealed(pack.get("risk_governance"), "governance_sha256")
    except ValueError as exc:
        failures.append(str(exc))
        lineage = report = governance = None
    if lineage and report and governance and (
        pack["lineage_sha256"] != lineage["lineage_sha256"]
        or pack["report_sha256"] != report["report_sha256"]
        or pack["governance_sha256"] != governance["governance_sha256"]
        or pack["snapshot_sha256"] != lineage["snapshot_sha256"]
        or pack["artifact_sha256"] != lineage["artifact_sha256"]
        or report.get("lineage_sha256") != lineage["lineage_sha256"]
        or governance.get("lineage_sha256") != lineage["lineage_sha256"]
        or governance.get("report_sha256") != report["report_sha256"]
        or governance.get("approver") is not None
        or governance.get("independent_risk_approval") is not False
        or report.get("blinded_holdout") is not False
        or report.get("t12_accepted") is not False
        or lineage.get("t11_accepted") is not False
        or lineage.get("live_trading_authorized") is not False
    ):
        failures.append("review_pack_binding_mismatch")
    return {
        "pack_valid": not failures,
        "failures": failures,
        "independent_review_verified": False,
        "t11_accepted": False,
        "t12_accepted": False,
        "t13_accepted": False,
        "gates_accepted": False,
        "live_trading_authorized": False,
        "evidence_class": EVIDENCE_CLASS if not failures else None,
    }


def _synthetic_rows(db: Database) -> tuple[dict, list]:
    store = FeatureStore(db)
    joins = []
    for index in range(17):
        as_of = 1_000 + index * 100
        store.put("x", "BTC", as_of, as_of, float(index), f"{index:064x}")
        joins.append({"entity": "BTC", "as_of_ms": as_of})
    snapshot = store.create_snapshot(
        "snap-review", "alice", {"feature_names": ["x"], "joins": joins}
    )["snapshot"]
    labels = [
        {"target": 0.01 + 0.001 * row["values"][0], "label_available_ms": row["as_of_ms"] + 50}
        for row in snapshot["rows"]
    ]
    return snapshot, labels


def build_synthetic_review_pack(*, commit_sha: str, worktree_clean: bool) -> dict:
    """Build a deterministic fixture pack in a temporary database.

    The fixture is synthetic. It does not use vendor data and it does not
    accept a release gate.
    """
    if not isinstance(commit_sha, str) or not SHA40.fullmatch(commit_sha):
        raise ValueError("review_pack_commit_invalid")
    if type(worktree_clean) is not bool:
        raise ValueError("review_pack_worktree_flag_invalid")
    with tempfile.TemporaryDirectory(prefix="osiris-review-pack-") as folder:
        db = Database(str(Path(folder) / "review.db"))
        snapshot, labels = _synthetic_rows(db)
        freeze_model_feature_lineage(
            db, snapshot=snapshot, labels=labels, model_id="ridge-review",
            frozen_by="researcher", holdout=4,
        )
        lineage = verify_frozen_lineage(db, "ridge-review")
        report = run_leakage_adjusted_walk_forward(
            db, model_id="ridge-review", snapshot=snapshot, labels=labels,
            holdout=4, frozen_by="researcher",
        )
        limits = {
            "max_order_notional": 1000.0,
            "max_position_notional": 5000.0,
            "max_gross_exposure": 10000.0,
            "max_daily_loss": 250.0,
            "max_strategy_risk_budget": 2000.0,
            "max_concentration": 0.25,
            "max_drawdown_stop": 0.1,
        }
        governance = propose_risk_governance(
            db, proposed_by="researcher", model_id="ridge-review", report=report,
            limits=limits, exception_policy=EXCEPTION_POLICY,
        )["governance"]
    pack = {
        "schema": SCHEMA,
        "commit_sha": commit_sha,
        "evidence_class": EVIDENCE_CLASS,
        "vendor_rights_claimed": False,
        "worktree_clean": worktree_clean,
        "lineage_sha256": lineage["lineage_sha256"],
        "report_sha256": report["report_sha256"],
        "governance_sha256": governance["governance_sha256"],
        "snapshot_sha256": lineage["snapshot_sha256"],
        "artifact_sha256": lineage["artifact_sha256"],
        "lineage": lineage,
        "walk_forward_report": report,
        "risk_governance": governance,
        "blockers": [dict(item) for item in BLOCKERS],
        "decision": "pending",
        "independent_model_risk_review": "PENDING",
        "t11_accepted": False,
        "t12_accepted": False,
        "t13_accepted": False,
        "live_trading_authorized": False,
        "limitations": list(LIMITATIONS),
    }
    pack["pack_sha256"] = digest(pack)
    checked = check_review_pack(pack)
    if not checked["pack_valid"] or checked["independent_review_verified"] or checked["gates_accepted"]:
        raise RuntimeError("synthetic_review_pack_contract_failed")
    return pack


def pack_bytes(pack: dict) -> bytes:
    return (json.dumps(pack, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def file_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()
