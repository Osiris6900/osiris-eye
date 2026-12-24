"""System 30: Experiment Registry & Reproducibility (durable module).

SQLite-backed (single-node durable) experiment registry:
- each experiment records params, dataset fingerprint, code version,
  seed, metrics, parent lineage, and status; a canonical-JSON content
  hash makes tampering / silent edits detectable;
- re-registering the same id with identical content is idempotent,
  with different content it conflicts (fail closed);
- completed/failed experiments are immutable; draft/running ones move
  only through ``transition_status`` (draft -> running -> completed or
  failed), which may attach final metrics at the terminal step but can
  never rewrite params/dataset/code/seed -- previously a draft could
  never complete at all, since re-registering conflicted;
- unknown fields, a dataset fingerprint that disagrees with a supplied
  descriptor, non-object params/metrics laundered by ``or {}``, extra
  rerun metrics, and oversized/deeply-nested params all fail closed;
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
_TRANSITIONS = {"draft": {"running", "failed"},
                "running": {"completed", "failed"},
                "completed": set(), "failed": set()}
_REGISTER_FIELDS = {"experiment_id", "name", "params", "dataset_fingerprint",
                    "dataset_descriptor", "code_version", "seed", "metrics",
                    "parent_id", "status"}
_RERUN_FIELDS = {"params", "dataset_fingerprint", "dataset_descriptor",
                 "code_version", "seed", "metrics"}
_MAX_CANONICAL_BYTES = 262_144


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _check_jsonable_finite(value: Any, field: str, _depth: int = 0) -> Any:
    """Bool-as-number is fine in params, but NaN/inf are not JSON."""
    if _depth > 32:
        raise ValueError(f"{field} nesting too deep")
    if isinstance(value, float):
        return finite(value, field)
    if isinstance(value, dict):
        if len(value) > 10_000:
            raise ValueError(f"{field} has too many keys")
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = name(k, f"{field} key")
            if key in out:
                raise ValueError(
                    f"{field} has duplicate key {key!r} after trimming")
            out[key] = _check_jsonable_finite(v, f"{field}.{k}", _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        if len(value) > 100_000:
            raise ValueError(f"{field} has too many items")
        return [_check_jsonable_finite(v, f"{field}[{i}]", _depth + 1)
                for i, v in enumerate(value)]
    if isinstance(value, int) and not isinstance(value, bool) \
            and abs(value) > 10**19:
        raise ValueError(f"{field} integer magnitude too large")
    if isinstance(value, str) and len(value) > 100_000:
        raise ValueError(f"{field} string too large")
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise ValueError(f"{field} must be JSON-like (str/number/bool/null/list/object)")


def _bounded_canonical(value: Any, field: str) -> Any:
    checked = _check_jsonable_finite(value, field)
    if len(_canonical(checked).encode()) > _MAX_CANONICAL_BYTES:
        raise ValueError(f"{field} exceeds {_MAX_CANONICAL_BYTES} bytes")
    return checked


def _object_or_empty(value: Any, field: str) -> dict:
    """Missing/None means empty; [] or "x" is malformed, not empty."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _metrics(raw: Any, field: str = "metrics") -> dict[str, float]:
    """Clean metric names/values; duplicate-after-trimming fails closed.

    ``{"acc": 0.5, " acc ": 0.9}`` previously sealed only the last
    value, silently discarding a supplied metric from the immutable
    record (params already rejected this; metrics did not).
    """
    metrics_raw = _object_or_empty(raw, field)
    if len(metrics_raw) > 1000:
        raise ValueError("at most 1000 metrics per experiment")
    out: dict[str, float] = {}
    for key, value in metrics_raw.items():
        cleaned = name(key, "metric")
        if cleaned in out:
            raise ValueError(
                f"{field} has duplicate key {cleaned!r} after trimming")
        out[cleaned] = finite(value, f"{field}.{key}")
    return out


def _resolve_fingerprint(payload: dict) -> str | None:
    fingerprint = payload.get("dataset_fingerprint")
    descriptor = payload.get("dataset_descriptor")
    if descriptor is not None:
        derived = fingerprint_dataset(descriptor)
        if fingerprint is not None and fingerprint != derived:
            raise ValueError(
                "dataset_fingerprint disagrees with dataset_descriptor")
        fingerprint = derived
    return fingerprint


