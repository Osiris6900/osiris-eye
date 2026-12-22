"""Freeze a ridge artifact to one verified point-in-time feature snapshot.

This is a process-level research record for issue #369 (gate T11). It binds
hashes. It does not accept a release gate, review leakage independently, blind
a holdout, or authorize live execution.

Training rows are built only from a digest-checked feature snapshot. A label
must become available strictly after the decision by ``label_gap_ms``. The
optional reserved tail is excluded from fitting. Whether the caller withheld
those labels is recorded; this process cannot certify that an independent
party blinded them.
"""
from __future__ import annotations

import math
import tempfile
from pathlib import Path

from .control_plane.database import MAX_SQLITE_INTEGER, Database, digest, identifier
from .control_plane.features import FeatureStore
from .control_plane.models import ModelService

SCHEMA = "osiris.frozen_model_feature_lineage.v1"
COLLECTION = "model-feature-lineage"
EVIDENCE_CLASS = "process_level_snapshot_binding"
LABEL_POLICY = "label_available_strictly_after_decision_by_gap"


def _snapshot_rows(snapshot: dict) -> tuple[dict, list[dict]]:
    checked = FeatureStore._validated_snapshot(snapshot)
    rows = list(checked["rows"])
    entities = {row["entity"] for row in rows}
    if len(entities) != 1:
        raise ValueError("single_entity_snapshot_required")
    times = [row["as_of_ms"] for row in rows]
    if times != sorted(times) or len(set(times)) != len(times):
        raise ValueError("snapshot_times_not_strictly_increasing")
    return checked, rows


