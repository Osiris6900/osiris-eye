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

from ._systems_f_common import PAPER_ONLY, name, strict
from ._systems_f_common import finite as _finite_raw
from ._systems_f_common import series as _series_raw

SYSTEM_ID = 57


def finite(value, field):
    try:
        return _finite_raw(value, field)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{field} must be a finite number") from None


def series(value, field, *, min_len=1):
    try:
        return _series_raw(value, field, min_len=min_len)
    except OverflowError:
        raise ValueError(f"{field} must contain finite numbers") from None


def _require_finite(value, field):
    """Computed results overflow too: finite inputs produced inf/NaN
    ATEs, E-values and scores that JSON consumers cannot represent and
    that read as extreme-but-real effects. Fail closed instead."""
    if not math.isfinite(value):
        raise ValueError(f"{field} is not finite for the supplied data")
    return value


def _scaled_mean(values):
    try:
        return math.fsum(values) / len(values)
    except OverflowError:
        scale = max(abs(v) for v in values)
        return scale * (math.fsum(v / scale for v in values) / len(values))


def _scaled_variance(values):
    if len(values) < 2:
        return 0.0
    m = _scaled_mean(values)
    scale = max(abs(v - m) for v in values)
    if scale == 0.0:
        return 0.0
    scaled = math.fsum(((v - m) / scale) ** 2 for v in values) \
        / (len(values) - 1)
    return _require_finite(scale * scale * scaled, "stratum variance")


def _stratified(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 100:
        raise ValueError("strata must be a list of 1..100 strata")
    seen: set[str] = set()
    rows, weight_total = [], 0.0
    for i, item in enumerate(raw):
        strict(item, {"name", "population_weight", "treated_outcomes",
                      "control_outcomes"})
        stratum = name(item["name"], f"strata[{i}].name")
        if stratum.casefold() in seen:
            raise ValueError(f"duplicate stratum {stratum!r}")
        seen.add(stratum.casefold())
        weight = finite(item["population_weight"],
                        f"strata[{i}].population_weight")
        if weight <= 0 or weight > 1:
            raise ValueError(
                f"strata[{i}].population_weight must be in (0, 1]")
        weight_total += weight
        treated = series(item["treated_outcomes"],
                         f"strata[{i}].treated_outcomes", min_len=2)
        control = series(item["control_outcomes"],
                         f"strata[{i}].control_outcomes", min_len=2)
        effect = _require_finite(
            _scaled_mean(treated) - _scaled_mean(control),
            f"strata[{i}] effect")
        variance = _require_finite(weight ** 2 * (
            _scaled_variance(treated) / len(treated)
            + _scaled_variance(control) / len(control)),
            f"strata[{i}] variance contribution")
        rows.append({"name": stratum, "population_weight": weight,
                     "n_treated": len(treated), "n_control": len(control),
                     "effect": effect, "_variance": variance})
    if abs(weight_total - 1.0) > 1e-9:
        raise ValueError(
            f"strata population_weight must sum to 1, got {weight_total}")
    ate = _require_finite(
        math.fsum(r["population_weight"] * r["effect"] for r in rows),
        "stratified ate")
    standard_error = _require_finite(
        math.sqrt(_require_finite(
            math.fsum(r.pop("_variance") for r in rows),
            "stratified variance")), "stratified standard_error")
    ci95 = [_require_finite(ate - 1.96 * standard_error, "ci95 lower"),
            _require_finite(ate + 1.96 * standard_error, "ci95 upper")]
    return {"ate": ate, "standard_error": standard_error,
            "ci95": ci95, "strata": rows}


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
        if not math.isfinite(weight):
            # A subnormal propensity makes the IPW weight overflow and
            # the Hajek mean NaN; that is no-overlap, not an estimate.
            raise ValueError(
                f"ipw_observations[{i}].propensity is too extreme: "
                "inverse weight is not finite")
        arms[treated].append((weight, outcome))
    if not arms[True] or not arms[False]:
        raise ValueError("ipw_observations needs both treated and control rows")

    def hajek(rows: list[tuple[float, float]]) -> tuple[float, float]:
        # Scale-invariant form: raw weight/outcome products overflow
        # even when the weighted mean itself is representable.
        w_scale = max(w for w, _ in rows)
        y_scale = max(abs(y) for _, y in rows)
        weights = [w / w_scale for w, _ in rows]
        total_weight = math.fsum(weights)
        if y_scale == 0.0:
            mu = 0.0
        else:
            mu = y_scale * (math.fsum(
                w * (y / y_scale) for w, (_, y) in zip(weights, rows))
                / total_weight)
        ess = total_weight ** 2 / math.fsum(w ** 2 for w in weights)
        return (_require_finite(mu, "ipw arm mean"),
                _require_finite(ess, "ipw effective sample size"))

    mu_treated, ess_treated = hajek(arms[True])
    mu_control, ess_control = hajek(arms[False])
    extreme = sum(1 for p in propensities if p < 0.05 or p > 0.95)
    return {
        "ate": _require_finite(mu_treated - mu_control, "ipw ate"),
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
    if not math.isfinite(folded):
        raise ValueError("risk_ratio is too extreme: e_value is not finite")
    e_value = folded + math.sqrt(folded) * math.sqrt(folded - 1.0) \
        if folded > 1.0 else 1.0
    return {"risk_ratio": rr,
            "e_value": _require_finite(e_value, "e_value")}


def _adversarial(raw: Any) -> dict[str, Any]:
    strict(raw, {"weights", "features", "threshold", "epsilon"})
    weights, features = raw["weights"], raw["features"]
    if not isinstance(weights, dict) or not weights \
            or not isinstance(features, dict):
        raise ValueError("adversarial.weights/features must be objects")
    if set(weights) != set(features):
        raise ValueError(
            "adversarial weights and features must name the same features")
    if len(weights) > 1000:
        raise ValueError("adversarial features must be at most 1000")
    terms = [-finite(raw["threshold"], "adversarial.threshold")]
    abs_weights = []
    for feature in sorted(weights):
        name(feature, "adversarial feature")
        weight = finite(weights[feature], f"adversarial.weights.{feature}")
        value = finite(features[feature], f"adversarial.features.{feature}")
        terms.append(_require_finite(weight * value,
                                     f"adversarial term {feature}"))
        abs_weights.append(abs(weight))
    try:
        score = _require_finite(math.fsum(terms), "adversarial score")
        l1_norm = _require_finite(math.fsum(abs_weights),
                                  "adversarial weight_l1_norm")
    except OverflowError:
        raise ValueError("adversarial score is not finite") from None
    if l1_norm == 0.0:
        raise ValueError("adversarial weights must not all be zero")
    epsilon = finite(raw["epsilon"], "adversarial.epsilon")
    if epsilon < 0:
        raise ValueError("adversarial.epsilon must be >= 0")
    worst_delta = _require_finite(epsilon * l1_norm,
                                  "adversarial worst-case delta")
    return {
        "score": score,
        "decision_positive": score > 0,
        "epsilon": epsilon,
        "weight_l1_norm": l1_norm,
        "worst_case_score_range": [
            _require_finite(score - worst_delta, "worst-case lower"),
            _require_finite(score + worst_delta, "worst-case upper")],
        "robust_at_epsilon": abs(score) > worst_delta,
        "epsilon_to_flip": _require_finite(abs(score) / l1_norm,
                                           "epsilon_to_flip"),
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
