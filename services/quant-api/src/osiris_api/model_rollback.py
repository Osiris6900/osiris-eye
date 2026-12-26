"""System 61: explicit model-deployment ROLLBACK module (flagged gap).

The release gate decides whether a model *may* roll out; this module
owns what happens after: a versioned paper-deployment controller with

* ``shadow_compare`` -- candidate vs incumbent on the same samples
  (error-rate / MAE / latency), pass only within explicit tolerances
  and with a minimum sample count; a candidate that has not passed
  shadow comparison cannot become paper-active;
* ``observe_health`` -- health windows for the paper-active version;
  error-rate, degradation-vs-baseline, or latency breaches for
  ``breach_windows`` consecutive windows trigger an *automatic
  rollback* to the previous paper-active version;
* ``rollback`` -- explicit manual rollback with a mandatory reason;
* a hash-chained audit log of every transition.

Fail closed: unknown versions, missing baselines, non-finite metrics,
rollback with no previous version, and activation without shadow
evidence are all rejected or reported as blocked, never improvised.
Paper-only: ``production_deployment_authorized`` is always False and
no version here is ever deployed to production.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import threading
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 61
STATES = ("registered", "shadow_passed", "paper_active", "rolled_back",
          "retired")


class RollbackRejected(ValueError):
    """Deployment transition cannot be admitted."""


def _label(value: object, field: str, *, limit: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > limit or "\n" in value or "\r" in value:
        raise RollbackRejected(f"invalid_{field}")
    return value.strip()


def _finite_float(value: object, field: str) -> float:
    # math.isfinite(huge_int) raises OverflowError; malformed input must
    # surface as RollbackRejected, never as an uncaught crash.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RollbackRejected(f"invalid_{field}")
    try:
        number = float(value)
    except OverflowError:
        raise RollbackRejected(f"invalid_{field}") from None
    if not math.isfinite(number):
        raise RollbackRejected(f"invalid_{field}")
    return number


def _rate(value: object, field: str) -> float:
    number = _finite_float(value, field)
    if not 0 <= number <= 1:
        raise RollbackRejected(f"invalid_{field}")
    return number


def _nonnegative(value: object, field: str) -> float:
    number = _finite_float(value, field)
    if number < 0:
        raise RollbackRejected(f"invalid_{field}")
    return number


class ModelDeploymentController:
    """Paper deployment state machine with explicit + auto rollback."""

    def __init__(self, *, max_error_rate: float = 0.05,
                 max_degradation: float = 0.02,
                 max_latency_p95_ms: float = 500.0,
                 breach_windows: int = 2,
                 min_shadow_samples: int = 100):
        self._max_error_rate = _rate(max_error_rate, "max_error_rate")
        self._max_degradation = _rate(max_degradation, "max_degradation")
        self._max_latency = _nonnegative(max_latency_p95_ms,
                                         "max_latency_p95_ms")
        if self._max_latency <= 0:
            raise RollbackRejected("invalid_max_latency_p95_ms")
        for field, value in (("breach_windows", breach_windows),
                             ("min_shadow_samples", min_shadow_samples)):
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 1:
                raise RollbackRejected(f"invalid_{field}")
        self._breach_windows = breach_windows
        self._min_shadow_samples = min_shadow_samples
        self._lock = threading.Lock()
        self._versions: dict[str, dict[str, Any]] = {}
        self._active: str | None = None
        self._previous: list[str] = []
        self._consecutive_breaches = 0
        self._audit: list[dict[str, Any]] = []

    # -- internals --------------------------------------------------------
    def _log(self, event: str, version: str, detail: dict[str, Any]) -> None:
        prev = self._audit[-1]["hash"] if self._audit else "0" * 64
        body = {"seq": len(self._audit) + 1, "event": event,
                "version": version, "detail": detail, "prev_hash": prev}
        digest = hashlib.sha256(json.dumps(
            body, sort_keys=True, separators=(",", ":"),
            allow_nan=False).encode()).hexdigest()
        self._audit.append({**body, "hash": digest})

    def _require(self, version: str) -> dict[str, Any]:
        version = _label(version, "version")
        entry = self._versions.get(version)
        if entry is None:
            raise RollbackRejected(f"unknown_version:{version}")
        return entry

    def _status(self, **extra: Any) -> dict[str, Any]:
        return {"system": SYSTEM_ID, "active_version": self._active,
                "previous_versions": list(self._previous),
                "versions": {v: e["state"]
                             for v, e in self._versions.items()},
                "production_deployment_authorized": False,
                "paper_only": True, "live_trading_authorized": False,
                **extra}

    # -- lifecycle --------------------------------------------------------
    def register(self, version: str, *, baseline_error_rate: float
                 ) -> dict[str, Any]:
        version = _label(version, "version")
        baseline = _rate(baseline_error_rate, "baseline_error_rate")
        with self._lock:
            if version in self._versions:
                raise RollbackRejected("duplicate_version")
            self._versions[version] = {
                "state": "registered", "baseline_error_rate": baseline,
                "shadow": None}
            self._log("registered", version,
                      {"baseline_error_rate": baseline})
            return self._status(registered=version)

    def shadow_compare(self, candidate: str, incumbent: str, *,
                       samples: int, candidate_error_rate: float,
                       incumbent_error_rate: float,
                       candidate_latency_p95_ms: float,
                       incumbent_latency_p95_ms: float) -> dict[str, Any]:
        """Compare candidate vs incumbent on identical shadow samples."""
        if isinstance(samples, bool) or not isinstance(samples, int) \
                or samples < 0:
            raise RollbackRejected("invalid_samples")
        cand_err = _rate(candidate_error_rate, "candidate_error_rate")
        inc_err = _rate(incumbent_error_rate, "incumbent_error_rate")
        cand_lat = _nonnegative(candidate_latency_p95_ms,
                                "candidate_latency_p95_ms")
        inc_lat = _nonnegative(incumbent_latency_p95_ms,
                               "incumbent_latency_p95_ms")
        # Normalise before comparing: " v2" vs "v2 " is the same version,
        # and comparing a candidate against itself must not pass shadow.
        candidate = _label(candidate, "version")
        incumbent = _label(incumbent, "version")
        with self._lock:
            cand = self._require(candidate)
            self._require(incumbent)
            if candidate == incumbent:
                raise RollbackRejected("candidate_equals_incumbent")
            reasons = []
            if samples < self._min_shadow_samples:
                reasons.append("insufficient_shadow_samples")
            if cand_err - inc_err > self._max_degradation:
                reasons.append("error_rate_degradation_exceeds_tolerance")
            if cand_err > self._max_error_rate:
                reasons.append("candidate_error_rate_above_ceiling")
            if cand_lat > self._max_latency:
                reasons.append("candidate_latency_above_ceiling")
            passed = not reasons
            evidence = {"samples": samples,
                        "candidate_error_rate": cand_err,
                        "incumbent_error_rate": inc_err,
                        "error_rate_delta": cand_err - inc_err,
                        "candidate_latency_p95_ms": cand_lat,
                        "incumbent_latency_p95_ms": inc_lat,
                        "passed": passed, "reasons": reasons}
            cand["shadow"] = evidence
            if passed and cand["state"] in ("registered", "rolled_back"):
                # A rolled-back version may earn a fresh shadow pass;
                # retired/paper-active versions are never resurrected here.
                cand["state"] = "shadow_passed"
            elif not passed and cand["state"] == "shadow_passed":
                # Latest evidence wins: a failed re-compare revokes the
                # earlier pass instead of leaving a stale gate open.
                cand["state"] = "registered"
            self._log("shadow_compare", candidate, evidence)
            return self._status(shadow=evidence)

    def activate_paper(self, version: str) -> dict[str, Any]:
        """Make a shadow-passed version paper-active (never production)."""
        version = _label(version, "version")
        with self._lock:
            entry = self._require(version)
            if self._active == version:
                raise RollbackRejected("already_active")
            if entry["state"] != "shadow_passed" and not (
                    self._active is None and entry["state"] == "registered"
                    and not self._previous):
                raise RollbackRejected("shadow_compare_required")
            if self._active is not None:
                self._versions[self._active]["state"] = "retired"
                self._previous.append(self._active)
            entry["state"] = "paper_active"
            self._active = version
            self._consecutive_breaches = 0
            self._log("paper_activated", version,
                      {"previous_versions": list(self._previous)})
            return self._status(activated=version)

    def observe_health(self, version: str, *, error_rate: float,
                       latency_p95_ms: float,
                       samples: int | None = None) -> dict[str, Any]:
        """One health window; sustained breach auto-rolls-back.

        When ``samples`` is supplied and below the shadow sample floor,
        the window is inconclusive: it neither counts as a breach nor
        resets the consecutive-breach streak, so alternating tiny
        healthy windows cannot flap the auto-rollback trigger off.
        """
        version = _label(version, "version")
        err = _rate(error_rate, "error_rate")
        lat = _nonnegative(latency_p95_ms, "latency_p95_ms")
        if samples is not None and (isinstance(samples, bool)
                                    or not isinstance(samples, int)
                                    or samples < 0):
            raise RollbackRejected("invalid_samples")
        inconclusive = samples is not None \
            and samples < self._min_shadow_samples
        with self._lock:
            entry = self._require(version)
            if self._active != version:
                raise RollbackRejected("version_not_active")
            breaches = []
            if err > self._max_error_rate:
                breaches.append("error_rate_above_ceiling")
            if err - entry["baseline_error_rate"] > self._max_degradation:
                breaches.append("degradation_vs_baseline")
            if lat > self._max_latency:
                breaches.append("latency_above_ceiling")
            if inconclusive:
                pass  # streak unchanged: see docstring
            elif breaches:
                self._consecutive_breaches += 1
            else:
                self._consecutive_breaches = 0
            self._log("health_window", version,
                      {"error_rate": err, "latency_p95_ms": lat,
                       "samples": samples, "inconclusive": inconclusive,
                       "breaches": breaches,
                       "consecutive_breaches": self._consecutive_breaches})
            rolled_back_to = None
            if breaches and not inconclusive and \
                    self._consecutive_breaches >= self._breach_windows:
                rolled_back_to = self._do_rollback(
                    version, reason="auto_rollback:" + ",".join(breaches))
            return self._status(
                inconclusive=inconclusive,
                breaches=breaches,
                consecutive_breaches=self._consecutive_breaches,
                auto_rolled_back=rolled_back_to is not None,
                rolled_back_to=rolled_back_to)

    def _do_rollback(self, version: str, *, reason: str) -> str | None:
        """Caller holds the lock. Returns restored version or None."""
        self._versions[version]["state"] = "rolled_back"
        restored = self._previous.pop() if self._previous else None
        self._active = restored
        if restored is not None:
            self._versions[restored]["state"] = "paper_active"
        self._consecutive_breaches = 0
        self._log("rollback", version,
                  {"reason": reason, "restored_version": restored,
                   "no_previous_version": restored is None})
        return restored

    def rollback(self, *, reason: str) -> dict[str, Any]:
        """Explicit manual rollback of the paper-active version."""
        reason = _label(reason, "reason", limit=500)
        with self._lock:
            if self._active is None:
                raise RollbackRejected("no_active_version")
            if not self._previous:
                raise RollbackRejected("no_previous_version_to_restore")
            rolled_from = self._active
            restored = self._do_rollback(rolled_from,
                                         reason=f"manual:{reason}")
            return self._status(rolled_back_from=rolled_from,
                                rolled_back_to=restored)

    def audit_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._audit)

    def verify_audit_chain(self) -> bool:
        prev = "0" * 64
        for entry in self.audit_log():
            body = {k: entry[k] for k in
                    ("seq", "event", "version", "detail", "prev_hash")}
            digest = hashlib.sha256(json.dumps(
                body, sort_keys=True, separators=(",", ":"),
                allow_nan=False).encode()).hexdigest()
            if entry["prev_hash"] != prev or digest != entry["hash"]:
                return False
            prev = entry["hash"]
        return True


def evaluate_model_rollback(scenario: Mapping[str, Any]) -> dict[str, Any]:
    """Stateless endpoint evaluation replaying a deployment scenario.

    Scenario: {config?, versions:[{version, baseline_error_rate}],
    steps:[{action: activate|shadow|health|rollback, ...}]}.
    A rejected step is reported in-line and replay stops there
    (fail closed: later steps are not improvised).
    """
    if not isinstance(scenario, Mapping) \
            or set(scenario) - {"config", "versions", "steps"}:
        raise RollbackRejected("invalid_scenario")
    config = scenario.get("config") or {}
    if not isinstance(config, Mapping):
        raise RollbackRejected("invalid_config")
    _config_keys = {"max_error_rate", "max_degradation",
                    "max_latency_p95_ms", "breach_windows",
                    "min_shadow_samples"}
    if set(config) - _config_keys:
        raise RollbackRejected("invalid_config")
    controller = ModelDeploymentController(**dict(config))
    versions = scenario.get("versions")
    steps = scenario.get("steps")
    if not isinstance(versions, list) or not versions \
            or len(versions) > 50:
        raise RollbackRejected("versions_required")
    if not isinstance(steps, list) or len(steps) > 200:
        raise RollbackRejected("invalid_steps")
    for entry in versions:
        if not isinstance(entry, Mapping) or set(entry) != {
                "version", "baseline_error_rate"}:
            raise RollbackRejected("invalid_version_shape")
        controller.register(entry["version"],
                            baseline_error_rate=entry["baseline_error_rate"])
    results = []
    for step in steps:
        if not isinstance(step, Mapping) or "action" not in step:
            raise RollbackRejected("invalid_step_shape")
        action = step["action"]
        args = {k: v for k, v in step.items() if k != "action"}
        try:
            if action == "activate":
                result = controller.activate_paper(**args)
            elif action == "shadow":
                result = controller.shadow_compare(**args)
            elif action == "health":
                result = controller.observe_health(**args)
            elif action == "rollback":
                result = controller.rollback(**args)
            else:
                raise RollbackRejected(f"unknown_action:{action}")
        except (RollbackRejected, TypeError) as exc:
            results.append({"action": action, "rejected": str(exc)})
            break
        results.append({"action": action, "result": result})
    return {"system": SYSTEM_ID, "primitive": "model_rollback",
            "steps": results, "audit_log": controller.audit_log(),
            "audit_chain_valid": controller.verify_audit_chain(),
            "active_version": controller._active,
            "production_deployment_authorized": False,
            "mode": "paper_only", "execution_enabled": False,
            "live_trading_authorized": False}