def _finite_target(value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError("invalid_label")
    if not math.isfinite(value) or abs(value) > 1e12:
        raise ValueError("nonfinite_label")
    return float(value)


def _training_row(row: dict, label: object, *, label_gap_ms: int) -> dict:
    if not isinstance(label, dict) or set(label) != {"target", "label_available_ms"}:
        raise ValueError("invalid_label")
    available_label = label["label_available_ms"]
    if type(available_label) is not int:
        raise ValueError("invalid_label")
    try:
        feature_available = max(feature["available_ms"] for feature in row["features"].values())
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid_feature_snapshot") from exc
    if type(feature_available) is not int:
        raise ValueError("invalid_feature_snapshot")
    if feature_available > row["as_of_ms"]:
        raise ValueError("feature_available_after_decision")
    if row["as_of_ms"] > MAX_SQLITE_INTEGER - label_gap_ms:
        raise ValueError("label_gap_overflow")
    if available_label < row["as_of_ms"] + label_gap_ms or available_label > MAX_SQLITE_INTEGER:
        raise ValueError("label_known_before_gap")
    return {
        "event_ms": row["as_of_ms"],
        "available_ms": feature_available,
        "label_available_ms": available_label,
        "features": list(row["values"]),
        "target": _finite_target(label["target"]),
    }


def build_training_rows(
    snapshot: dict,
    labels: object,
    *,
    label_gap_ms: int = 1,
    reserve_tail: int = 0,
) -> dict:
    """Return trainable rows and the hashes that freeze their label alignment."""
    if type(label_gap_ms) is not int or label_gap_ms < 1:
        raise ValueError("label_gap_must_be_positive")
    if type(reserve_tail) is not int or reserve_tail < 0:
        raise ValueError("invalid_reserve_tail")
    checked, rows = _snapshot_rows(snapshot)
    if not isinstance(labels, list) or len(labels) != len(rows):
        raise ValueError("label_alignment_required")
    if reserve_tail >= len(rows):
        raise ValueError("reserve_tail_exceeds_snapshot")
    trainable_end = len(rows) - reserve_tail
    training = [
        _training_row(row, label, label_gap_ms=label_gap_ms)
        for row, label in zip(rows[:trainable_end], labels[:trainable_end])
    ]
    reserved_visible = False
    for row, label in zip(rows[trainable_end:], labels[trainable_end:]):
        if label == {"withheld": True}:
            continue
        _training_row(row, label, label_gap_ms=label_gap_ms)
        reserved_visible = True
    return {
        "snapshot": checked,
        "rows": training,
        "feature_names": list(checked["feature_names"]),
        "labels_sha256": digest(labels),
        "training_rows_sha256": digest(training),
        "reserved_row_count": reserve_tail,
        "reserved_labels_visible_to_freezer": reserved_visible,
    }


def _request_fingerprint(
    built: dict,
    *,
    model_id: str,
    frozen_by: str,
    holdout: int,
    ridge: float,
    label_gap_ms: int,
    reserve_tail: int,
) -> str:
    return digest(
        {
            "model_id": model_id,
            "frozen_by": frozen_by,
            "snapshot_sha256": built["snapshot"]["snapshot_sha256"],
            "labels_sha256": built["labels_sha256"],
            "feature_names": built["feature_names"],
            "holdout": holdout,
            "ridge": ridge,
            "label_gap_ms": label_gap_ms,
            "reserve_tail": reserve_tail,
        }
    )


def _lineage_body(
    built: dict,
    artifact: dict,
    *,
    model_id: str,
    frozen_by: str,
    holdout: int,
    ridge: float,
    label_gap_ms: int,
    reserve_tail: int,
    fingerprint: str,
) -> dict:
    if artifact["feature_names"] != built["feature_names"]:
        raise ValueError("feature_name_lineage_mismatch")
    if artifact["dataset_sha256"] != built["training_rows_sha256"]:
        raise ValueError("training_rows_lineage_mismatch")
    snapshot = built["snapshot"]
    return {
        "schema": SCHEMA,
        "model_id": model_id,
        "frozen_by": frozen_by,
        "snapshot_id": snapshot["snapshot_id"],
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "snapshot_dataset_sha256": snapshot["dataset_sha256"],
        "feature_names": built["feature_names"],
        "feature_policy": snapshot["policy"],
        "label_gap_ms": label_gap_ms,
        "label_policy": LABEL_POLICY,
        "reserve_tail": reserve_tail,
        "reserved_tail_scored": False,
        "reserved_row_count": built["reserved_row_count"],
        "reserved_labels_visible_to_freezer": built["reserved_labels_visible_to_freezer"],
        "blinded_holdout": False,
        "training_row_count": len(built["rows"]),
        "training_rows_sha256": built["training_rows_sha256"],
        "labels_sha256": built["labels_sha256"],
        "holdout_rows": holdout,
        "ridge": ridge,
        "artifact_sha256": artifact["artifact_sha256"],
        "request_fingerprint": fingerprint,
        "evidence_class": EVIDENCE_CLASS,
        "independent_model_approval": False,
        "independent_leakage_review": False,
        "t11_accepted": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }


_RECORD_FIELDS = {
    "schema", "model_id", "frozen_by", "snapshot_id", "snapshot_sha256",
    "snapshot_dataset_sha256", "feature_names", "feature_policy",
    "label_gap_ms", "label_policy", "reserve_tail", "reserved_tail_scored",
    "reserved_row_count", "reserved_labels_visible_to_freezer",
    "blinded_holdout", "training_row_count", "training_rows_sha256",
    "labels_sha256", "holdout_rows", "ridge", "artifact_sha256",
    "request_fingerprint", "evidence_class", "independent_model_approval",
    "independent_leakage_review", "t11_accepted", "live_execution",
    "live_trading_authorized", "lineage_sha256",
}
_HEX64 = set("0123456789abcdef")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX64


def _verified_record(item: dict | None) -> dict:
    if not item or item.get("version") != 1 or not isinstance(item.get("value"), dict):
        raise ValueError("lineage_missing")
    record = dict(item["value"])
    expected = record.pop("lineage_sha256", None)
    if expected != digest(record):
        raise ValueError("lineage_tampered")
    record["lineage_sha256"] = expected
    # The digest is unkeyed: a resealed record missing fields used to
    # escape as KeyError (500) from _assert_model_matches, and extra
    # fields / mistyped counts were served as frozen lineage. Require
    # the exact shape freeze_model_feature_lineage writes.
    try:
        identifier(record["model_id"])
        identifier(record["frozen_by"])
        identifier(record["snapshot_id"])
        names_ok = isinstance(record["feature_names"], list) and bool(
            record["feature_names"]) and all(
            identifier(name) for name in record["feature_names"])
    except (KeyError, TypeError, ValueError):
        names_ok = False
    if (
        set(record) != _RECORD_FIELDS
        or not names_ok
        or len(set(record["feature_names"])) != len(record["feature_names"])
        or record.get("schema") != SCHEMA
        or record.get("evidence_class") != EVIDENCE_CLASS
        or record.get("label_policy") != LABEL_POLICY
        or not isinstance(record.get("feature_policy"), str)
        or not record["feature_policy"]
        or not _is_sha256(record.get("snapshot_sha256"))
        or not _is_sha256(record.get("snapshot_dataset_sha256"))
        or not _is_sha256(record.get("training_rows_sha256"))
        or not _is_sha256(record.get("labels_sha256"))
        or not _is_sha256(record.get("artifact_sha256"))
        or not _is_sha256(record.get("request_fingerprint"))
        or type(record.get("label_gap_ms")) is not int
        or record["label_gap_ms"] < 1
        or type(record.get("reserve_tail")) is not int
        or record["reserve_tail"] < 0
        or record.get("reserved_row_count") != record["reserve_tail"]
        or type(record.get("training_row_count")) is not int
        or not 12 <= record["training_row_count"] <= 10000
        or type(record.get("holdout_rows")) is not int
        or not 2 <= record["holdout_rows"] <= record["training_row_count"] // 2
        or type(record.get("ridge")) not in (int, float)
        or not math.isfinite(record["ridge"]) or record["ridge"] <= 0
        or type(record.get("reserved_labels_visible_to_freezer")) is not bool
        or record.get("blinded_holdout") is not False
        or record.get("reserved_tail_scored") is not False
        or record.get("independent_model_approval") is not False
        or record.get("independent_leakage_review") is not False
        or record.get("t11_accepted") is not False
        or record.get("live_execution") is not False
        or record.get("live_trading_authorized") is not False
    ):
        raise ValueError("lineage_safety_flags_invalid")
    return record


def _assert_model_matches(db: Database, record: dict) -> None:
    artifact = ModelService.verified_artifact(db, record["model_id"])
    if artifact["artifact_sha256"] != record["artifact_sha256"]:
        raise ValueError("artifact_lineage_mismatch")
    if artifact["dataset_sha256"] != record["training_rows_sha256"]:
        raise ValueError("training_rows_lineage_mismatch")
    if artifact["feature_names"] != record["feature_names"]:
        raise ValueError("feature_name_lineage_mismatch")
    if artifact.get("live_execution") is not False or artifact.get("independent_model_approval") is not False:
        raise ValueError("artifact_safety_flags_invalid")
    snapshot = FeatureStore(db).get_snapshot(record["snapshot_id"])
    if snapshot is None or snapshot["snapshot_sha256"] != record["snapshot_sha256"]:
        raise ValueError("snapshot_lineage_mismatch")
    if snapshot["dataset_sha256"] != record["snapshot_dataset_sha256"]:
        raise ValueError("snapshot_lineage_mismatch")


def verify_frozen_lineage(db: Database, model_id: str) -> dict:
    """Reload the frozen record and reject a rewritten snapshot, artifact, or body."""
    record = _verified_record(db.get(COLLECTION, identifier(model_id)))
    if record["model_id"] != identifier(model_id):
        raise ValueError("lineage_tampered")
    _assert_model_matches(db, record)
    return record


def _replay_or_conflict(db: Database, model_id: str, fingerprint: str) -> dict | None:
    item = db.get(COLLECTION, model_id)
    if item is None:
        return None
    record = _verified_record(item)
    if record["request_fingerprint"] != fingerprint or record["model_id"] != model_id:
        raise ValueError("frozen_lineage_conflict")
    _assert_model_matches(db, record)
    return record


def freeze_model_feature_lineage(
    db: Database,
    *,
    snapshot: dict,
    labels: list,
    model_id: str,
    frozen_by: str,
    holdout: int,
    ridge: float = 1e-3,
    label_gap_ms: int = 1,
    reserve_tail: int = 0,
) -> dict:
    """Train once from the snapshot and store an immutable lineage record.

    An identical request replays the stored record. A different request for the
    same model id is rejected. The fitted artifact stays research-only.
    """
    model_id = identifier(model_id)
    frozen_by = identifier(frozen_by)
    if type(holdout) is not int:
        raise ValueError("invalid_training_configuration")
    if type(ridge) not in (int, float) or not math.isfinite(ridge) or ridge <= 0:
        raise ValueError("invalid_training_configuration")
    built = build_training_rows(snapshot, labels, label_gap_ms=label_gap_ms, reserve_tail=reserve_tail)
    if not 12 <= len(built["rows"]) <= 10000 or not 2 <= holdout <= len(built["rows"]) // 2:
        raise ValueError("insufficient_frozen_rows")
    fingerprint = _request_fingerprint(
        built,
        model_id=model_id,
        frozen_by=frozen_by,
        holdout=holdout,
        ridge=ridge,
        label_gap_ms=label_gap_ms,
        reserve_tail=reserve_tail,
    )
    existing = _replay_or_conflict(db, model_id, fingerprint)
    if existing is not None:
        return {"lineage": existing, "replayed": True, "live_execution": False}
    if db.get("models", model_id) is not None:
        raise ValueError("model_id_already_used")
    try:
        artifact = ModelService(db).train(
            model_id,
            built["rows"],
            holdout=holdout,
            ridge=ridge,
            feature_names=built["feature_names"],
        )
    except ValueError as exc:
        if str(exc) != "version_conflict":
            raise
        raced = _replay_or_conflict(db, model_id, fingerprint)
        if raced is None:
            raise ValueError("frozen_lineage_concurrent_write_failed") from None
        return {"lineage": raced, "replayed": True, "live_execution": False}
    record = _lineage_body(
        built,
        artifact,
        model_id=model_id,
        frozen_by=frozen_by,
        holdout=holdout,
        ridge=ridge,
        label_gap_ms=label_gap_ms,
        reserve_tail=reserve_tail,
        fingerprint=fingerprint,
    )
    record["lineage_sha256"] = digest(record)
    try:
        version = db.put(COLLECTION, model_id, record)
    except ValueError as exc:
        if str(exc) != "version_conflict":
            raise
        raced = _replay_or_conflict(db, model_id, fingerprint)
        if raced is None:
            raise ValueError("frozen_lineage_concurrent_write_failed") from None
        return {"lineage": raced, "replayed": True, "live_execution": False}
    if version != 1:
        raise ValueError("lineage_tampered")
    return {"lineage": verify_frozen_lineage(db, model_id), "replayed": False, "live_execution": False}


def reproduce_frozen_lineage(
    db: Database,
    *,
    snapshot: dict,
    labels: list,
    model_id: str,
    frozen_by: str,
    holdout: int,
    ridge: float = 1e-3,
    label_gap_ms: int = 1,
    reserve_tail: int = 0,
) -> dict:
    """Refit on a scratch database and compare artifact hashes.

    A match shows this process can repeat the fit. It is not an independent
    replication and it does not accept T11.
    """
    record = verify_frozen_lineage(db, model_id)
    built = build_training_rows(snapshot, labels, label_gap_ms=label_gap_ms, reserve_tail=reserve_tail)
    fingerprint = _request_fingerprint(
        built,
        model_id=identifier(model_id),
        frozen_by=identifier(frozen_by),
        holdout=holdout,
        ridge=ridge,
        label_gap_ms=label_gap_ms,
        reserve_tail=reserve_tail,
    )
    if fingerprint != record["request_fingerprint"] or built["training_rows_sha256"] != record["training_rows_sha256"]:
        return {
            "reproduced": False,
            "reason": "inputs_do_not_match_frozen_lineage",
            "live_execution": False,
            "independent_model_approval": False,
            "t11_accepted": False,
        }
    with tempfile.TemporaryDirectory() as tmp:
        artifact = ModelService(Database(str(Path(tmp) / "reproduce.db"))).train(
            model_id,
            built["rows"],
            holdout=holdout,
            ridge=ridge,
            feature_names=built["feature_names"],
        )
    return {
        "reproduced": artifact["artifact_sha256"] == record["artifact_sha256"],
        "expected_artifact_sha256": record["artifact_sha256"],
        "actual_artifact_sha256": artifact["artifact_sha256"],
        "evidence_class": EVIDENCE_CLASS,
        "live_execution": False,
        "independent_model_approval": False,
        "t11_accepted": False,
    }
