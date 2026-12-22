"""Reproducible ridge training with chronological holdout and versioned artifacts."""

from __future__ import annotations

import hashlib
import math
import re

import numpy as np

from .database import Database, canonical, digest, identifier

REVIEWER_KEYS = "model-reviewer-keys"
REVIEWER_KEY_SCHEMA = "osiris.model_reviewer_key.v1"


def reviewer_key_sha256(public_key: object) -> str:
    """Fingerprint a raw Ed25519 public key; anything else fails closed."""
    if not isinstance(public_key, (bytes, bytearray)) or len(public_key) != 32:
        raise ValueError("model_reviewer_key_invalid")
    return hashlib.sha256(bytes(public_key)).hexdigest()


def _verified_reviewer_key_record(item: dict | None) -> dict:
    if not item or item.get("version") != 1 or not isinstance(item.get("value"), dict):
        raise ValueError("model_reviewer_key_not_registered")
    record = dict(item["value"])
    expected = record.pop("record_sha256", None)
    if not isinstance(expected, str) or digest(record) != expected:
        raise ValueError("model_reviewer_key_tampered")
    record["record_sha256"] = expected
    if (
        record.get("schema") != REVIEWER_KEY_SCHEMA
        or identifier(record.get("reviewer_id")) != record.get("reviewer_id")
        or identifier(record.get("registered_by")) != record.get("registered_by")
        or record["reviewer_id"] == record["registered_by"]
        or not isinstance(record.get("public_key_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", record["public_key_sha256"])
        or record.get("external_reviewer_identity_verified") is not False
        or record.get("independent_model_approval") is not False
        or record.get("live_execution") is not False
        or record.get("live_trading_authorized") is not False
        or set(record) != {
            "schema", "reviewer_id", "public_key_sha256", "registered_by",
            "external_reviewer_identity_verified", "independent_model_approval",
            "live_execution", "live_trading_authorized", "record_sha256",
        }
    ):
        raise ValueError("model_reviewer_key_tampered")
    return record


def register_model_reviewer_key(
    db: Database, *, reviewer_id: str, public_key: bytes, registered_by: str
) -> dict:
    """Bind a reviewer id to one signing key, registered by someone else.

    Issue #369 separation of duties: previously a promotion only checked
    that the ``reviewer_id`` string differed from the author/proposer, so
    the author could self-approve with a fresh key and an invented
    reviewer name. Registration makes the key itself part of the record
    and requires a registrar distinct from the reviewer; ``promote``
    additionally requires that registrar to differ from the model author
    and the risk proposer. The registrar's real-world identity is still
    not verified by this process, so external reviewer verification
    stays false and pending. Records are immutable: an identical
    registration replays, a different key or registrar conflicts.
    """
    reviewer_id = identifier(reviewer_id)
    registered_by = identifier(registered_by)
    if reviewer_id == registered_by:
        raise ValueError("model_reviewer_cannot_register_own_key")
    record = {
        "schema": REVIEWER_KEY_SCHEMA,
        "reviewer_id": reviewer_id,
        "public_key_sha256": reviewer_key_sha256(public_key),
        "registered_by": registered_by,
        "external_reviewer_identity_verified": False,
        "independent_model_approval": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
    record["record_sha256"] = digest(record)
    existing = db.get(REVIEWER_KEYS, reviewer_id)
    if existing is not None:
        stored = _verified_reviewer_key_record(existing)
        if stored != record:
            raise ValueError("model_reviewer_key_conflict")
        return {"reviewer_key": stored, "replayed": True, "live_execution": False,
                "live_trading_authorized": False}
    try:
        version = db.put(REVIEWER_KEYS, reviewer_id, record)
    except ValueError as exc:
        if str(exc) != "version_conflict":
            raise
        stored = _verified_reviewer_key_record(db.get(REVIEWER_KEYS, reviewer_id))
        if stored != record:
            raise ValueError("model_reviewer_key_conflict") from None
        return {"reviewer_key": stored, "replayed": True, "live_execution": False,
                "live_trading_authorized": False}
    if version != 1:
        raise ValueError("model_reviewer_key_tampered")
    return {
        "reviewer_key": _verified_reviewer_key_record(db.get(REVIEWER_KEYS, reviewer_id)),
        "replayed": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }


def verified_model_reviewer_key(db: Database, reviewer_id: str) -> dict:
    record = _verified_reviewer_key_record(db.get(REVIEWER_KEYS, identifier(reviewer_id)))
    if record["reviewer_id"] != identifier(reviewer_id):
        raise ValueError("model_reviewer_key_tampered")
    return record


class ModelService:
    def __init__(self, db: Database):
        self.db = db

    def train(
        self,
        model_id: str,
        rows: list[dict],
        *,
        holdout: int = 5,
        ridge: float = 1e-3,
        feature_names: list[str] | None = None,
    ) -> dict:
        model_id = identifier(model_id)
        if (
            not isinstance(rows, list)
            or not 12 <= len(rows) <= 10000
            or type(holdout) is not int
            or not 2 <= holdout <= len(rows) // 2
            or type(ridge) not in (int, float)
            or not math.isfinite(ridge)
            or ridge <= 0
        ):
            raise ValueError("invalid_training_configuration")
        canonical(rows)
        previous, width = -1, None
        for row in rows:
            required = {"event_ms", "available_ms", "label_available_ms", "features", "target"}
            if not isinstance(row, dict) or set(row) != required:
                raise ValueError("invalid_training_row")
            if (
                any(
                    type(row[k]) is not int
                    for k in ("event_ms", "available_ms", "label_available_ms")
                )
                or row["event_ms"] <= previous
                or row["available_ms"] > row["event_ms"]
                or row["available_ms"] < 0
                or row["label_available_ms"] < row["event_ms"]
            ):
                raise ValueError("training_time_or_feature_leakage")
            values = row["features"]
            if not isinstance(values, list) or not 1 <= len(values) <= 50:
                raise ValueError("invalid_feature_vector")
            width = len(values) if width is None else width
            if len(values) != width or any(
                type(x) not in (int, float) or not math.isfinite(x) or abs(x) > 1e12
                for x in values + [row["target"]]
            ):
                raise ValueError("invalid_training_numeric")
            previous = row["event_ms"]
        split = len(rows) - holdout
        names = feature_names if feature_names is not None else [f"f{i}" for i in range(width)]
        if not isinstance(names, list) or len(names) != width or len(set(names)) != width:
            raise ValueError("invalid_feature_names")
        names = [identifier(name) for name in names]
        if any(row["label_available_ms"] >= rows[split]["event_ms"] for row in rows[:split]):
            raise ValueError("training_label_leakage_into_holdout")
        x = np.asarray([r["features"] for r in rows], dtype=float)
        y = np.asarray([r["target"] for r in rows], dtype=float)
        mean, scale = x[:split].mean(axis=0), x[:split].std(axis=0)
        scale[scale == 0] = 1
        design = np.column_stack([np.ones(len(rows)), (x - mean) / scale])
        penalty = np.eye(width + 1) * ridge
        penalty[0, 0] = 0
        try:
            coefficients = np.linalg.solve(
                design[:split].T @ design[:split] + penalty, design[:split].T @ y[:split]
            )
        except np.linalg.LinAlgError:
            raise ValueError("training_matrix_unusable") from None
        predicted = design[split:] @ coefficients
        mse = float(np.mean((predicted - y[split:]) ** 2))
        baseline_mse = float(np.mean((y[:split].mean() - y[split:]) ** 2))
        if (
            not np.isfinite(coefficients).all()
            or not math.isfinite(mse)
            or not math.isfinite(baseline_mse)
        ):
            raise ValueError("nonfinite_training_result")
        artifact = {
            "kind": "ridge-v1",
            "dataset_sha256": digest(rows),
            "feature_names": names,
            "mean": mean.tolist(),
            "scale": scale.tolist(),
            "coefficients": coefficients.tolist(),
            "ridge": ridge,
            "train_rows": split,
            "holdout_rows": holdout,
            "holdout_mse": mse,
            "baseline_mse": baseline_mse,
            "holdout_start_ms": rows[split]["event_ms"],
            "independent_model_approval": False,
            "live_execution": False,
        }
        artifact["artifact_sha256"] = digest(artifact)
        self.db.put("models", model_id, artifact)
        return {"model_id": model_id, **artifact}

    @staticmethod
    def verified_artifact(db: Database, model_id: str) -> dict:
        item = db.get("models", identifier(model_id))
        if not item or not isinstance(item.get("value"), dict):
            raise ValueError("model_not_found")
        artifact = dict(item["value"])
        expected = artifact.pop("artifact_sha256", None)
        if not isinstance(expected, str) or digest(artifact) != expected:
            raise ValueError("model_artifact_tampered")
        artifact["artifact_sha256"] = expected
        return artifact

    @staticmethod
    def predict_artifact(artifact: dict, features: list[float]) -> float:
        """Pure prediction for monitoring; callers must supply a verified artifact.

        The artifact self-hash proves integrity, not shape: a crafted or
        corrupt artifact with mismatched coefficient/mean/scale lengths
        used to zip-truncate silently, and a zero scale raised
        ZeroDivisionError (a 500 at the API). Validate the shape here so
        every caller fails closed with ValueError.
        """
        if not isinstance(artifact, dict):
            raise ValueError("invalid_model_artifact")
        mean, scale = artifact.get("mean"), artifact.get("scale")
        coefficients = artifact.get("coefficients")
        if (
            not isinstance(mean, list) or not isinstance(scale, list)
            or not isinstance(coefficients, list)
            or not 1 <= len(mean) <= 50
            or len(scale) != len(mean)
            or len(coefficients) != len(mean) + 1
            or any(type(x) not in (int, float) or not math.isfinite(x)
                   for x in (*coefficients, *mean, *scale))
            or any(s <= 0 for s in scale)
        ):
            raise ValueError("invalid_model_artifact")
        if (
            not isinstance(features, list)
            or len(features) != len(mean)
            or any(
                type(x) not in (int, float) or not math.isfinite(x) or abs(x) > 1e12
                for x in features
            )
        ):
            raise ValueError("invalid_prediction_features")
        value = coefficients[0] + sum(
            coef * (x - m) / s
            for coef, x, m, s in zip(
                coefficients[1:], features, mean, scale, strict=True)
        )
        if not math.isfinite(value):
            raise ValueError("nonfinite_prediction")
        return float(value)

    def predict(self, model_id: str, features: list[float]) -> float:
        from .drift import active_quarantine

        artifact = self.verified_artifact(self.db, model_id)
        if active_quarantine(self.db, model_id) is not None:
            raise ValueError("model_quarantined")
        return self.predict_artifact(artifact, features)

    def predict_from_store(self, model_id: str, entity: str, as_of_ms: int):
        from .features import FeatureStore

        item = self.db.get("models", identifier(model_id))
        if not item:
            raise ValueError("model_not_found")
        names = item["value"]["feature_names"]
        vector = FeatureStore(self.db).vector(entity, names, as_of_ms)
        return {
            "prediction": self.predict(model_id, vector["values"]),
            "feature_sources": vector["feature_sources"],
            "feature_vector_sha256": vector["feature_vector_sha256"],
            "live_execution": False,
        }

    # A promotion decision is an independent model-risk signoff (issue #369).
    # It must name the reviewer, bind the exact frozen lineage, walk-forward
    # report, and risk-governance proposal that were reviewed, and expire.
    # The reviewer must differ from whoever froze the lineage (the author)
    # and from whoever proposed the risk limits. Anything less fails closed:
    # an unsigned or self-signed model cannot be promoted.
    DECISION_FIELDS = {
        "alias",
        "model_id",
        "artifact_sha256",
        "previous_version",
        "scope",
        "decision",
        "reviewer_id",
        "lineage_sha256",
        "report_sha256",
        "governance_sha256",
        "issued_at_ms",
        "expires_at_ms",
    }
    MAX_DECISION_WINDOW_MS = 90 * 24 * 60 * 60 * 1000
    MAX_CLOCK_SKEW_MS = 5 * 60 * 1000

    @classmethod
    def _check_decision_window(cls, issued: object, expires: object, now_ms: int) -> None:
        if type(issued) is not int or type(expires) is not int:
            raise ValueError("signed_paper_research_model_decision_required")
        if (
            issued > now_ms + cls.MAX_CLOCK_SKEW_MS
            or expires <= now_ms
            or expires <= issued
            or expires - issued > cls.MAX_DECISION_WINDOW_MS
        ):
            raise ValueError("model_review_decision_expired_or_invalid")

    def _verified_promotion_bindings(self, model_id: str, record: dict) -> tuple[dict, dict]:
        """Re-verify lineage + governance and the separation of duties."""
        from ..model_feature_lineage import verify_frozen_lineage
        from ..model_risk_governance import assess_risk_governance

        lineage = verify_frozen_lineage(self.db, model_id)
        governance = assess_risk_governance(self.db, model_id)["governance"]
        if (
            record["lineage_sha256"] != lineage["lineage_sha256"]
            or record["artifact_sha256"] != lineage["artifact_sha256"]
            or record["governance_sha256"] != governance["governance_sha256"]
            or record["report_sha256"] != governance["report_sha256"]
        ):
            raise ValueError("model_review_evidence_binding_mismatch")
        reviewer = identifier(record["reviewer_id"])
        if reviewer in {lineage["frozen_by"], governance["proposed_by"]}:
            raise ValueError("model_reviewer_not_independent")
        return lineage, governance

    def _verified_reviewer(
        self, record: dict, lineage: dict, governance: dict,
        *, public_key_sha256: str | None = None,
    ) -> dict:
        """The signing key must be the registered key for this reviewer.

        The registrar must differ from the author (``frozen_by``), the
        risk proposer, and the reviewer, so no single party in the flow
        can both create the evidence and approve it. This binds keys to
        names inside the process; it does not verify any real-world
        identity, which remains an external pending decision.
        """
        reviewer = identifier(record["reviewer_id"])
        key_record = verified_model_reviewer_key(self.db, reviewer)
        if key_record["registered_by"] in {
            lineage["frozen_by"], governance["proposed_by"], reviewer,
        }:
            raise ValueError("model_reviewer_registrar_not_independent")
        if public_key_sha256 is not None and key_record["public_key_sha256"] != public_key_sha256:
            raise ValueError("model_reviewer_key_mismatch")
        if record.get("reviewer_key_sha256", key_record["public_key_sha256"]) != (
            key_record["public_key_sha256"]
        ) or record.get("reviewer_registered_by", key_record["registered_by"]) != (
            key_record["registered_by"]
        ):
            raise ValueError("model_reviewer_key_mismatch")
        return key_record

    def promote(self, bundle: dict, public_key: bytes, *, now_ms: int | None = None):
        import time

        from .custody import verify_bundle

        decision = verify_bundle(bundle, public_key)
        if (
            not isinstance(decision, dict)
            or set(decision) != self.DECISION_FIELDS
            or decision["scope"] != "paper-research"
            or decision["decision"] != "approved_paper_research"
        ):
            raise ValueError("signed_paper_research_model_decision_required")
        alias, model_id = identifier(decision["alias"]), identifier(decision["model_id"])
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if type(now) is not int:
            raise ValueError("signed_paper_research_model_decision_required")
        self._check_decision_window(decision["issued_at_ms"], decision["expires_at_ms"], now)
        item = self.db.get("models", model_id)
        if not item or item["value"].get("artifact_sha256") != decision["artifact_sha256"]:
            raise ValueError("reviewed_model_digest_mismatch")
        lineage, governance = self._verified_promotion_bindings(model_id, decision)
        key_record = self._verified_reviewer(
            decision, lineage, governance,
            public_key_sha256=reviewer_key_sha256(public_key),
        )
        self.predict(model_id, item["value"]["mean"])
        version = self.db.put(
            "model-aliases",
            alias,
            {
                "model_id": model_id,
                "artifact_sha256": decision["artifact_sha256"],
                "scope": "paper-research",
                "decision": decision["decision"],
                "reviewer_id": identifier(decision["reviewer_id"]),
                "reviewer_key_sha256": key_record["public_key_sha256"],
                "reviewer_registered_by": key_record["registered_by"],
                "lineage_sha256": decision["lineage_sha256"],
                "report_sha256": decision["report_sha256"],
                "governance_sha256": decision["governance_sha256"],
                "issued_at_ms": decision["issued_at_ms"],
                "expires_at_ms": decision["expires_at_ms"],
                "live_execution": False,
                "live_trading_authorized": False,
            },
            expected_version=decision["previous_version"],
        )
        return {
            "alias": alias,
            "model_id": model_id,
            "version": version,
            "reviewer_id": identifier(decision["reviewer_id"]),
            "reviewer_key_sha256": key_record["public_key_sha256"],
            "reviewer_registered_by": key_record["registered_by"],
            "external_reviewer_identity_verified": False,
            "expires_at_ms": decision["expires_at_ms"],
            "live_execution": False,
            "live_trading_authorized": False,
        }

    def resolve_alias(self, alias: str, *, now_ms: int | None = None) -> dict:
        """Return a promoted model only while its signoff still verifies.

        Expiry, a rewritten artifact/lineage/governance record, or a
        reviewer who is no longer independent of the author/proposer all
        fail closed. Legacy alias records without evidence binding are
        refused rather than grandfathered.
        """
        import time

        item = self.db.get("model-aliases", identifier(alias))
        if not item or not isinstance(item["value"], dict):
            raise ValueError("model_alias_not_found")
        record = item["value"]
        required = (self.DECISION_FIELDS - {"alias", "previous_version"}) | {
            "reviewer_key_sha256", "reviewer_registered_by",
        }
        if set(record) != required | {"live_execution", "live_trading_authorized"} or (
            record["scope"] != "paper-research"
            or record["decision"] != "approved_paper_research"
            or record["live_execution"] is not False
            or record["live_trading_authorized"] is not False
        ):
            raise ValueError("model_alias_not_evidence_bound")
        now = int(time.time() * 1000) if now_ms is None else now_ms
        if type(now) is not int:
            raise ValueError("model_alias_not_evidence_bound")
        self._check_decision_window(record["issued_at_ms"], record["expires_at_ms"], now)
        model_id = identifier(record["model_id"])
        artifact = self.verified_artifact(self.db, model_id)
        if artifact["artifact_sha256"] != record["artifact_sha256"]:
            raise ValueError("reviewed_model_digest_mismatch")
        lineage, governance = self._verified_promotion_bindings(model_id, record)
        key_record = self._verified_reviewer(record, lineage, governance)
        return {
            "alias": identifier(alias),
            "model_id": model_id,
            "artifact_sha256": record["artifact_sha256"],
            "reviewer_id": record["reviewer_id"],
            "reviewer_key_sha256": key_record["public_key_sha256"],
            "reviewer_registered_by": key_record["registered_by"],
            "external_reviewer_identity_verified": False,
            "lineage_sha256": record["lineage_sha256"],
            "report_sha256": record["report_sha256"],
            "governance_sha256": record["governance_sha256"],
            "issued_at_ms": record["issued_at_ms"],
            "expires_at_ms": record["expires_at_ms"],
            "scope": "paper-research",
            "live_execution": False,
            "live_trading_authorized": False,
        }

    def predict_promoted(
        self, alias: str, features: list[float], *, now_ms: int | None = None
    ) -> dict:
        """Predict only through a currently valid independent signoff."""
        resolved = self.resolve_alias(alias, now_ms=now_ms)
        return {
            **resolved,
            "prediction": self.predict(resolved["model_id"], features),
        }

    SIGNAL_FIELDS = {
        "schema", "alias", "model_id", "entity", "as_of_ms", "max_staleness_ms",
        "feature_names", "feature_values", "feature_vector_sha256",
        "feature_sources", "prediction", "position", "position_rule",
        "artifact_sha256", "lineage_sha256", "report_sha256",
        "governance_sha256", "reviewer_id", "reviewer_key_sha256",
        "reviewer_registered_by", "signoff_expires_at_ms",
        "point_in_time_enforced", "time_provenance_independently_verified",
        "external_reviewer_identity_verified", "independent_model_approval",
        "live_execution", "live_trading_authorized", "signal_sha256",
    }

    def predict_promoted_from_store(
        self, alias: str, entity: str, as_of_ms: int, *,
        now_ms: int | None = None, max_staleness_ms: int | None = None,
    ) -> dict:
        """Sealed, reproducible point-in-time signal from a promoted model.

        The feature vector is selected exactly as at ``as_of_ms``
        (event and availability both at or before it, optional staleness
        bound) and the signal binds the vector hash, its sources, the
        artifact/lineage/OOS-report/governance digests, and the reviewer
        key that approved the alias. Re-running with the same inputs
        reproduces the identical ``signal_sha256``; a late backfill that
        changes the point-in-time vector changes the seal and is caught
        by ``verify_promoted_signal``. Paper-research only.
        """
        from .features import FeatureStore

        resolved = self.resolve_alias(alias, now_ms=now_ms)
        artifact = self.verified_artifact(self.db, resolved["model_id"])
        vector = FeatureStore(self.db).vector(
            entity, artifact["feature_names"], as_of_ms,
            max_staleness_ms=max_staleness_ms,
        )
        for feature in vector["feature_sources"]["features"].values():
            if feature["event_ms"] > as_of_ms or feature["available_ms"] > as_of_ms:
                raise ValueError("signal_feature_not_point_in_time")
        prediction = self.predict(resolved["model_id"], vector["values"])
        signal = {
            "schema": "osiris.promoted_model_signal.v1",
            "alias": resolved["alias"],
            "model_id": resolved["model_id"],
            "entity": vector["entity"],
            "as_of_ms": vector["as_of_ms"],
            "max_staleness_ms": max_staleness_ms,
            "feature_names": vector["feature_names"],
            "feature_values": vector["values"],
            "feature_vector_sha256": vector["feature_vector_sha256"],
            "feature_sources": vector["feature_sources"],
            "prediction": prediction,
            "position": 1 if prediction > 0 else 0,
            "position_rule": "long_one_if_prediction_positive_else_flat",
            "artifact_sha256": resolved["artifact_sha256"],
            "lineage_sha256": resolved["lineage_sha256"],
            "report_sha256": resolved["report_sha256"],
            "governance_sha256": resolved["governance_sha256"],
            "reviewer_id": resolved["reviewer_id"],
            "reviewer_key_sha256": resolved["reviewer_key_sha256"],
            "reviewer_registered_by": resolved["reviewer_registered_by"],
            "signoff_expires_at_ms": resolved["expires_at_ms"],
            "point_in_time_enforced": True,
            "time_provenance_independently_verified": False,
            "external_reviewer_identity_verified": False,
            "independent_model_approval": False,
            "live_execution": False,
            "live_trading_authorized": False,
        }
        signal["signal_sha256"] = digest(signal)
        return signal

    def verify_promoted_signal(
        self, signal: object, *, now_ms: int | None = None
    ) -> dict:
        """Re-derive a sealed signal from the store and compare exactly.

        Fails closed on a tampered seal, an expired or unbound signoff,
        or a point-in-time vector that no longer reproduces (for
        example after a backfill). A match proves reproducibility in
        this process, not independent approval.
        """
        if not isinstance(signal, dict) or set(signal) != self.SIGNAL_FIELDS:
            raise ValueError("model_signal_invalid")
        body = {key: value for key, value in signal.items() if key != "signal_sha256"}
        if signal["signal_sha256"] != digest(body):
            raise ValueError("model_signal_digest_mismatch")
        regenerated = self.predict_promoted_from_store(
            signal["alias"], signal["entity"], signal["as_of_ms"],
            now_ms=now_ms, max_staleness_ms=signal["max_staleness_ms"],
        )
        if regenerated != signal:
            raise ValueError("model_signal_not_reproducible")
        return {
            "verified": True,
            "reproduced": True,
            "signal_sha256": signal["signal_sha256"],
            "external_reviewer_identity_verified": False,
            "independent_model_approval": False,
            "live_execution": False,
            "live_trading_authorized": False,
        }


def model_inventory(db: Database, *, now_ms: int | None = None) -> dict:
    """Inventory every stored model with its evidence/promotion state.

    Read-only and honest: a model is listed as promoted only while
    ``resolve_alias`` re-verifies its signoff; tampered artifacts, missing
    lineage, and missing governance are reported, never hidden. Nothing
    here approves a model or authorizes live trading (issue #369).
    """
    import time

    from ..model_feature_lineage import verify_frozen_lineage
    from ..model_risk_governance import assess_risk_governance

    now = int(time.time() * 1000) if now_ms is None else now_ms
    if type(now) is not int:
        raise ValueError("invalid_inventory_clock")
    aliases = db.list("model-aliases", limit=1000)
    service = ModelService(db)
    alias_state: dict[str, list[dict]] = {}
    for entry in aliases:
        value = entry["value"] if isinstance(entry.get("value"), dict) else {}
        model_id = value.get("model_id")
        state = {
            "alias": entry["id"],
            "reviewer_id": value.get("reviewer_id"),
            "reviewer_key_sha256": value.get("reviewer_key_sha256"),
            "reviewer_registered_by": value.get("reviewer_registered_by"),
            "expires_at_ms": value.get("expires_at_ms"),
            "signoff_currently_valid": False,
            "invalid_reason": None,
        }
        try:
            service.resolve_alias(entry["id"], now_ms=now)
            state["signoff_currently_valid"] = True
        except ValueError as exc:
            state["invalid_reason"] = str(exc)
        if isinstance(model_id, str):
            alias_state.setdefault(model_id, []).append(state)
    models = db.list("models", limit=1000)
    rows = []
    for entry in models:
        model_id = entry["id"]
        row = {
            "model_id": model_id,
            "artifact_verified": False,
            "artifact_sha256": None,
            "dataset_sha256": None,
            "feature_names": None,
            "lineage_verified": False,
            "frozen_by": None,
            "governance_verified": False,
            "governance_proposed_by": None,
            "aliases": alias_state.get(model_id, []),
            "promoted": False,
            "independent_model_approval": False,
            "live_execution": False,
            "live_trading_authorized": False,
            "problems": [],
        }
        try:
            artifact = ModelService.verified_artifact(db, model_id)
            row["artifact_verified"] = True
            row["artifact_sha256"] = artifact["artifact_sha256"]
            row["dataset_sha256"] = artifact.get("dataset_sha256")
            row["feature_names"] = artifact.get("feature_names")
        except ValueError as exc:
            row["problems"].append(str(exc))
        try:
            lineage = verify_frozen_lineage(db, model_id)
            row["lineage_verified"] = True
            row["frozen_by"] = lineage["frozen_by"]
        except ValueError as exc:
            row["problems"].append(str(exc))
        try:
            governance = assess_risk_governance(db, model_id)["governance"]
            row["governance_verified"] = True
            row["governance_proposed_by"] = governance["proposed_by"]
        except ValueError as exc:
            row["problems"].append(str(exc))
        row["promoted"] = any(a["signoff_currently_valid"] for a in row["aliases"])
        rows.append(row)
    return {
        "schema": "osiris.model_inventory.v1",
        "models": rows,
        "model_count": len(rows),
        "alias_count": len(aliases),
        "truncated": len(models) >= 1000 or len(aliases) >= 1000,
        "independent_model_approval": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
