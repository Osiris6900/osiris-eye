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
- Performance (error) drift escalates the same status as input drift:
  a model whose MAE multiplied while inputs look stable is not "ok".
  Persisted state is re-validated on load and the serving gate fails
  closed on any unrecognised status, so a tampered/corrupt row can
  never read as serving-allowed.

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
                      "ks_warn": 0.2, "ks_quarantine": 0.4,
                      "mae_ratio_warn": 1.5, "mae_ratio_quarantine": 2.0}
_MAX_BATCH = 100_000
_STATUSES = {"ok", "warn", "quarantined"}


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
    # Two-pointer CDF sweep: O(n log n), not O(n^2) rescans per point
    # (a 100k batch used to be a CPU denial-of-service on the route).
    base, cur = sorted(baseline), sorted(current)
    i = j = 0
    worst = 0.0
    while i < len(base) or j < len(cur):
        point = min(base[i] if i < len(base) else math.inf,
                    cur[j] if j < len(cur) else math.inf)
        while i < len(base) and base[i] <= point:
            i += 1
        while j < len(cur) and cur[j] <= point:
            j += 1
        worst = max(worst, abs(i / len(base) - j / len(cur)))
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
    if not (1 < merged["mae_ratio_warn"] < merged["mae_ratio_quarantine"]):
        raise ValueError(
            "mae_ratio thresholds must satisfy 1 < warn < quarantine")
    return merged


def evaluate_drift(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    unknown = set(payload) - {"baseline", "current", "thresholds",
                              "baseline_errors", "current_errors",
                              "calibration_evidence_ref"}
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    baseline = series(payload.get("baseline"), "baseline", min_len=20,
                      max_len=_MAX_BATCH)
    current = series(payload.get("current"), "current", min_len=20,
                     max_len=_MAX_BATCH)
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
        base_err = series(payload.get("baseline_errors"), "baseline_errors",
                          min_len=5, max_len=_MAX_BATCH)
        cur_err = series(payload.get("current_errors"), "current_errors",
                          min_len=5, max_len=_MAX_BATCH)
        if any(e < 0 for e in base_err + cur_err):
            raise ValueError("errors must be >= 0")
        base_mae, cur_mae = mean(base_err), mean(cur_err)
        # Zero baseline error with any current error is unbounded decay,
        # not a missing ratio that leaves the verdict "ok".
        ratio = (cur_mae / base_mae if base_mae > 0
                 else (math.inf if cur_mae > 0 else 1.0))
        performance = {"baseline_mae": base_mae, "current_mae": cur_mae,
                       "mae_ratio": ratio if math.isfinite(ratio) else None,
                       "mae_ratio_unbounded": not math.isfinite(ratio)}
        if ratio >= thresholds["mae_ratio_quarantine"]:
            status = "quarantine"
            reasons.append(
                f"mae_ratio={ratio:.4f} >= quarantine "
                f"{thresholds['mae_ratio_quarantine']}")
        elif ratio >= thresholds["mae_ratio_warn"]:
            if status == "ok":
                status = "warn"
            reasons.append(
                f"mae_ratio={ratio:.4f} >= warn "
                f"{thresholds['mae_ratio_warn']}")
    evidence = payload.get("calibration_evidence_ref")
    if evidence is not None:
        # A falsy non-null ref ([], 0, "") is malformed input, not
        # "uncalibrated": never launder it into a clean verdict.
        evidence = name(evidence, "calibration_evidence_ref")
    return {
        "system": 29, **PAPER_ONLY, "status": status, "reasons": reasons,
        "psi": psi, "ks_statistic": ks, "standardized_mean_shift": mean_shift,
        "baseline_size": len(baseline), "current_size": len(current),
        "thresholds": thresholds, "performance_drift": performance,
        "thresholds_calibrated": evidence is not None,
        "calibration_evidence_ref": evidence,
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
                    model_id = name(row[0], "model_id")
                    if row[1] not in _STATUSES:
                        raise ValueError(
                            f"stored drift status for {model_id!r} is "
                            "unrecognised (corrupt state fails closed)")
                    if row[4] is not None and not isinstance(row[4], str):
                        raise ValueError(
                            "stored quarantine_reason is corrupt")
                    self._models[model_id] = {
                        "model_id": model_id, "status": row[1],
                        "consecutive_breaches": integer(
                            row[2], "consecutive_breaches", minimum=0),
                        "batches": integer(row[3], "batches", minimum=0),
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
                state = {"model_id": mid, "status": "ok",
                         "consecutive_breaches": 0, "batches": 0,
                         "quarantine_reason": None}
                self._persist(state)  # durable first; no phantom model
                self._models[mid] = state
            return dict(self._models[mid])

    def ingest_batch(self, model_id: Any, payload: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        report = evaluate_drift(payload)
        with self._lock:
            if mid not in self._models:
                raise ValueError(f"unknown model {mid!r}; register it first")
            # Mutate a copy and persist before swapping it in: if the
            # durable write fails, in-memory state must still match
            # disk (a failed quarantine release previously left the
            # model serving-allowed in memory while disk said
            # quarantined).
            state = dict(self._models[mid])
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
            self._models[mid] = state
            return {"system": 29, **PAPER_ONLY, "model": dict(state),
                    "batch_report": report}

    def serving_gate(self, model_id: Any) -> dict[str, Any]:
        mid = name(model_id, "model_id")
        with self._lock:
            state = self._models.get(mid)
            state = dict(state) if state is not None else None
        if state is None:
            return {"system": 29, **PAPER_ONLY, "model_id": mid,
                    "serving_allowed": False, "reason": "unknown_model_fail_closed"}
        if state["status"] not in _STATUSES:
            return {"system": 29, **PAPER_ONLY, "model_id": mid,
                    "serving_allowed": False,
                    "reason": "unrecognised_status_fail_closed"}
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
            current = self._models.get(mid)
            if current is None or current["status"] != "quarantined":
                raise ValueError(f"model {mid!r} is not quarantined")
            state = dict(current)
            state.update(status="warn", consecutive_breaches=0,
                         quarantine_reason=None)
            self._persist(state)  # durable first; swap only on success
            self._models[mid] = state
            return {"system": 29, **PAPER_ONLY, "model": dict(state),
                    "released_by": actor_name, "release_reason": release_reason}
