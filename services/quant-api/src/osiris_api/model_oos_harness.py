"""Leakage-adjusted walk-forward on a frozen feature snapshot.

Process-level research diagnostic for issue #369 (gate T12). Each fold refits
the existing ridge trainer on rows whose labels were available strictly before
the test window, then applies an explicit turnover cost. The reserved snapshot
tail is not scored.

Costs are caller-supplied assumptions. Impact, borrow, and quoted spread are
not modeled. Nothing here is a blinded holdout, an independent leakage review,
or acceptance of T12. Live execution stays unauthorized.
"""
from __future__ import annotations

import math
import tempfile
from pathlib import Path

from .control_plane.database import Database, digest
from .control_plane.models import ModelService
from .model_feature_lineage import build_training_rows, verify_frozen_lineage

SCHEMA = "osiris.leakage_adjusted_oos.v1"
EVIDENCE_CLASS = "process_level_walk_forward"
POSITION_RULE = "long_one_if_prediction_positive_else_flat"
PURGE = "drop_train_rows_whose_label_is_available_at_or_after_test_start"


def _schedule(cost_bps: object) -> list[int]:
    if not isinstance(cost_bps, (list, tuple)) or not 1 <= len(cost_bps) <= 4:
        raise ValueError("invalid_cost_schedule")
    if any(type(value) is not int or not 0 <= value <= 10_000 for value in cost_bps):
        raise ValueError("invalid_cost_schedule")
    if list(cost_bps) != sorted(set(cost_bps)):
        raise ValueError("invalid_cost_schedule")
    return list(cost_bps)


def _configuration(train_min: object, test_size: object, ridge: object) -> tuple[int, int, float]:
    if type(train_min) is not int or type(test_size) is not int or not 8 <= train_min <= 5_000:
        raise ValueError("invalid_walk_forward_configuration")
    if not 2 <= test_size <= train_min or train_min + test_size < 12:
        raise ValueError("invalid_walk_forward_configuration")
    if type(ridge) not in (int, float) or not math.isfinite(ridge) or ridge <= 0:
        raise ValueError("invalid_walk_forward_configuration")
    return train_min, test_size, float(ridge)


