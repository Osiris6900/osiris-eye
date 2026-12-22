"""System 30: Experiment Registry & Reproducibility (durable module).

SQLite-backed (single-node durable) experiment registry:
- each experiment records params, dataset fingerprint, code version,
  seed, metrics, parent lineage, and status; a canonical-JSON content
  hash makes tampering / silent edits detectable;
- re-registering the same id with identical content is idempotent,
  with different content it conflicts (fail closed);
- completed experiments are immutable;
- ``verify_reproducibility`` compares a rerun's params / dataset /
  code / seed exactly and its metrics within a stated tolerance --
  a mismatch is reported, never rounded into a pass.

Paper/research only; a reproducible experiment is not a validated
strategy and authorizes no trading.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from typing import Any

from ._systems_a_common import PAPER_ONLY, finite, integer, name

_STATUSES = {"draft", "running", "completed", "failed"}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _check_jsonable_finite(value: Any, field: str) -> Any:
    """Reject bool-as-number tricks are fine in params, but NaN/inf are not JSON."""
    if isinstance(value, float):
        return finite(value, field)
    if isinstance(value, dict):
        return {name(k, f"{field} key"): _check_jsonable_finite(v, f"{field}.{k}")
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_check_jsonable_finite(v, f"{field}[{i}]")
                for i, v in enumerate(value)]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise ValueError(f"{field} must be JSON-like (str/number/bool/null/list/object)")


def fingerprint_dataset(descriptor: Any) -> str:
    """Stable fingerprint of a dataset descriptor (not the data itself)."""
    checked = _check_jsonable_finite(descriptor, "dataset_descriptor")
    return hashlib.sha256(_canonical(checked).encode()).hexdigest()


def experiment_content_hash(record: dict[str, Any]) -> str:
    core = {k: record[k] for k in
            ("experiment_id", "name", "params", "dataset_fingerprint",
             "code_version", "seed", "metrics", "parent_id", "status")}
    return hashlib.sha256(_canonical(core).encode()).hexdigest()


class DurableExperimentRegistry:
    def __init__(self, db_path: str) -> None:
        if not isinstance(db_path, str) or not db_path:
            raise ValueError("db_path must be a non-empty path (durability is the point)")
        self._db_path = db_path
        self._lock = threading.Lock()
        # Each sqlite3.connect(":memory:") is a fresh database, so an
        # in-memory registry must keep one connection for its lifetime.
        self._memory_conn = (sqlite3.connect(":memory:", check_same_thread=False)
                             if db_path == ":memory:" else None)
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS experiments ("
                "experiment_id TEXT PRIMARY KEY, record_json TEXT,"
                " content_hash TEXT, status TEXT)")

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        return sqlite3.connect(self._db_path)

    def register(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        status = payload.get("status", "completed")
        if status not in _STATUSES:
            raise ValueError(f"status must be one of {sorted(_STATUSES)}")
        fingerprint = payload.get("dataset_fingerprint")
        if fingerprint is None and payload.get("dataset_descriptor") is not None:
            fingerprint = fingerprint_dataset(payload["dataset_descriptor"])
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or \
                any(c not in "0123456789abcdef" for c in fingerprint):
            raise ValueError("dataset_fingerprint must be a sha256 hex digest "
                             "(or supply dataset_descriptor)")
        metrics_raw = payload.get("metrics") or {}
        if not isinstance(metrics_raw, dict):
            raise ValueError("metrics must be an object")
        record = {
            "experiment_id": name(payload.get("experiment_id"), "experiment_id"),
            "name": name(payload.get("name"), "name"),
            "params": _check_jsonable_finite(payload.get("params") or {}, "params"),
            "dataset_fingerprint": fingerprint,
            "code_version": name(payload.get("code_version"), "code_version"),
            "seed": integer(payload.get("seed"), "seed"),
            "metrics": {name(k, "metric"): finite(v, f"metrics.{k}")
                        for k, v in metrics_raw.items()},
            "parent_id": None if payload.get("parent_id") is None
            else name(payload["parent_id"], "parent_id"),
            "status": status,
        }
        record["content_hash"] = experiment_content_hash(record)
        with self._lock:
            existing = self._get_locked(record["experiment_id"])
            if existing is not None:
                if existing["content_hash"] == record["content_hash"]:
                    return {**existing, "idempotent_replay": True}
                raise ValueError(
                    f"experiment {record['experiment_id']!r} already exists "
                    "with different content (immutable registry)")
            if record["parent_id"] and self._get_locked(record["parent_id"]) is None:
                raise ValueError(f"parent experiment {record['parent_id']!r} not found")
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO experiments VALUES (?,?,?,?)",
                    (record["experiment_id"], _canonical(record),
                     record["content_hash"], record["status"]))
        return {**record, "system": 30, **PAPER_ONLY, "idempotent_replay": False}

    def _get_locked(self, experiment_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT record_json, content_hash FROM experiments"
                " WHERE experiment_id = ?", (experiment_id,)).fetchone()
        if row is None:
            return None
        record = json.loads(row[0])
        if experiment_content_hash(record) != row[1] or \
                record.get("content_hash") != row[1]:
            raise ValueError(f"experiment {experiment_id!r} failed hash verification")
        return record

    def get(self, experiment_id: Any) -> dict[str, Any]:
        record = self._get_locked(name(experiment_id, "experiment_id"))
        if record is None:
            raise ValueError(f"unknown experiment {experiment_id!r}")
        return {**record, "system": 30, **PAPER_ONLY}

    def list_experiments(self, *, status: Any = None, limit: Any = 100) -> dict[str, Any]:
        capped = integer(limit, "limit", minimum=1)
        if capped > 1000:
            raise ValueError("limit must be <= 1000")
        if status is not None and status not in _STATUSES:
            raise ValueError(f"status must be one of {sorted(_STATUSES)}")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT experiment_id FROM experiments"
                + (" WHERE status = ?" if status else "")
                + " ORDER BY experiment_id LIMIT ?",
                ((status, capped) if status else (capped,))).fetchall()
        return {"system": 30, **PAPER_ONLY,
                "experiments": [self._get_locked(r[0]) for r in rows]}

    def verify_reproducibility(self, experiment_id: Any, rerun: Any, *,
                               metric_tolerance: Any = 1e-9) -> dict[str, Any]:
        original = self.get(experiment_id)
        if not isinstance(rerun, dict):
            raise ValueError("rerun must be an object")
        tolerance = finite(metric_tolerance, "metric_tolerance")
        if tolerance < 0:
            raise ValueError("metric_tolerance must be >= 0")
        mismatches: list[str] = []
        if _check_jsonable_finite(rerun.get("params") or {}, "rerun.params") != \
                original["params"]:
            mismatches.append("params")
        rerun_fingerprint = rerun.get("dataset_fingerprint")
        if rerun_fingerprint is None and rerun.get("dataset_descriptor") is not None:
            rerun_fingerprint = fingerprint_dataset(rerun["dataset_descriptor"])
        if rerun_fingerprint != original["dataset_fingerprint"]:
            mismatches.append("dataset_fingerprint")
        if rerun.get("code_version") != original["code_version"]:
            mismatches.append("code_version")
        if rerun.get("seed") != original["seed"] or isinstance(rerun.get("seed"), bool):
            mismatches.append("seed")
        rerun_metrics = rerun.get("metrics") or {}
        if not isinstance(rerun_metrics, dict):
            raise ValueError("rerun.metrics must be an object")
        metric_deltas = {}
        for metric, value in original["metrics"].items():
            if metric not in rerun_metrics:
                mismatches.append(f"metrics.{metric} missing")
                continue
            delta = abs(finite(rerun_metrics[metric], f"rerun.metrics.{metric}") - value)
            metric_deltas[metric] = delta
            if delta > tolerance:
                mismatches.append(f"metrics.{metric} delta {delta} > {tolerance}")
        return {"system": 30, **PAPER_ONLY,
                "experiment_id": original["experiment_id"],
                "reproducible": not mismatches, "mismatches": mismatches,
                "metric_deltas": metric_deltas, "metric_tolerance": tolerance,
                "content_hash": original["content_hash"]}


def evaluate_experiment_registry(payload: Any) -> dict[str, Any]:
    """Stateless HTTP evaluation: hash a record + check a rerun against it.

    Uses an in-memory SQLite database for the evaluation only; durable
    storage is ``DurableExperimentRegistry`` with a real path.
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    registry = DurableExperimentRegistry(":memory:")
    record = registry.register(payload.get("experiment"))
    result: dict[str, Any] = {"system": 30, **PAPER_ONLY, "record": record,
                              "durable_storage": "sqlite_via_DurableExperimentRegistry",
                              "evaluation_store": "in_memory_only"}
    if payload.get("rerun") is not None:
        result["reproducibility"] = registry.verify_reproducibility(
            record["experiment_id"], payload["rerun"],
            metric_tolerance=payload.get("metric_tolerance", 1e-9))
    return result
