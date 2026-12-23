"""System 57 deepening: adjusted causal diagnostics + adversarial margin.

Existing research-lab code validates a causal spec and runs an
unadjusted difference-in-means with a placebo check. This engine adds
the adjustment / sensitivity / robustness layer, over caller-supplied
data only:

* stratified ATE with standard error and 95% interval (weights must
  sum to exactly 1 -- a silently renormalised weight would hide a
  misspecified population);
* Hajek inverse-propensity-weighted ATE with per-arm effective sample
  size and propensity-overlap diagnostics (propensities must lie in
  the open interval (0, 1); extreme propensities are flagged, and an
  arm with no observations fails closed);
* E-value sensitivity for a risk ratio (how strong unmeasured
  confounding would need to be to explain the association away);
* adversarial robustness of a linear score under an L-infinity
  perturbation: worst-case score range and the exact epsilon at which
  the decision flips.

Every section is a diagnostic. ``causal_claim_validated`` is always
False: adjustment over supplied numbers is not identification, and no
validated causal claim is made. Paper-only.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_f_common import (
    PAPER_ONLY,
    finite,
    mean,
    name,
    sample_variance,
    series,
    strict,
)

SYSTEM_ID = 57


def _stratified(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
        raise ValueError("strata must be a list of 1..100 strata")
    seen: set[str] = set()
    rows, weight_total = [], 0.0
    for i, item in enumerate(raw):
        strict(item, {"name", "population_weight", "treated_outcomes",
                      "control_outcomes"})
        stratum = name(item["name"], f"strata[{i}].name")
        if stratum in seen:
            raise ValueError(f"duplicate stratum {stratum!r}")
        seen.add(stratum)
        weight = finite(item["population_weight"],
                        f"strata[{i}].population_weight")
        if weight <= 0:
            raise ValueError(f"strata[{i}].population_weight must be > 0")
        weight_total += weight
        treated = series(item["treated_outcomes"],
                         f"strata[{i}].treated_outcomes", min_len=2)
        control = series(item["control_outcomes"],
                         f"strata[{i}].control_outcomes", min_len=2)
        effect = mean(treated) - mean(control)
        variance = weight ** 2 * (
            sample_variance(treated) / len(treated)
            + sample_variance(control) / len(control))
        rows.append({"name": stratum, "population_weight": weight,
                     "n_treated": len(treated), "n_control": len(control),
                     "effect": effect, "_variance": variance})
    if abs(weight_total - 1.0) > 1e-9:
        raise ValueError(
            f"strata population_weight must sum to 1, got {weight_total}")
    ate = sum(r["population_weight"] * r["effect"] for r in rows)
    standard_error = math.sqrt(sum(r.pop("_variance") for r in rows))
    return {"ate": ate, "standard_error": standard_error,
            "ci95": [ate - 1.96 * standard_error,
                     ate + 1.96 * standard_error],
            "strata": rows}


def _ipw(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, list) or not 2 <= len(raw) <= 10_000:
        raise ValueError("ipw_observations must be a list of 2..10000 rows")
    arms = {True: [], False: []}  # treated -> [(weight, outcome)]
    propensities = []
    for i, item in enumerate(raw):
        strict(item, {"outcome", "treated", "propensity"})
        outcome = finite(item["outcome"], f"ipw_observations[{i}].outcome")
        treated = item["treated"]
        if not isinstance(treated, bool):
            raise ValueError(f"ipw_observations[{i}].treated must be a bool")
        propensity = finite(item["propensity"],
                            f"ipw_observations[{i}].propensity")
        if not 0.0 < propensity < 1.0:
            raise ValueError(
                f"ipw_observations[{i}].propensity must be in (0, 1); "
                "0/1 means no overlap and IPW is undefined")
        propensities.append(propensity)
        weight = 1.0 / propensity if treated else 1.0 / (1.0 - propensity)
        arms[treated].append((weight, outcome))
    if not arms[True] or not arms[False]:
        raise ValueError("ipw_observations needs both treated and control rows")

    def hajek(rows: list[tuple[float, float]]) -> tuple[float, float]:
        total_weight = sum(w for w, _ in rows)
        mu = sum(w * y for w, y in rows) / total_weight
        ess = total_weight ** 2 / sum(w ** 2 for w, _ in rows)
        return mu, ess

    mu_treated, ess_treated = hajek(arms[True])
    mu_control, ess_control = hajek(arms[False])
    extreme = sum(1 for p in propensities if p < 0.05 or p > 0.95)
    return {
        "ate": mu_treated - mu_control,
        "mu_treated": mu_treated, "mu_control": mu_control,
        "n_treated": len(arms[True]), "n_control": len(arms[False]),
        "effective_sample_size_treated": ess_treated,
        "effective_sample_size_control": ess_control,
        "propensity_min": min(propensities),
        "propensity_max": max(propensities),
        "extreme_propensity_fraction": extreme / len(propensities),
        "overlap_warning": extreme > 0,
        "estimator": "hajek_ipw",
    }


def _e_value(risk_ratio: Any) -> dict[str, Any]:
    rr = finite(risk_ratio, "risk_ratio")
    if rr <= 0:
        raise ValueError("risk_ratio must be > 0")
    folded = rr if rr >= 1.0 else 1.0 / rr
    return {"risk_ratio": rr,
            "e_value": folded + math.sqrt(folded * (folded - 1.0))}


def _adversarial(raw: Any) -> dict[str, Any]:
    strict(raw, {"weights", "features", "threshold", "epsilon"})
    weights, features = raw["weights"], raw["features"]
    if not isinstance(weights, dict) or not weights \
            or not isinstance(features, dict):
        raise ValueError("adversarial.weights/features must be objects")
    if set(weights) != set(features):
        raise ValueError(
            "adversarial weights and features must name the same features")
    score = -finite(raw["threshold"], "adversarial.threshold")
    l1_norm = 0.0
    for feature in sorted(weights):
        name(feature, "adversarial feature")
        weight = finite(weights[feature], f"adversarial.weights.{feature}")
        value = finite(features[feature], f"adversarial.features.{feature}")
        score += weight * value
        l1_norm += abs(weight)
    if l1_norm == 0.0:
        raise ValueError("adversarial weights must not all be zero")
    epsilon = finite(raw["epsilon"], "adversarial.epsilon")
    if epsilon < 0:
        raise ValueError("adversarial.epsilon must be >= 0")
    worst_delta = epsilon * l1_norm
    return {
        "score": score,
        "decision_positive": score > 0,
        "epsilon": epsilon,
        "weight_l1_norm": l1_norm,
        "worst_case_score_range": [score - worst_delta, score + worst_delta],
        "robust_at_epsilon": abs(score) > worst_delta,
        "epsilon_to_flip": abs(score) / l1_norm,
        "perturbation_norm": "l_infinity",
    }


def evaluate_causal_adversarial(payload: dict[str, Any]) -> dict[str, Any]:
    strict(payload, set(),
           {"strata", "ipw_observations", "risk_ratio", "adversarial"})
    if not payload:
        raise ValueError(
            "supply at least one of strata, ipw_observations, "
            "risk_ratio, adversarial")
    result: dict[str, Any] = {
        "system": SYSTEM_ID,
        "primitive": "causal_adjustment_and_adversarial_margin",
        "stratified": _stratified(payload["strata"])
        if "strata" in payload else None,
        "ipw": _ipw(payload["ipw_observations"])
        if "ipw_observations" in payload else None,
        "sensitivity": _e_value(payload["risk_ratio"])
        if "risk_ratio" in payload else None,
        "adversarial": _adversarial(payload["adversarial"])
        if "adversarial" in payload else None,
        "causal_claim_validated": False,
        "diagnostic_only": True,
        "evidence_class": "caller_supplied_snapshot",
        **PAPER_ONLY,
    }
    return result
