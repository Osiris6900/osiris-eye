"""System 29: Model Drift Monitor -- production monitoring + quarantine.

- Drift statistics over caller-supplied batches: Population Stability
  Index (PSI, baseline-quantile bins), two-sample Kolmogorov-Smirnov
  statistic, and standardized mean shift. Optional performance drift
  (mean absolute error now vs baseline).
- ``ProductionDriftMonitor`` keeps per-model state (optionally durable
  in SQLite): consecutive breaching batches move a model
  ok -> warn -> quarantined; quarantine is sticky and only an explicit
  release with actor + reason clears it. ``serving_gate`` fails closed
  for quarantined / unknown models.
- Thresholds are labelled uncalibrated unless the caller supplies a
  calibration evidence reference (recorded, not verified here).

Paper/research only: quarantine blocks paper/research serving in this
system; it is not a live-trading control claim.
"""
from __future__ import annotations

import math
import sqlite3
import threading
from typing import Any

from ._systems_a_common import PAPER_ONLY, finite, integer, mean, name, series, variance

DEFAULT_THRESHOLDS = {"psi_warn": 0.1, "psi_quarantine": 0.25,
                      "ks_warn": 0.2, "ks_quarantine": 0.4}


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    low = math.floor(pos)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (pos - low)


def population_stability_index(baseline: list[float], current: list[float],
                               *, bins: int = 10) -> float:
    ordered = sorted(baseline)
    edges = sorted({_quantile(ordered, i / bins) for i in range(1, bins)})
    if not edges:
        raise ValueError("baseline is constant; PSI undefined")

    def proportions(values: list[float]) -> list[float]:
        counts = [0] * (len(edges) + 1)
        for v in values:
            bucket = sum(1 for e in edges if v > e)
            counts[bucket] += 1
        # Laplace-style floor avoids log(0) while staying honest/small.
        return [max(c / len(values), 1e-4) for c in counts]

    base_p, cur_p = proportions(baseline), proportions(current)
    return sum((c - b) * math.log(c / b) for b, c in zip(base_p, cur_p))


def ks_statistic(baseline: list[float], current: list[float]) -> float:
    points = sorted(set(baseline) | set(current))
    worst = 0.0
    for point in points:
        base_cdf = sum(1 for v in baseline if v <= point) / len(baseline)
        cur_cdf = sum(1 for v in current if v <= point) / len(current)
        worst = max(worst, abs(base_cdf - cur_cdf))
    return worst


def _thresholds(raw: Any) -> dict[str, float]:
    merged = dict(DEFAULT_THRESHOLDS)
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("thresholds must be an object")
        for key, value in raw.items():
            if key not in merged:
                raise ValueError(f"unknown threshold {key!r}")
            merged[key] = finite(value, f"thresholds.{key}")
    if not (0 < merged["psi_warn"] < merged["psi_quarantine"]):
        raise ValueError("psi thresholds must satisfy 0 < warn < quarantine")
    if not (0 < merged["ks_warn"] < merged["ks_quarantine"] <= 1):
        raise ValueError("ks thresholds must satisfy 0 < warn < quarantine <= 1")
    return merged