def _simple_return(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= -1 or value > 10:
        raise ValueError("target_not_simple_return")
    return float(value)


def _fold_costs(decisions: list[dict], cost_bps: int) -> dict:
    """Flat at the fold boundary, long only when the prediction is positive.

    Terminal liquidation is charged on the last interval. The bps figure is an
    assumption per unit of absolute position change, not a venue schedule.
    """
    previous = 0
    gross = 1.0
    net = 1.0
    turnover = 0.0
    fixed_cost = 0.0
    for index, decision in enumerate(decisions):
        position = 1 if decision["prediction"] > 0 else 0
        rebalance = abs(position - previous)
        liquidation = position if index == len(decisions) - 1 else 0
        units = rebalance + liquidation
        fixed = units * cost_bps / 10_000
        gross_factor = 1.0 + position * decision["target"]
        net_factor = gross_factor - fixed
        if not math.isfinite(net_factor) or not 0 < net_factor <= gross_factor:
            raise ValueError("unusable_cost_return")
        gross *= gross_factor
        net *= net_factor
        if not math.isfinite(gross) or not math.isfinite(net):
            # Compounding extreme (but individually valid) returns can
            # overflow to inf; an inf aggregate is not evidence and
            # would only fail later as an opaque digest error.
            raise ValueError("unusable_cost_return")
        turnover += units
        fixed_cost += fixed
        previous = position
    return {
        "gross_return": gross - 1.0,
        "net_return": net - 1.0,
        "unit_turnover": turnover,
        "fixed_cost_sum": fixed_cost,
        "cost_bps_per_unit_turnover": cost_bps,
        "venue_calibrated": False,
        "market_impact_modeled": False,
        "borrow_modeled": False,
    }


def run_leakage_adjusted_walk_forward(
    db: Database,
    *,
    model_id: str,
    snapshot: dict,
    labels: list,
    label_gap_ms: int = 1,
    reserve_tail: int = 0,
    train_min: int = 8,
    test_size: int = 4,
    ridge: float = 1e-3,
    cost_bps: tuple[int, ...] = (0, 10, 25),
    holdout: int = 4,
    frozen_by: str = "researcher",
) -> dict:
    """Refit each non-overlapping test window on the frozen snapshot's rows.

    ``holdout`` and ``frozen_by`` are accepted only to prove the request matches
    the stored lineage. They are not a second approval.
    """
    record = verify_frozen_lineage(db, model_id)
    train_min, test_size, ridge = _configuration(train_min, test_size, ridge)
    costs = _schedule(cost_bps)
    built = build_training_rows(
        snapshot, labels, label_gap_ms=label_gap_ms, reserve_tail=reserve_tail
    )
    if (
        built["labels_sha256"] != record["labels_sha256"]
        or built["snapshot"]["snapshot_sha256"] != record["snapshot_sha256"]
        or built["training_rows_sha256"] != record["training_rows_sha256"]
        or label_gap_ms != record["label_gap_ms"]
        or reserve_tail != record["reserve_tail"]
        or holdout != record["holdout_rows"]
        or ridge != record["ridge"]
        or frozen_by != record["frozen_by"]
    ):
        raise ValueError("oos_inputs_do_not_match_lineage")
    rows = []
    for row in built["rows"]:
        copied = dict(row)
        copied["target"] = _simple_return(row["target"])
        rows.append(copied)
    names = built["feature_names"]
    folds = []
    with tempfile.TemporaryDirectory(prefix="osiris-oos-") as folder:
        service = ModelService(Database(str(Path(folder) / "folds.db")))
        starts = range(train_min + 1, len(rows) - test_size + 1, test_size)
        for start in starts:
            test = rows[start : start + test_size]
            cutoff = test[0]["event_ms"]
            train = [row for row in rows[:start] if row["label_available_ms"] < cutoff]
            purged = [row["event_ms"] for row in rows[:start] if row["label_available_ms"] >= cutoff]
            if len(train) < train_min or any(row["label_available_ms"] >= cutoff for row in train):
                raise ValueError("insufficient_purged_training")
            fitted = [{key: row[key] for key in (
                "event_ms", "available_ms", "label_available_ms", "features", "target"
            )} for row in train + test]
            if len(test) > len(fitted) // 2:
                raise ValueError("invalid_walk_forward_configuration")
            fold_id = "oos-fold-" + str(len(folds))
            artifact = service.train(
                fold_id, fitted, holdout=len(test), ridge=ridge, feature_names=names
            )
            decisions = []
            for row in test:
                prediction = float(service.predict(fold_id, row["features"]))
                if not math.isfinite(prediction):
                    raise ValueError("nonfinite_oos_prediction")
                decisions.append({
                    "event_ms": row["event_ms"],
                    "prediction": prediction,
                    "target": row["target"],
                    "position": 1 if prediction > 0 else 0,
                })
            # Baselines face the identical cost schedule and fold boundaries:
            # always-long pays entry plus terminal liquidation, always-flat
            # earns and pays nothing. Without them a positive net return
            # cannot be distinguished from simply holding the asset.
            always_long = [
                {**decision, "prediction": 1.0, "position": 1} for decision in decisions
            ]
            folds.append({
                "test_start_index": start,
                "test_end_index": start + test_size,
                "holdout_start_ms": cutoff,
                "train_rows": len(train),
                "purged_rows": len(purged),
                "purged_event_ms": purged,
                "training_rows_sha256": digest(fitted[: len(train)]),
                "artifact_sha256": artifact["artifact_sha256"],
                "decisions": decisions,
                "costs": {str(cost): _fold_costs(decisions, cost) for cost in costs},
                "baselines": {
                    "always_long": {
                        str(cost): _fold_costs(always_long, cost) for cost in costs
                    },
                    "always_flat_net_return": 0.0,
                },
            })
    if not folds:
        raise ValueError("insufficient_walk_forward_folds")
    covered = folds[-1]["test_end_index"]
    aggregate = {}
    baseline_aggregate = {}
    for cost in costs:
        key = str(cost)
        equity = 1.0
        baseline_equity = 1.0
        for fold in folds:
            equity *= 1.0 + fold["costs"][key]["net_return"]
            baseline_equity *= 1.0 + fold["baselines"]["always_long"][key]["net_return"]
            if not math.isfinite(equity) or not math.isfinite(baseline_equity):
                raise ValueError("unusable_cost_return")
        aggregate[key] = {
            "net_return": equity - 1.0,
            "unit_turnover": sum(fold["costs"][key]["unit_turnover"] for fold in folds),
            "fixed_cost_sum": sum(fold["costs"][key]["fixed_cost_sum"] for fold in folds),
            "venue_calibrated": False,
        }
        baseline_aggregate[key] = {
            "always_long_net_return": baseline_equity - 1.0,
            "always_long_unit_turnover": sum(
                fold["baselines"]["always_long"][key]["unit_turnover"] for fold in folds
            ),
            "always_flat_net_return": 0.0,
            "strategy_minus_always_long": (equity - 1.0) - (baseline_equity - 1.0),
            "venue_calibrated": False,
        }
    report = {
        "schema": SCHEMA,
        "evidence_class": EVIDENCE_CLASS,
        "model_id": record["model_id"],
        "lineage_sha256": record["lineage_sha256"],
        "frozen_artifact_sha256": record["artifact_sha256"],
        "frozen_holdout_rows": record["holdout_rows"],
        "frozen_holdout_is_not_this_report": True,
        "evaluation": "anchored_refit_each_fold",
        "snapshot_sha256": record["snapshot_sha256"],
        "labels_sha256": record["labels_sha256"],
        "feature_names": names,
        "label_gap_ms": label_gap_ms,
        "label_policy": record["label_policy"],
        "purge": PURGE,
        "position_rule": POSITION_RULE,
        "fold_boundaries": "flat_start_and_terminal_liquidation",
        "non_overlapping_tests": True,
        "train_min_after_purge": train_min,
        "test_size": test_size,
        "step": test_size,
        "ridge": ridge,
        "reserve_tail": reserve_tail,
        "reserved_tail_scored": False,
        "reserved_labels_visible_to_freezer": built["reserved_labels_visible_to_freezer"],
        "blinded_holdout": False,
        "remainder_rows": len(rows) - covered,
        "remainder_scored": False,
        "folds": folds,
        "fold_count": len(folds),
        "cost_assumptions_bps": costs,
        "calibrated_execution_costs": False,
        "market_impact_modeled": False,
        "borrow_modeled": False,
        "in_sample_metrics": "not_reported",
        "aggregate": aggregate,
        "baselines": baseline_aggregate,
        "baseline_rule": "always_long_and_always_flat_same_costs_and_fold_boundaries",
        "independent_leakage_review": False,
        "independent_model_approval": False,
        "t12_accepted": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "limitations": [
            "process-level refits on caller-supplied labels; not an independent replication",
            "purge enforces label time only; it is not an independent leakage review",
            "fixed bps are assumptions, not venue, impact, or borrow calibration",
            "the reserved tail and any unused remainder are unscored and not blinded",
            "no live execution is authorized",
        ],
    }
    report["report_sha256"] = digest(report)
    return report


def reproduce_walk_forward_report(
    db: Database,
    *,
    expected_report: dict,
    model_id: str,
    snapshot: dict,
    labels: list,
    label_gap_ms: int = 1,
    reserve_tail: int = 0,
    train_min: int = 8,
    test_size: int = 4,
    ridge: float = 1e-3,
    cost_bps: tuple[int, ...] = (0, 10, 25),
    holdout: int = 4,
    frozen_by: str = "researcher",
) -> dict:
    """Re-run the walk-forward and compare it to a sealed report exactly.

    A tampered expected report fails closed on its digest. A rerun with
    different inputs or configuration reports ``reproduced`` false
    instead of raising, so a reviewer can see the mismatch. A match
    shows this process repeats the evaluation bit-for-bit; it is not an
    independent replication, not a blinded holdout, and does not accept
    T12 or authorize live trading.
    """
    if not isinstance(expected_report, dict) or expected_report.get("schema") != SCHEMA:
        raise ValueError("oos_report_invalid")
    expected_sha256 = expected_report.get("report_sha256")
    body = {key: value for key, value in expected_report.items() if key != "report_sha256"}
    if not isinstance(expected_sha256, str) or digest(body) != expected_sha256:
        raise ValueError("oos_report_digest_mismatch")
    rerun = run_leakage_adjusted_walk_forward(
        db,
        model_id=model_id,
        snapshot=snapshot,
        labels=labels,
        label_gap_ms=label_gap_ms,
        reserve_tail=reserve_tail,
        train_min=train_min,
        test_size=test_size,
        ridge=ridge,
        cost_bps=cost_bps,
        holdout=holdout,
        frozen_by=frozen_by,
    )
    return {
        "reproduced": rerun == expected_report,
        "expected_report_sha256": expected_sha256,
        "actual_report_sha256": rerun["report_sha256"],
        "fold_count": rerun["fold_count"],
        "evidence_class": EVIDENCE_CLASS,
        "blinded_holdout": False,
        "independent_leakage_review": False,
        "independent_model_approval": False,
        "t12_accepted": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