def fingerprint_dataset(descriptor: Any) -> str:
    """Stable fingerprint of a dataset descriptor (not the data itself)."""
    checked = _bounded_canonical(descriptor, "dataset_descriptor")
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
        unknown = set(payload) - _REGISTER_FIELDS
        if unknown:
            raise ValueError(f"unknown fields: {sorted(unknown)}")
        status = payload.get("status", "completed")
        if status not in _STATUSES:
            raise ValueError(f"status must be one of {sorted(_STATUSES)}")
        fingerprint = _resolve_fingerprint(payload)
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or \
                any(c not in "0123456789abcdef" for c in fingerprint):
            raise ValueError("dataset_fingerprint must be a sha256 hex digest "
                             "(or supply dataset_descriptor)")
        record = {
            "experiment_id": name(payload.get("experiment_id"), "experiment_id"),
            "name": name(payload.get("name"), "name"),
            "params": _bounded_canonical(
                _object_or_empty(payload.get("params"), "params"), "params"),
            "dataset_fingerprint": fingerprint,
            "code_version": name(payload.get("code_version"), "code_version"),
            "seed": integer(payload.get("seed"), "seed"),
            "metrics": _metrics(payload.get("metrics")),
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
                "SELECT record_json, content_hash, status FROM experiments"
                " WHERE experiment_id = ?", (experiment_id,)).fetchone()
        if row is None:
            return None
        try:
            record = json.loads(row[0])
            verified = (
                isinstance(record, dict)
                and record.get("experiment_id") == experiment_id
                and record.get("status") == row[2]
                and record.get("status") in _STATUSES
                and experiment_content_hash(record) == row[1]
                and record.get("content_hash") == row[1])
        except (TypeError, ValueError, KeyError):
            verified = False
        if not verified:
            raise ValueError(f"experiment {experiment_id!r} failed hash verification")
        return record

    def transition_status(self, experiment_id: Any, new_status: Any, *,
                          metrics: Any = None) -> dict[str, Any]:
        """Advance draft/running experiments; terminal states immutable.

        Final metrics may be attached only on the terminal transition
        and replace (never merge into) any draft metrics, so the sealed
        record is exactly what completed. Identity fields cannot change
        here by construction -- they are not parameters.
        """
        eid = name(experiment_id, "experiment_id")
        if new_status not in _STATUSES:
            raise ValueError(f"status must be one of {sorted(_STATUSES)}")
        with self._lock:
            existing = self._get_locked(eid)
            if existing is None:
                raise ValueError(f"unknown experiment {eid!r}")
            if new_status not in _TRANSITIONS[existing["status"]]:
                raise ValueError(
                    f"experiment {eid!r} cannot move "
                    f"{existing['status']} -> {new_status}")
            record = {k: existing[k] for k in
                      ("experiment_id", "name", "params",
                       "dataset_fingerprint", "code_version", "seed",
                       "metrics", "parent_id")}
            if metrics is not None:
                if new_status not in ("completed", "failed"):
                    raise ValueError(
                        "metrics may only be attached at a terminal status")
                record["metrics"] = _metrics(metrics)
            record["status"] = new_status
            record["content_hash"] = experiment_content_hash(record)
            with self._connect() as conn:
                # Guard on the status we read: a second registry
                # instance on the same DB must not overwrite a
                # terminal record this transition raced with.
                cursor = conn.execute(
                    "UPDATE experiments SET record_json = ?,"
                    " content_hash = ?, status = ?"
                    " WHERE experiment_id = ? AND status = ?",
                    (_canonical(record), record["content_hash"],
                     new_status, eid, existing["status"]))
                if cursor.rowcount != 1:
                    raise ValueError(
                        f"experiment {eid!r} changed concurrently; "
                        "transition refused")
        return {**record, "system": 30, **PAPER_ONLY,
                "previous_status": existing["status"]}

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
        unknown = set(rerun) - _RERUN_FIELDS
        if unknown:
            raise ValueError(f"unknown rerun fields: {sorted(unknown)}")
        tolerance = finite(metric_tolerance, "metric_tolerance")
        if tolerance < 0:
            raise ValueError("metric_tolerance must be >= 0")
        mismatches: list[str] = []
        if _bounded_canonical(
                _object_or_empty(rerun.get("params"), "rerun.params"),
                "rerun.params") != original["params"]:
            mismatches.append("params")
        rerun_fingerprint = _resolve_fingerprint(rerun)
        if rerun_fingerprint != original["dataset_fingerprint"]:
            mismatches.append("dataset_fingerprint")
        if rerun.get("code_version") != original["code_version"]:
            mismatches.append("code_version")
        if rerun.get("seed") != original["seed"] or isinstance(rerun.get("seed"), bool):
            mismatches.append("seed")
        rerun_metrics = _metrics(rerun.get("metrics"), "rerun.metrics")
        for metric in sorted(set(rerun_metrics) - set(original["metrics"])):
            mismatches.append(f"metrics.{metric} unexpected")
        metric_deltas = {}
        for metric, value in original["metrics"].items():
            if metric not in rerun_metrics:
                mismatches.append(f"metrics.{metric} missing")
                continue
            delta = abs(rerun_metrics[metric] - value)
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
    unknown = set(payload) - {"experiment", "rerun", "metric_tolerance"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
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