def evaluate_drift(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    baseline = series(payload.get("baseline"), "baseline", min_len=20)
    current = series(payload.get("current"), "current", min_len=20)
    if variance(baseline) == 0.0:
        raise ValueError("baseline is constant; drift undefined")
    thresholds = _thresholds(payload.get("thresholds"))
    psi = population_stability_index(baseline, current)
    ks = ks_statistic(baseline, current)
    pooled_sd = math.sqrt((variance(baseline) + variance(current)) / 2.0)
    mean_shift = (mean(current) - mean(baseline)) / pooled_sd if pooled_sd else None
    reasons: list[str] = []
    status = "ok"
    for label, value, warn, quarantine in (
            ("psi", psi, thresholds["psi_warn"], thresholds["psi_quarantine"]),
            ("ks", ks, thresholds["ks_warn"], thresholds["ks_quarantine"])):
        if value >= quarantine:
            status = "quarantine"
            reasons.append(f"{label}={value:.4f} >= quarantine {quarantine}")
        elif value >= warn:
            if status == "ok":
                status = "warn"
            reasons.append(f"{label}={value:.4f} >= warn {warn}")
    performance = None
    if payload.get("baseline_errors") is not None or \
            payload.get("current_errors") is not None:
        base_err = series(payload.get("baseline_errors"), "baseline_errors", min_len=5)
        cur_err = series(payload.get("current_errors"), "current_errors", min_len=5)
        if any(e < 0 for e in base_err + cur_err):
            raise ValueError("errors must be >= 0")
        performance = {"baseline_mae": mean(base_err), "current_mae": mean(cur_err),
                       "mae_ratio": (mean(cur_err) / mean(base_err)
                                     if mean(base_err) > 0 else None)}
    evidence = payload.get("calibration_evidence_ref")
    return {
        "system": 29, **PAPER_ONLY, "status": status, "reasons": reasons,
        "psi": psi, "ks_statistic": ks, "standardized_mean_shift": mean_shift,
        "baseline_size": len(baseline), "current_size": len(current),
        "thresholds": thresholds, "performance_drift": performance,
        "thresholds_calibrated": bool(evidence),
        "calibration_evidence_ref": name(evidence, "calibration_evidence_ref")
        if evidence else None,
    }


class ProductionDriftMonitor:
    """Stateful monitor: repeated breaches quarantine; release is explicit."""

    def __init__(self, db_path: str | None = None, *,
                 breaches_to_quarantine: int = 2) -> None:
        self._lock = threading.Lock()
        self._db_path = db_path
        self._breaches_to_quarantine = integer(
            breaches_to_quarantine, "breaches_to_quarantine", minimum=1)
        self._models: dict[str, dict[str, Any]] = {}
        if db_path:
            with self._connect() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS drift_models (model_id TEXT PRIMARY KEY,"
                    " status TEXT, consecutive_breaches INTEGER, batches INTEGER,"
                    " quarantine_reason TEXT)")
                for row in conn.execute(
                        "SELECT model_id, status, consecutive_breaches, batches,"
                        " quarantine_reason FROM drift_models"):
                    self._models[row[0]] = {
                        "model_id": row[0], "status": row[1],
                        "consecutive_breaches": row[2], "batches": row[3],
                        "quarantine_reason": row[4]}

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db_path)  # type: ignore[arg-type]

    def _persist(self, state: dict[str, Any]) -> None:
        if self._db_path:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO drift_models VALUES (?,?,?,?,?)",
                    (state["model_id"], state["status"],
                     state["consecutive_breaches"], state["batches"],
                     state["quarantine_reason"]))

    def register_model(self, model_id: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        with self._lock:
            if mid not in self._models:
                self._models[mid] = {"model_id": mid, "status": "ok",
                                     "consecutive_breaches": 0, "batches": 0,
                                     "quarantine_reason": None}
                self._persist(self._models[mid])
            return dict(self._models[mid])

    def ingest_batch(self, model_id: Any, payload: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        report = evaluate_drift(payload)
        with self._lock:
            if mid not in self._models:
                raise ValueError(f"unknown model {mid!r}; register it first")
            state = self._models[mid]
            state["batches"] += 1
            if state["status"] == "quarantined":
                pass  # sticky: a clean batch never auto-releases quarantine
            elif report["status"] == "quarantine":
                state["consecutive_breaches"] += 1
                if state["consecutive_breaches"] >= self._breaches_to_quarantine:
                    state["status"] = "quarantined"
                    state["quarantine_reason"] = "; ".join(report["reasons"])
                else:
                    state["status"] = "warn"
            elif report["status"] == "warn":
                state["status"] = "warn"
                state["consecutive_breaches"] = 0
            else:
                state["status"] = "ok"
                state["consecutive_breaches"] = 0
            self._persist(state)
            return {"system": 29, **PAPER_ONLY, "model": dict(state),
                    "batch_report": report}

    def serving_gate(self, model_id: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        state = self._models.get(mid)
        if state is None:
            return {"system": 29, **PAPER_ONLY, "model_id": mid,
                    "serving_allowed": False, "reason": "unknown_model_fail_closed"}
        allowed = state["status"] != "quarantined"
        return {"system": 29, **PAPER_ONLY, "model_id": mid,
                "serving_allowed": allowed, "status": state["status"],
                "reason": None if allowed else state["quarantine_reason"]}

    def release_quarantine(self, model_id: Any, *, actor: Any,
                           reason: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        actor_name = name(actor, "actor")
        release_reason = name(reason, "reason")
        with self._lock:
            state = self._models.get(mid)
            if state is None or state["status"] != "quarantined":
                raise ValueError(f"model {mid!r} is not quarantined")
            state.update(status="warn", consecutive_breaches=0,
                         quarantine_reason=None)
            self._persist(state)
            return {"system": 29, **PAPER_ONLY, "model": dict(state),
                    "released_by": actor_name, "release_reason": release_reason}
