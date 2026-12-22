"""Issue #369: unsigned / self-signed / evidence-free promotion fails closed.

Synthetic fixture only. A passing promotion here is a mechanics check with
a test key; it is not an independent model-risk approval, not a blinded
holdout, and never authorizes live trading.
"""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from osiris_api.control_plane.custody import sign_bundle
from osiris_api.control_plane.database import Database
from osiris_api.control_plane.features import FeatureStore
from osiris_api.control_plane.models import ModelService, model_inventory
from osiris_api.model_feature_lineage import freeze_model_feature_lineage
from osiris_api.model_oos_harness import run_leakage_adjusted_walk_forward
from osiris_api.model_risk_governance import EXCEPTION_POLICY, propose_risk_governance

LIMITS = {
    "max_order_notional": 1_000.0,
    "max_position_notional": 5_000.0,
    "max_gross_exposure": 10_000.0,
    "max_daily_loss": 250.0,
    "max_strategy_risk_budget": 2_000.0,
    "max_concentration": 0.25,
    "max_drawdown_stop": 0.1,
}
NOW = 1_800_000_000_000
DAY = 24 * 60 * 60 * 1000


def _prepare(tmp_path, *, governance=True):
    db = Database(str(tmp_path / "promo.db"))
    store = FeatureStore(db)
    joins = []
    for index in range(17):
        as_of = 1_000 + index * 100
        store.put("x", "BTC", as_of, as_of, float(index), f"{index:064x}")
        joins.append({"entity": "BTC", "as_of_ms": as_of})
    snapshot = store.create_snapshot(
        "snap-promo", "alice", {"feature_names": ["x"], "joins": joins}
    )["snapshot"]
    labels = [
        {"target": 0.01 + 0.001 * row["values"][0], "label_available_ms": row["as_of_ms"] + 50}
        for row in snapshot["rows"]
    ]
    lineage = freeze_model_feature_lineage(
        db, snapshot=snapshot, labels=labels, model_id="ridge-promo",
        frozen_by="model-author", holdout=4,
    )["lineage"]
    report = run_leakage_adjusted_walk_forward(
        db, model_id="ridge-promo", snapshot=snapshot, labels=labels,
        train_min=8, test_size=4, cost_bps=(0, 10, 25), holdout=4,
        frozen_by="model-author",
    )
    record = None
    if governance:
        record = propose_risk_governance(
            db, proposed_by="risk-proposer", model_id="ridge-promo",
            report=report, limits=LIMITS, exception_policy=EXCEPTION_POLICY,
        )["governance"]
    return db, lineage, report, record


def _decision(lineage, report, record, **overrides):
    decision = {
        "alias": "champion",
        "model_id": "ridge-promo",
        "artifact_sha256": lineage["artifact_sha256"],
        "previous_version": 0,
        "scope": "paper-research",
        "decision": "approved_paper_research",
        "reviewer_id": "independent-reviewer",
        "lineage_sha256": lineage["lineage_sha256"],
        "report_sha256": report["report_sha256"],
        "governance_sha256": record["governance_sha256"] if record else "0" * 64,
        "issued_at_ms": NOW - DAY,
        "expires_at_ms": NOW + 30 * DAY,
    }
    decision.update(overrides)
    return decision


def _signed(decision, key=None):
    key = key or Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return sign_bundle(decision, key), public


