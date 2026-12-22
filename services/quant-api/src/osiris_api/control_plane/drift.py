"""Deterministic, immutable model-drift diagnostics and fail-closed quarantine."""

from __future__ import annotations

import bisect
import json
import math

from .database import Database, canonical, digest, identifier
from .features import FeatureStore
from .models import ModelService

REPORTS = "model-drift-reports"
QUARANTINES = "model-quarantines"
RELEASES = "model-quarantine-releases"
POLICY = "snapshot-psi-and-candidate-mse-v2"
LEGACY_POLICY = "snapshot-psi-and-candidate-mse-v1"
PSI_WARNING_THRESHOLD = 0.1
MINIMUM_ROWS = 8
PSI_THRESHOLD = 0.25
MSE_RATIO_THRESHOLD = 2.0
MSE_ABSOLUTE_TOLERANCE = 1e-12


def _sealed(value: object, hash_field: str, error: str) -> dict:
    if not isinstance(value, dict) or hash_field not in value:
        raise ValueError(error)
    body = dict(value)
    expected = body.pop(hash_field)
    if expected != digest(body):
        raise ValueError(error)
    return body


_ALERT_CODES = {"input_drift", "output_drift", "calibration_decay"}
_QUARANTINE_KEYS = {
    "model_id", "report_id", "model_artifact_sha256", "evaluation_as_of_ms",
    "reasons", "active", "independent_review_required", "live_execution",
    "quarantine_sha256",
}
_HEX64 = set("0123456789abcdef")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX64


