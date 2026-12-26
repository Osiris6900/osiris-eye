"""System 61 deepening: staged paper-canary rollout + rollback planning.

Beyond ``model_rollback`` (shadow compare / health-window rollback),
this engine evaluates a *staged* rollout plan over caller-supplied
observations:

* stage gates use a Wilson score upper bound on the error rate, so a
  small sample with zero errors cannot masquerade as proven safety;
* artifact integrity is checked by recomputing the SHA-256 of the
  canonical manifest and comparing it to the claimed digest (a
  mismatch blocks the rollout, it is never waved through);
* schema/migration compatibility decides whether rollback is even
  possible: an irreversible migration or a missing feature-flag kill
  switch blocks starting, fail-closed;
* the output is a decision (``do_not_start`` / ``hold`` /
  ``advance_to_next_stage`` / ``rollback_recommended`` /
  ``ready_for_paper_promotion_review``) plus a non-executable,
  operator-approval-gated rollback plan.

Honest labels: nothing is deployed here.  Traffic percentages are
paper/shadow allocation only, ``deployed`` and
``production_deployment_authorized`` are always False, and all
observations are caller-supplied and unverified.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from typing import Any

SYSTEM_ID = 61
_MAX_PAPER_TRAFFIC_PERCENT = 50.0
_MAX_FIRST_STAGE_PERCENT = 10.0
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class RolloutRejected(ValueError):
    """Rollout plan/observation input cannot be admitted."""


def _label(value: object, field: str, *, limit: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value.strip()) > limit or "\n" in value or "\r" in value:
        raise RolloutRejected(f"invalid_{field}")
    return value.strip()


def _num(value: object, field: str, *, minimum: float = 0.0,
         maximum: float | None = None, exclusive_min: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RolloutRejected(f"invalid_{field}")
    try:
        number = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise RolloutRejected(f"invalid_{field}") from None
    if not math.isfinite(number) or number < minimum \
            or (exclusive_min and number == minimum) \
            or (maximum is not None and number > maximum):
        raise RolloutRejected(f"invalid_{field}")
    return number


def _int(value: object, field: str, *, minimum: int = 0,
         maximum: int = 10**12) -> int:
    # Bounded above too: unbounded sample counts overflow float division
    # in the Wilson bound instead of failing closed.
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < minimum or value > maximum:
        raise RolloutRejected(f"invalid_{field}")
    return value


def _exact_keys(row: Mapping[str, Any], allowed: set[str], field: str) -> None:
    if set(row) != allowed:
        raise RolloutRejected(f"invalid_{field}_shape")


def wilson_upper_bound(errors: int, samples: int, *, z: float = 1.96) -> float:
    """Wilson score upper bound for a binomial error rate."""
    errors = _int(errors, "errors")
    samples = _int(samples, "samples", minimum=1)
    if errors > samples:
        raise RolloutRejected("errors_exceed_samples")
    # A near-zero z would shrink the bound to the point estimate and
    # defeat the small-sample protection; cap both ends.
    z = _num(z, "z", minimum=1.0, maximum=10.0)
    p = errors / samples
    denom = 1.0 + z * z / samples
    centre = (p + z * z / (2 * samples)) / denom
    margin = z * math.sqrt(
        p * (1 - p) / samples + z * z / (4 * samples * samples)) / denom
    return min(1.0, centre + margin)


def _check_manifest_shape(value: Any, depth: int = 0) -> None:
    """Manifest must be plain JSON data: string keys, bounded depth/size.

    Non-string keys canonicalise ambiguously ({1:..} vs {"1":..} produce
    the same JSON), and deeply nested input would crash the encoder
    with RecursionError instead of failing closed.
    """
    if depth > 32:
        raise RolloutRejected("manifest_too_deeply_nested")
    if isinstance(value, Mapping):
        if len(value) > 1000:
            raise RolloutRejected("manifest_too_large")
        for key, item in value.items():
            if not isinstance(key, str):
                raise RolloutRejected("manifest_keys_must_be_strings")
            _check_manifest_shape(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 1000:
            raise RolloutRejected("manifest_too_large")
        for item in value:
            _check_manifest_shape(item, depth + 1)
    elif value is None or isinstance(value, (str, bool, int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise RolloutRejected("manifest_not_canonical_json")
        if isinstance(value, str) and len(value) > 100_000:
            raise RolloutRejected("manifest_too_large")
    else:
        raise RolloutRejected("manifest_not_canonical_json")


def _canonical_digest(value: Any) -> str:
    _check_manifest_shape(value)
    try:
        blob = json.dumps(value, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise RolloutRejected("manifest_not_canonical_json") from exc
    if len(blob) > 1_000_000:
        raise RolloutRejected("manifest_too_large")
    return hashlib.sha256(blob).hexdigest()


def _parse_stages(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw or len(raw) > 10:
        raise RolloutRejected("stages_required")
    stages, seen = [], set()
    prev_percent, prev_samples = 0.0, 0
    for row in raw:
        if not isinstance(row, Mapping):
            raise RolloutRejected("stage_must_be_object")
        _exact_keys(row, {"name", "paper_traffic_percent", "min_samples",
                          "max_error_rate", "max_latency_p95_ms",
                          "min_soak_seconds"}, "stage")
        name = _label(row["name"], "stage_name", limit=64)
        if name in seen:
            raise RolloutRejected(f"duplicate_stage:{name}")
        seen.add(name)
        percent = _num(row["paper_traffic_percent"],
                       "paper_traffic_percent", exclusive_min=True,
                       maximum=_MAX_PAPER_TRAFFIC_PERCENT)
        if percent <= prev_percent:
            raise RolloutRejected("stage_traffic_not_strictly_increasing")
        if not stages and percent > _MAX_FIRST_STAGE_PERCENT:
            raise RolloutRejected("first_stage_traffic_above_canary_cap")
        min_samples = _int(row["min_samples"], "min_samples", minimum=1)
        if min_samples < prev_samples:
            raise RolloutRejected("stage_min_samples_decreasing")
        stages.append({
            "name": name, "paper_traffic_percent": percent,
            "min_samples": min_samples,
            # A 100%-error ceiling is not a gate; cap it at 50% so a
            # stage cannot be configured to pass any observation.
            "max_error_rate": _num(row["max_error_rate"], "max_error_rate",
                                   exclusive_min=True, maximum=0.5),
            "max_latency_p95_ms": _num(row["max_latency_p95_ms"],
                                       "max_latency_p95_ms",
                                       exclusive_min=True,
                                       maximum=600_000.0),
            "min_soak_seconds": _num(row["min_soak_seconds"],
                                     "min_soak_seconds"),
        })
        prev_percent, prev_samples = percent, min_samples
    return stages


_VERSION_RE = re.compile(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?")


def _version_tuple(value: str) -> tuple[int, int, int] | None:
    if len(value) > 32:
        return None
    match = _VERSION_RE.fullmatch(value)
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def evaluate_deployment_rollout(payload: Any) -> dict[str, Any]:
    """Evaluate a staged paper-canary plan; fail closed, deploy nothing."""
    if not isinstance(payload, Mapping):
        raise RolloutRejected("payload_must_be_object")
    _exact_keys(payload, {"candidate_version", "incumbent_version",
                          "artifact", "compatibility", "stages",
                          "observations"}, "payload")
    candidate = _label(payload["candidate_version"], "candidate_version")
    incumbent = _label(payload["incumbent_version"], "incumbent_version")
    if candidate == incumbent:
        raise RolloutRejected("candidate_equals_incumbent")
    stages = _parse_stages(payload["stages"])

    artifact = payload["artifact"]
    if not isinstance(artifact, Mapping):
        raise RolloutRejected("invalid_artifact")
    _exact_keys(artifact, {"digest_sha256", "manifest"}, "artifact")
    claimed = artifact["digest_sha256"]
    if not isinstance(claimed, str) or not _DIGEST_RE.fullmatch(claimed):
        raise RolloutRejected("invalid_digest_sha256")
    if not isinstance(artifact["manifest"], Mapping) \
            or not artifact["manifest"]:
        raise RolloutRejected("invalid_manifest")
    computed = _canonical_digest(dict(artifact["manifest"]))
    digest_matches = computed == claimed

    compat = payload["compatibility"]
    if not isinstance(compat, Mapping):
        raise RolloutRejected("invalid_compatibility")
    _exact_keys(compat, {"candidate_schema_version",
                         "incumbent_schema_version",
                         "migration_reversible",
                         "feature_flag_kill_switch"}, "compatibility")
    cand_schema = _int(compat["candidate_schema_version"],
                       "candidate_schema_version")
    inc_schema = _int(compat["incumbent_schema_version"],
                      "incumbent_schema_version")
    for field in ("migration_reversible", "feature_flag_kill_switch"):
        if not isinstance(compat[field], bool):
            raise RolloutRejected(f"invalid_{field}")
    reversible = compat["migration_reversible"]
    kill_switch = compat["feature_flag_kill_switch"]

    blockers: list[str] = []
    candidate_v = _version_tuple(candidate)
    incumbent_v = _version_tuple(incumbent)
    if candidate_v is not None and incumbent_v is not None \
            and candidate_v <= incumbent_v:
        # A downgrade/no-op dressed as a candidate must not reach
        # ready_for_paper_promotion_review; rollback is its own path
        # (deploy.gate denies the same move).
        blockers.append("candidate_not_newer_than_incumbent")
    if not digest_matches:
        blockers.append("artifact_digest_mismatch")
    if cand_schema < inc_schema:
        blockers.append("candidate_schema_older_than_incumbent")
    if cand_schema > inc_schema and not reversible:
        blockers.append("irreversible_migration_rollback_impossible")
    if not kill_switch:
        blockers.append("feature_flag_kill_switch_missing")

    observations = payload["observations"]
    if not isinstance(observations, list) or len(observations) > len(stages):
        raise RolloutRejected("invalid_observations")
    stage_results: list[dict[str, Any]] = []
    decision = "do_not_start" if blockers else None
    for index, row in enumerate(observations):
        if not isinstance(row, Mapping):
            raise RolloutRejected("observation_must_be_object")
        _exact_keys(row, {"stage", "samples", "errors",
                          "latency_p95_ms", "soak_seconds"}, "observation")
        stage = stages[index]
        if _label(row["stage"], "stage", limit=64) != stage["name"]:
            raise RolloutRejected("observations_out_of_stage_order")
        samples = _int(row["samples"], "samples")
        errors = _int(row["errors"], "errors")
        if errors > samples:
            raise RolloutRejected("errors_exceed_samples")
        latency = _num(row["latency_p95_ms"], "latency_p95_ms",
                       maximum=600_000.0)
        soak = _num(row["soak_seconds"], "soak_seconds",
                    maximum=31_536_000.0)
        reasons, holds = [], []
        upper = (wilson_upper_bound(errors, samples)
                 if samples else None)
        if samples < stage["min_samples"]:
            holds.append("insufficient_samples")
        elif upper is not None and upper > stage["max_error_rate"]:
            reasons.append("error_rate_upper_bound_above_ceiling")
        if latency > stage["max_latency_p95_ms"]:
            reasons.append("latency_above_ceiling")
        if soak < stage["min_soak_seconds"]:
            holds.append("soak_incomplete")
        verdict = ("breach" if reasons else
                   "hold" if holds else "passed")
        stage_results.append({
            "stage": stage["name"],
            "paper_traffic_percent": stage["paper_traffic_percent"],
            "samples": samples, "errors": errors,
            "observed_error_rate": (errors / samples) if samples else None,
            "error_rate_wilson_upper": upper,
            "latency_p95_ms": latency, "soak_seconds": soak,
            "verdict": verdict, "breach_reasons": reasons,
            "hold_reasons": holds,
        })
        if decision is None and verdict == "breach":
            decision = "rollback_recommended"
        elif decision is None and verdict == "hold":
            decision = "hold"
        if verdict != "passed":
            if index != len(observations) - 1:
                raise RolloutRejected(
                    "observations_continue_past_unpassed_stage")
            break

    next_stage = None
    if decision is None:
        if len(stage_results) == len(stages):
            decision = "ready_for_paper_promotion_review"
        else:
            decision = "advance_to_next_stage"
            next_stage = stages[len(stage_results)]["name"]

    schema_step = (
        "no_schema_change_to_revert" if cand_schema == inc_schema else
        "run_reversible_down_migration" if reversible else
        "schema_rollback_blocked_irreversible_migration")
    rollback_plan = [
        {"step": 1, "action": "disable_candidate_feature_flag",
         "target_version": candidate, "executable": False,
         "requires_operator_approval": True},
        {"step": 2, "action": "shift_paper_traffic_to_incumbent",
         "target_version": incumbent, "executable": False,
         "requires_operator_approval": True},
        {"step": 3, "action": schema_step,
         "target_version": incumbent, "executable": False,
         "requires_operator_approval": True},
        {"step": 4, "action": "verify_incumbent_health_window",
         "target_version": incumbent, "executable": False,
         "requires_operator_approval": True},
    ]
    plan_id = _canonical_digest({
        "candidate": candidate, "incumbent": incumbent,
        "artifact_digest": claimed,
        "stages": [s["name"] for s in stages]})
    return {
        "system": SYSTEM_ID, "primitive": "deployment_rollout_engine",
        "plan_id": plan_id,
        "candidate_version": candidate, "incumbent_version": incumbent,
        "decision": decision, "next_stage": next_stage,
        "blockers": blockers,
        "artifact_digest_matches": digest_matches,
        "computed_manifest_digest_sha256": computed,
        "rollback_possible": not any(
            b in blockers for b in
            ("irreversible_migration_rollback_impossible",
             "feature_flag_kill_switch_missing")),
        "stages": stages, "stage_results": stage_results,
        "rollback_plan": rollback_plan,
        "evidence_source": "caller_supplied_unverified",
        "deployed": False, "production_deployment_authorized": False,
        "mode": "paper_only", "execution_enabled": False,
        "live_trading_authorized": False,
    }