def test_independent_evidence_bound_promotion_and_resolution(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    bundle, public = _signed(_decision(lineage, report, record))
    result = ModelService(db).promote(bundle, public, now_ms=NOW)
    assert result["reviewer_id"] == "independent-reviewer"
    assert result["live_trading_authorized"] is False
    resolved = ModelService(db).resolve_alias("champion", now_ms=NOW)
    assert resolved["model_id"] == "ridge-promo"
    predicted = ModelService(db).predict_promoted("champion", [3.0], now_ms=NOW)
    assert predicted["live_execution"] is False
    inventory = model_inventory(db, now_ms=NOW)
    assert inventory["model_count"] == 1
    row = inventory["models"][0]
    assert row["promoted"] is True
    assert row["frozen_by"] == "model-author"
    assert row["governance_proposed_by"] == "risk-proposer"
    assert row["independent_model_approval"] is False
    assert inventory["live_trading_authorized"] is False


def test_legacy_decision_without_evidence_binding_is_refused(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    legacy = {
        "alias": "champion", "model_id": "ridge-promo",
        "artifact_sha256": lineage["artifact_sha256"],
        "previous_version": 0, "scope": "paper-research",
    }
    bundle, public = _signed(legacy)
    with pytest.raises(ValueError, match="signed_paper_research_model_decision_required"):
        ModelService(db).promote(bundle, public, now_ms=NOW)


@pytest.mark.parametrize("reviewer", ["model-author", "risk-proposer"])
def test_author_or_proposer_cannot_sign_off(tmp_path, reviewer):
    db, lineage, report, record = _prepare(tmp_path)
    bundle, public = _signed(_decision(lineage, report, record, reviewer_id=reviewer))
    with pytest.raises(ValueError, match="model_reviewer_not_independent"):
        ModelService(db).promote(bundle, public, now_ms=NOW)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"report_sha256": "0" * 64}, "evidence_binding_mismatch"),
        ({"lineage_sha256": "0" * 64}, "evidence_binding_mismatch"),
        ({"governance_sha256": "0" * 64}, "evidence_binding_mismatch"),
        ({"expires_at_ms": NOW - 1}, "expired_or_invalid"),
        ({"issued_at_ms": NOW + DAY}, "expired_or_invalid"),
        ({"expires_at_ms": NOW + 91 * DAY}, "expired_or_invalid"),
        ({"decision": "approved_live"}, "decision_required"),
        ({"scope": "live"}, "decision_required"),
    ],
)
def test_unbound_expired_or_wrong_scope_decisions_fail_closed(tmp_path, overrides, match):
    db, lineage, report, record = _prepare(tmp_path)
    bundle, public = _signed(_decision(lineage, report, record, **overrides))
    with pytest.raises(ValueError, match=match):
        ModelService(db).promote(bundle, public, now_ms=NOW)


def test_promotion_without_governance_record_fails_closed(tmp_path):
    db, lineage, report, record = _prepare(tmp_path, governance=False)
    bundle, public = _signed(_decision(lineage, report, record))
    with pytest.raises(ValueError, match="risk_governance_missing"):
        ModelService(db).promote(bundle, public, now_ms=NOW)


def test_wrong_signing_key_fails_closed(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    bundle, _ = _signed(_decision(lineage, report, record))
    _, other_public = _signed(_decision(lineage, report, record))
    with pytest.raises(ValueError, match="evidence_signature_invalid"):
        ModelService(db).promote(bundle, other_public, now_ms=NOW)


def test_expired_signoff_no_longer_resolves_or_predicts(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    bundle, public = _signed(_decision(lineage, report, record))
    ModelService(db).promote(bundle, public, now_ms=NOW)
    later = NOW + 31 * DAY
    with pytest.raises(ValueError, match="expired_or_invalid"):
        ModelService(db).resolve_alias("champion", now_ms=later)
    with pytest.raises(ValueError, match="expired_or_invalid"):
        ModelService(db).predict_promoted("champion", [3.0], now_ms=later)
    row = model_inventory(db, now_ms=later)["models"][0]
    assert row["promoted"] is False
    assert row["aliases"][0]["signoff_currently_valid"] is False


def test_unpromoted_model_inventory_is_honest(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    row = model_inventory(db, now_ms=NOW)["models"][0]
    assert row["artifact_verified"] is True
    assert row["lineage_verified"] is True
    assert row["governance_verified"] is True
    assert row["promoted"] is False
    assert row["aliases"] == []
    with pytest.raises(ValueError, match="model_alias_not_found"):
        ModelService(db).resolve_alias("champion", now_ms=NOW)


def test_oos_report_carries_cost_matched_baselines(tmp_path):
    db, lineage, report, record = _prepare(tmp_path)
    assert report["baseline_rule"].startswith("always_long")
    for key in ("0", "10", "25"):
        baseline = report["baselines"][key]
        assert baseline["always_flat_net_return"] == 0.0
        assert baseline["strategy_minus_always_long"] == pytest.approx(
            report["aggregate"][key]["net_return"] - baseline["always_long_net_return"]
        )
        # Always-long pays entry + terminal liquidation in every fold.
        assert baseline["always_long_unit_turnover"] == 2 * report["fold_count"]
    for fold in report["folds"]:
        assert fold["baselines"]["always_flat_net_return"] == 0.0
        assert set(fold["baselines"]["always_long"]) == {"0", "10", "25"}