def _validated_quarantine(value: object, model_id: str) -> dict:
    body = _sealed(value, "quarantine_sha256", "model_quarantine_digest_mismatch")
    reasons = body.get("reasons")
    if (
        set(value) != _QUARANTINE_KEYS
        or body.get("model_id") != model_id
        or body.get("active") is not True
        or not isinstance(reasons, list)
        or not reasons
        or any(reason not in _ALERT_CODES for reason in reasons)
        or len(set(reasons)) != len(reasons)
        or body.get("independent_review_required") is not True
        or body.get("live_execution") is not False
        or not _is_sha256(body.get("model_artifact_sha256"))
        or type(body.get("evaluation_as_of_ms")) is not int
        or body["evaluation_as_of_ms"] < 0
    ):
        raise ValueError("invalid_model_quarantine")
    try:
        identifier(body["report_id"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("invalid_model_quarantine") from None
    return value


def active_quarantine(db: Database, model_id: str) -> dict | None:
    item = db.get(QUARANTINES, identifier(model_id))
    if item is None:
        return None
    return _validated_quarantine(item["value"], model_id)


def _psi(baseline: list[float], candidate: list[float]) -> float:
    if min(len(baseline), len(candidate)) < MINIMUM_ROWS:
        raise ValueError("insufficient_drift_rows")
    if len(set(baseline)) == 1:
        # Degenerate baseline: every decile edge equals the constant, so
        # quantile binning puts an upward-shifted candidate in the same
        # top bin as the baseline and PSI collapses to 0. Compare the
        # equal/not-equal mass instead; any departure is maximal drift.
        constant = baseline[0]
        equal = sum(1 for value in candidate if value == constant) / len(candidate)
        result = 0.0
        for expected, actual in ((1.0, equal), (0.0, 1.0 - equal)):
            expected, actual = max(expected, 1e-6), max(actual, 1e-6)
            result += (actual - expected) * math.log(actual / expected)
        return max(0.0, float(result))
    ordered = sorted(baseline)
    edges = sorted({
        ordered[int(len(ordered) * fraction)]
        for fraction in (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
    })
    baseline_counts = [0] * (len(edges) + 1)
    candidate_counts = [0] * (len(edges) + 1)
    for value in baseline:
        baseline_counts[bisect.bisect_right(edges, value)] += 1
    for value in candidate:
        candidate_counts[bisect.bisect_right(edges, value)] += 1
    result = 0.0
    for expected_count, actual_count in zip(baseline_counts, candidate_counts):
        expected = max(expected_count / len(baseline), 1e-6)
        actual = max(actual_count / len(candidate), 1e-6)
        result += (actual - expected) * math.log(actual / expected)
    return max(0.0, float(result))


def _request(payload: object) -> dict:
    required = {
        "model_id",
        "baseline_snapshot_id",
        "candidate_snapshot_id",
        "candidate_labels",
        "evaluation_as_of_ms",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise ValueError("invalid_drift_payload")
    try:
        request = {
            "model_id": identifier(payload["model_id"]),
            "baseline_snapshot_id": identifier(payload["baseline_snapshot_id"]),
            "candidate_snapshot_id": identifier(payload["candidate_snapshot_id"]),
            "candidate_labels": payload["candidate_labels"],
            "evaluation_as_of_ms": payload["evaluation_as_of_ms"],
        }
    except (TypeError, ValueError):
        raise ValueError("invalid_drift_payload") from None
    if request["baseline_snapshot_id"] == request["candidate_snapshot_id"]:
        raise ValueError("distinct_drift_snapshots_required")
    if type(request["evaluation_as_of_ms"]) is not int or request["evaluation_as_of_ms"] < 0:
        raise ValueError("invalid_drift_evaluation_time")
    labels = request["candidate_labels"]
    if not isinstance(labels, list) or not MINIMUM_ROWS <= len(labels) <= 2000:
        raise ValueError("invalid_drift_labels")
    for label in labels:
        if (
            not isinstance(label, dict)
            or set(label) != {"available_ms", "value"}
            or type(label["available_ms"]) is not int
            or label["available_ms"] < 0
            or type(label["value"]) not in (int, float)
            or not math.isfinite(label["value"])
            or abs(label["value"]) > 1e12
        ):
            raise ValueError("invalid_drift_labels")
    canonical(request)
    return request


def _fingerprint(report_id: str, actor: str, request: dict) -> str:
    return digest({"report_id": report_id, "actor": actor, "request": request})


_REPORT_KEYS = {
    "report_id", "actor", "input_sha256", "policy", "request", "model_id",
    "model_artifact_sha256", "baseline_snapshot_id", "baseline_snapshot_sha256",
    "candidate_snapshot_id", "candidate_snapshot_sha256", "baseline_rows",
    "candidate_rows", "input_drift", "output_drift", "calibration",
    "thresholds", "alerts", "quarantined", "quarantine", "diagnostic_only",
    "independent_model_approval", "live_execution", "report_sha256",
}


def _finite_nonnegative(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1e308 and math.isfinite(value)


def _validated_report(value: object) -> dict:
    # The digest is unkeyed, so a resealed record must also be internally
    # consistent: alerts, flags and quarantine must agree with the metrics
    # and thresholds the report itself claims.
    body = _sealed(value, "report_sha256", "model_drift_report_digest_mismatch")
    try:
        if set(value) != _REPORT_KEYS or body["policy"] not in (POLICY, LEGACY_POLICY):
            raise ValueError("invalid_model_drift_report")
        request = _request(body["request"])
        identifier(body["report_id"]); identifier(body["actor"])
        if (
            body["input_sha256"] != _fingerprint(body["report_id"], body["actor"], request)
            or body["model_id"] != request["model_id"]
            or body["baseline_snapshot_id"] != request["baseline_snapshot_id"]
            or body["candidate_snapshot_id"] != request["candidate_snapshot_id"]
            or not _is_sha256(body["model_artifact_sha256"])
            or not _is_sha256(body["baseline_snapshot_sha256"])
            or not _is_sha256(body["candidate_snapshot_sha256"])
            or body["live_execution"] is not False
            or body["independent_model_approval"] is not False
            or body["diagnostic_only"] is not True
            or body["thresholds"] != {
                "psi": PSI_THRESHOLD,
                "mse_ratio": MSE_RATIO_THRESHOLD,
                "mse_absolute_tolerance": MSE_ABSOLUTE_TOLERANCE,
            }
            or type(body["baseline_rows"]) is not int
            or body["baseline_rows"] < MINIMUM_ROWS
            or type(body["candidate_rows"]) is not int
            or body["candidate_rows"] != len(request["candidate_labels"])
            or body["candidate_rows"] < MINIMUM_ROWS
        ):
            raise ValueError("invalid_model_drift_report")
        warnings = body["policy"] == POLICY
        expected_alerts = []
        if not isinstance(body["input_drift"], list) or not body["input_drift"]:
            raise ValueError("invalid_model_drift_report")
        seen_features = set()
        for metric in body["input_drift"]:
            if (
                not isinstance(metric, dict)
                or set(metric) != {"feature", "psi", "drifted"}
                or not _finite_nonnegative(metric["psi"])
                or metric["drifted"] is not (metric["psi"] > PSI_THRESHOLD)
                or metric["feature"] in seen_features
            ):
                raise ValueError("invalid_model_drift_report")
            identifier(metric["feature"]); seen_features.add(metric["feature"])
            if metric["drifted"]:
                expected_alerts.append(
                    {"code": "input_drift", "feature": metric["feature"], "severity": "critical"})
            elif warnings and metric["psi"] > PSI_WARNING_THRESHOLD:
                expected_alerts.append(
                    {"code": "input_drift", "feature": metric["feature"], "severity": "warning"})
        output = body["output_drift"]
        if (
            not isinstance(output, dict) or set(output) != {"psi", "drifted"}
            or not _finite_nonnegative(output["psi"])
            or output["drifted"] is not (output["psi"] > PSI_THRESHOLD)
        ):
            raise ValueError("invalid_model_drift_report")
        if output["drifted"]:
            expected_alerts.append({"code": "output_drift", "severity": "critical"})
        elif warnings and output["psi"] > PSI_WARNING_THRESHOLD:
            expected_alerts.append({"code": "output_drift", "severity": "warning"})
        calibration = body["calibration"]
        if not isinstance(calibration, dict) or set(calibration) != {
            "candidate_mse", "model_holdout_mse", "model_baseline_mse",
            "candidate_to_holdout_ratio", "decayed",
        } or not all(_finite_nonnegative(calibration[key]) for key in (
            "candidate_mse", "model_holdout_mse", "model_baseline_mse")):
            raise ValueError("invalid_model_drift_report")
        holdout = calibration["model_holdout_mse"]
        expected_ratio = (
            (0.0 if calibration["candidate_mse"] == 0 else None)
            if holdout == 0 else calibration["candidate_mse"] / holdout
        )
        decayed = calibration["candidate_mse"] > max(
            MSE_RATIO_THRESHOLD * holdout, MSE_ABSOLUTE_TOLERANCE)
        if calibration["candidate_to_holdout_ratio"] != expected_ratio \
                or calibration["decayed"] is not decayed:
            raise ValueError("invalid_model_drift_report")
        if decayed:
            expected_alerts.append({"code": "calibration_decay", "severity": "critical"})
        if body["alerts"] != expected_alerts:
            raise ValueError("invalid_model_drift_report")
        quarantine = body["quarantine"]
        if body["quarantined"] is not (quarantine is not None):
            raise ValueError("invalid_model_drift_report")
        if quarantine is not None:
            _validated_quarantine(quarantine, body["model_id"])
            if quarantine["report_id"] == body["report_id"]:
                # Quarantine created by this report must bind this
                # artifact and only this report's critical codes.
                critical_codes = {a["code"] for a in expected_alerts
                                  if a["severity"] == "critical"}
                if quarantine["model_artifact_sha256"] != body["model_artifact_sha256"] \
                        or quarantine["evaluation_as_of_ms"] \
                        != request["evaluation_as_of_ms"] \
                        or not set(quarantine["reasons"]) <= critical_codes:
                    raise ValueError("invalid_model_drift_report")
            elif quarantine["evaluation_as_of_ms"] > request["evaluation_as_of_ms"]:
                # A pre-existing quarantine (possibly bound to a prior
                # artifact of the same model, which it must keep
                # blocking) cannot postdate this evaluation. Previously
                # any artifact mismatch made the stored report unreadable.
                raise ValueError("invalid_model_drift_report")
        elif any(alert["severity"] == "critical" for alert in expected_alerts):
            # A critical alert always quarantines (or finds an existing
            # quarantine); a report claiming otherwise is forged/corrupt.
            raise ValueError("invalid_model_drift_report")
    except (KeyError, TypeError):
        raise ValueError("invalid_model_drift_report") from None
    return value


_RELEASE_KEYS = {
    "release_id", "actor", "input_sha256", "model_id", "reviewer_id",
    "reason", "released_at_ms", "quarantine_report_id",
    "quarantine_sha256", "clean_report_id", "clean_report_sha256",
    "quarantined_artifact_sha256", "clean_artifact_sha256",
    "independent_review_required", "live_execution", "release_sha256",
}


def _validated_release(value: object, release_id: str) -> dict:
    body = _sealed(value, "release_sha256", "model_quarantine_release_digest_mismatch")
    try:
        identifier(body["actor"]); identifier(body["model_id"])
        identifier(body["reviewer_id"]); identifier(body["clean_report_id"])
        identifier(body["quarantine_report_id"])
        reason = body["reason"]
        if (
            set(value) != _RELEASE_KEYS
            or body["release_id"] != release_id
            or body["reviewer_id"] == body["actor"]
            or not isinstance(reason, str)
            or not 1 <= len(reason.strip()) <= 512
            or any(ord(c) < 32 or ord(c) == 127 for c in reason)
            or type(body["released_at_ms"]) is not int
            or body["released_at_ms"] < 0
            or not _is_sha256(body["input_sha256"])
            or not _is_sha256(body["quarantine_sha256"])
            or not _is_sha256(body["clean_report_sha256"])
            or not _is_sha256(body["quarantined_artifact_sha256"])
            or not _is_sha256(body["clean_artifact_sha256"])
            or body["independent_review_required"] is not True
            or body["live_execution"] is not False
        ):
            raise ValueError("invalid_model_quarantine_release")
    except (KeyError, TypeError):
        raise ValueError("invalid_model_quarantine_release") from None
    return value


class ModelDriftMonitor:
    def __init__(self, db: Database):
        self.db = db

    def get(self, report_id: str) -> dict | None:
        item = self.db.get(REPORTS, identifier(report_id))
        return None if item is None else _validated_report(item["value"])

    def quarantine(self, model_id: str) -> dict | None:
        return active_quarantine(self.db, model_id)

    def evaluate(self, report_id: str, actor: str, payload: object) -> dict:
        report_id, actor = identifier(report_id), identifier(actor)
        request = _request(payload)
        input_sha256 = _fingerprint(report_id, actor, request)
        old = self.get(report_id)
        if old is not None:
            if old["input_sha256"] != input_sha256:
                raise ValueError("model_drift_report_id_conflict")
            return {"report": old, "replayed": True, "live_execution": False}

        store = FeatureStore(self.db)
        baseline = store.get_snapshot(request["baseline_snapshot_id"])
        candidate = store.get_snapshot(request["candidate_snapshot_id"])
        if baseline is None or candidate is None:
            raise ValueError("drift_snapshot_not_found")
        artifact = ModelService.verified_artifact(self.db, request["model_id"])
        names = artifact["feature_names"]
        if baseline["feature_names"] != names or candidate["feature_names"] != names:
            raise ValueError("drift_snapshot_feature_order_mismatch")
        baseline_rows, candidate_rows = baseline["rows"], candidate["rows"]
        labels = request["candidate_labels"]
        if min(len(baseline_rows), len(candidate_rows)) < MINIMUM_ROWS:
            raise ValueError("insufficient_drift_rows")
        if len(labels) != len(candidate_rows):
            raise ValueError("drift_label_count_mismatch")
        evaluation_as_of_ms = request["evaluation_as_of_ms"]
        # Drift is baseline -> candidate in time. A candidate window that
        # overlaps or precedes the baseline compares the past against
        # itself and can mint a "clean" report from stale data.
        if min(row["as_of_ms"] for row in candidate_rows) <= max(
                row["as_of_ms"] for row in baseline_rows):
            raise ValueError("drift_candidate_not_after_baseline")
        for row in baseline_rows + candidate_rows:
            if row["as_of_ms"] > evaluation_as_of_ms:
                raise ValueError("drift_snapshot_not_available_at_evaluation")
        for row, label in zip(candidate_rows, labels):
            if not row["as_of_ms"] <= label["available_ms"] <= evaluation_as_of_ms:
                raise ValueError("drift_label_not_available_at_evaluation")

        baseline_vectors = [row["values"] for row in baseline_rows]
        candidate_vectors = [row["values"] for row in candidate_rows]
        baseline_predictions = [
            ModelService.predict_artifact(artifact, vector) for vector in baseline_vectors
        ]
        candidate_predictions = [
            ModelService.predict_artifact(artifact, vector) for vector in candidate_vectors
        ]
        input_metrics = []
        alerts = []
        for index, name in enumerate(names):
            psi = _psi(
                [vector[index] for vector in baseline_vectors],
                [vector[index] for vector in candidate_vectors],
            )
            drifted = psi > PSI_THRESHOLD
            input_metrics.append({"feature": name, "psi": psi, "drifted": drifted})
            if drifted:
                alerts.append({"code": "input_drift", "feature": name, "severity": "critical"})
            elif psi > PSI_WARNING_THRESHOLD:
                alerts.append({"code": "input_drift", "feature": name, "severity": "warning"})
        output_psi = _psi(baseline_predictions, candidate_predictions)
        output_drifted = output_psi > PSI_THRESHOLD
        if output_drifted:
            alerts.append({"code": "output_drift", "severity": "critical"})
        elif output_psi > PSI_WARNING_THRESHOLD:
            alerts.append({"code": "output_drift", "severity": "warning"})
        try:
            candidate_mse = float(
                sum(
                    (prediction - label["value"]) ** 2
                    for prediction, label in zip(candidate_predictions, labels)
                )
                / len(labels)
            )
        except OverflowError:
            # Extreme predictions overflow float ** 2; that is a
            # fail-closed calibration defect, not a 500.
            raise ValueError("drift_calibration_nonfinite") from None
        holdout_mse = artifact["holdout_mse"]
        if not _finite_nonnegative(candidate_mse) or not _finite_nonnegative(holdout_mse) \
                or not _finite_nonnegative(artifact["baseline_mse"]):
            raise ValueError("drift_calibration_nonfinite")
        if holdout_mse == 0:
            calibration_ratio = 0.0 if candidate_mse == 0 else None
        else:
            calibration_ratio = candidate_mse / holdout_mse
        calibration_decayed = candidate_mse > max(
            MSE_RATIO_THRESHOLD * holdout_mse, MSE_ABSOLUTE_TOLERANCE
        )
        if calibration_decayed:
            alerts.append({"code": "calibration_decay", "severity": "critical"})

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND id=?", (REPORTS, report_id)
            ).fetchone()
            if row is not None:
                stored = _validated_report(json.loads(row["body"]))
                if stored["input_sha256"] != input_sha256:
                    raise ValueError("model_drift_report_id_conflict")
                return {"report": stored, "replayed": True, "live_execution": False}
            row = conn.execute(
                "SELECT body FROM cp_documents WHERE collection=? AND id=?",
                (QUARANTINES, request["model_id"]),
            ).fetchone()
            quarantine = (
                None
                if row is None
                else _validated_quarantine(json.loads(row["body"]), request["model_id"])
            )
            critical = [a for a in alerts if a["severity"] == "critical"]
            if quarantine is None and critical:
                quarantine = {
                    "model_id": request["model_id"],
                    "report_id": report_id,
                    "model_artifact_sha256": artifact["artifact_sha256"],
                    "evaluation_as_of_ms": evaluation_as_of_ms,
                    "reasons": list(dict.fromkeys(a["code"] for a in critical)),
                    "active": True,
                    "independent_review_required": True,
                    "live_execution": False,
                }
                quarantine["quarantine_sha256"] = digest(quarantine)
                conn.execute(
                    "INSERT INTO cp_documents VALUES (?,?,?,?)",
                    (QUARANTINES, request["model_id"], 1, canonical(quarantine).decode()),
                )
            report = {
                "report_id": report_id,
                "actor": actor,
                "input_sha256": input_sha256,
                "policy": POLICY,
                "request": request,
                "model_id": request["model_id"],
                "model_artifact_sha256": artifact["artifact_sha256"],
                "baseline_snapshot_id": baseline["snapshot_id"],
                "baseline_snapshot_sha256": baseline["snapshot_sha256"],
                "candidate_snapshot_id": candidate["snapshot_id"],
                "candidate_snapshot_sha256": candidate["snapshot_sha256"],
                "baseline_rows": len(baseline_rows),
                "candidate_rows": len(candidate_rows),
                "input_drift": input_metrics,
                "output_drift": {"psi": output_psi, "drifted": output_drifted},
                "calibration": {
                    "candidate_mse": candidate_mse,
                    "model_holdout_mse": holdout_mse,
                    "model_baseline_mse": artifact["baseline_mse"],
                    "candidate_to_holdout_ratio": calibration_ratio,
                    "decayed": calibration_decayed,
                },
                "thresholds": {
                    "psi": PSI_THRESHOLD,
                    "mse_ratio": MSE_RATIO_THRESHOLD,
                    "mse_absolute_tolerance": MSE_ABSOLUTE_TOLERANCE,
                },
                "alerts": alerts,
                "quarantined": quarantine is not None,
                "quarantine": quarantine,
                "diagnostic_only": True,
                "independent_model_approval": False,
                "live_execution": False,
            }
            report["report_sha256"] = digest(report)
            conn.execute(
                "INSERT INTO cp_documents VALUES (?,?,?,?)",
                (REPORTS, report_id, 1, canonical(report).decode()),
            )
        return {"report": report, "replayed": False, "live_execution": False}
    def release_quarantine(self, release_id: str, actor: str, payload: object) -> dict:
        """Release a quarantine only on later clean evidence + review.

        Quarantine was previously permanent: no path back even after a
        clean re-evaluation, so a remediated model stayed blocked (and a
        stale quarantine bound to an old artifact blocked its successor
        forever). Release requires a drift report evaluated strictly
        after the quarantine with no critical alerts for the same model,
        a reviewer distinct from both the releasing actor and the clean
        report's actor, and a reason. The sealed release record is kept
        immutably; the active quarantine row is removed atomically in
        the same transaction. This records a named review claim; it does
        not fabricate independent approval or authorize live execution.
        """
        release_id, actor = identifier(release_id), identifier(actor)
        required = {"model_id", "clean_report_id", "reviewer_id",
                    "reason", "released_at_ms"}
        if not isinstance(payload, dict) or set(payload) != required:
            raise ValueError("invalid_quarantine_release_payload")
        try:
            model_id = identifier(payload["model_id"])
            clean_report_id = identifier(payload["clean_report_id"])
            reviewer_id = identifier(payload["reviewer_id"])
        except (TypeError, ValueError):
            raise ValueError("invalid_quarantine_release_payload") from None
        reason, released_at_ms = payload["reason"], payload["released_at_ms"]
        if (not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 512
                or any(ord(c) < 32 or ord(c) == 127 for c in reason)
                or type(released_at_ms) is not int or released_at_ms < 0):
            raise ValueError("invalid_quarantine_release_payload")
        if reviewer_id == actor:
            raise ValueError("quarantine_release_separation_of_duties")
        input_sha256 = digest({"release_id": release_id, "actor": actor,
                               "payload": payload})
        with self.db.transaction() as conn:
            def fetch(collection, key):
                row = conn.execute(
                    "SELECT body FROM cp_documents WHERE collection=? AND id=?",
                    (collection, key)).fetchone()
                return None if row is None else json.loads(row["body"])

            prior = fetch(RELEASES, release_id)
            if prior is not None:
                prior = _validated_release(prior, release_id)
                if prior["input_sha256"] != input_sha256:
                    raise ValueError("model_quarantine_release_id_conflict")
                return {"release": prior, "replayed": True,
                        "live_execution": False}
            raw_quarantine = fetch(QUARANTINES, model_id)
            if raw_quarantine is None:
                raise ValueError("model_not_quarantined")
            quarantine = _validated_quarantine(raw_quarantine, model_id)
            raw_report = fetch(REPORTS, clean_report_id)
            if raw_report is None:
                raise ValueError("drift_snapshot_not_found")
            report = _validated_report(raw_report)
            clean_as_of = report["request"]["evaluation_as_of_ms"]
            if report["model_id"] != model_id:
                raise ValueError("quarantine_release_model_mismatch")
            if any(a["severity"] == "critical" for a in report["alerts"]):
                raise ValueError("quarantine_release_report_not_clean")
            if clean_as_of <= quarantine["evaluation_as_of_ms"]:
                raise ValueError("quarantine_release_report_not_after_quarantine")
            # evaluation_as_of_ms is caller-claimed: replaying a clean
            # snapshot from before the drifted window with a future
            # evaluation time must not release a quarantine. The clean
            # candidate data itself must postdate the drifted candidate
            # window that caused the quarantine. (Fetched on this
            # transaction's connection; a nested transaction would lock.)
            quarantine_report_raw = fetch(REPORTS, quarantine["report_id"])
            clean_snapshot_raw = fetch("feature-snapshots",
                                       report["candidate_snapshot_id"])
            if quarantine_report_raw is None or clean_snapshot_raw is None:
                raise ValueError("quarantine_release_candidate_not_after_quarantine")
            quarantine_report = _validated_report(quarantine_report_raw)
            drifted_snapshot_raw = fetch(
                "feature-snapshots", quarantine_report["candidate_snapshot_id"])
            if drifted_snapshot_raw is None:
                raise ValueError("quarantine_release_candidate_not_after_quarantine")
            clean_snapshot = FeatureStore._validated_snapshot(clean_snapshot_raw)
            drifted_snapshot = FeatureStore._validated_snapshot(drifted_snapshot_raw)
            if clean_snapshot["snapshot_sha256"] \
                    != report["candidate_snapshot_sha256"] \
                    or drifted_snapshot["snapshot_sha256"] \
                    != quarantine_report["candidate_snapshot_sha256"] \
                    or min(row["as_of_ms"] for row in clean_snapshot["rows"]) \
                    <= max(row["as_of_ms"] for row in drifted_snapshot["rows"]):
                raise ValueError("quarantine_release_candidate_not_after_quarantine")
            if reviewer_id == report["actor"]:
                raise ValueError("quarantine_release_separation_of_duties")
            if released_at_ms < clean_as_of:
                raise ValueError("quarantine_release_before_clean_report")
            release = {
                "release_id": release_id, "actor": actor,
                "input_sha256": input_sha256, "model_id": model_id,
                "reviewer_id": reviewer_id, "reason": reason,
                "released_at_ms": released_at_ms,
                "quarantine_report_id": quarantine["report_id"],
                "quarantine_sha256": quarantine["quarantine_sha256"],
                "clean_report_id": clean_report_id,
                "clean_report_sha256": report["report_sha256"],
                "quarantined_artifact_sha256":
                    quarantine["model_artifact_sha256"],
                "clean_artifact_sha256": report["model_artifact_sha256"],
                "independent_review_required": True,
                "live_execution": False,
            }
            release["release_sha256"] = digest(release)
            conn.execute(
                "INSERT INTO cp_documents VALUES (?,?,?,?)",
                (RELEASES, release_id, 1, canonical(release).decode()))
            conn.execute(
                "DELETE FROM cp_documents WHERE collection=? AND id=?",
                (QUARANTINES, model_id))
        return {"release": release, "replayed": False, "live_execution": False}

