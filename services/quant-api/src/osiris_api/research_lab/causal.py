"""#415 Causal inference slice — explicit hypotheses and falsification.

Deterministic research primitives, deliberately conservative:

* ``validate_spec`` requires a stated hypothesis (treatment, outcome,
  expected direction), confounders measured *before* treatment (a
  post-treatment "confounder" is a bad control / collider and fails),
  a point-in-time dataset reference, and a falsification plan.  Anything
  missing fails closed — an unspecified causal claim is not evaluated.
* ``estimate_effect`` is a difference in means with a seeded permutation
  p-value (exact enumeration when the combination count is small), plus
  a placebo check on a pre-treatment outcome: a "significant" placebo
  effect falsifies the design and the verdict says so.

No causal claim is certified here; this is the bookkeeping that stops
leaky or unfalsifiable claims from being presented as evidence.
"""
import itertools
import math
import random
from datetime import datetime, timezone
from typing import Dict, Optional

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False




def _parse(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else None


def validate_spec(spec) -> Dict:
    """Validate a causal hypothesis spec; itemise every problem."""
    problems = []
    if not isinstance(spec, dict):
        return {"pass": False, "problems": ["spec must be a dict"],
                "live_execution": False, "live_trading_authorized": False}
    for field in ("treatment", "outcome", "dataset_ref",
                  "falsification_plan"):
        if not isinstance(spec.get(field), str) \
                or not spec[field].strip() or len(spec[field]) > 512:
            problems.append(f"{field} required")
    def _norm(value):
        return value.strip().casefold() if isinstance(value, str) else None
    if _norm(spec.get("treatment")) is not None \
            and _norm(spec.get("treatment")) == _norm(spec.get("outcome")):
        problems.append("treatment and outcome must differ")
    if spec.get("expected_direction") not in ("positive", "negative",
                                              "two_sided"):
        problems.append("expected_direction must be positive/negative/"
                        "two_sided")
    treatment_at = _parse(spec.get("treatment_at"))
    if treatment_at is None:
        problems.append("treatment_at must be timezone-aware ISO-8601")
    confounders = spec.get("confounders")
    if not isinstance(confounders, (list, tuple)):
        problems.append("confounders must be a list (possibly empty only "
                        "with justification)")
        confounders = []
    elif len(confounders) > 100:
        problems.append("confounders must be at most 100")
        confounders = confounders[:100]
    elif not confounders and not (
            isinstance(spec.get("no_confounders_justification"), str)
            and spec["no_confounders_justification"].strip()):
        problems.append("empty confounders need "
                        "no_confounders_justification")
    seen = set()
    for confounder in confounders:
        if not isinstance(confounder, dict) \
                or not isinstance(confounder.get("name"), str) \
                or not confounder["name"].strip() \
                or len(confounder["name"]) > 128:
            problems.append("each confounder needs a name")
            continue
        # " Age " / "age" / "Dose" vs treatment "dose" are the same
        # variable: casing/whitespace must not launder a duplicate or
        # a treatment-as-confounder past the spec check.
        name = confounder["name"].strip()
        if name.casefold() in seen:
            problems.append(f"duplicate confounder {name}")
        seen.add(name.casefold())
        if name.casefold() in (_norm(spec.get("treatment")),
                               _norm(spec.get("outcome"))):
            problems.append(f"confounder {name} is treatment/outcome")
        measured = _parse(confounder.get("measured_at"))
        if measured is None:
            problems.append(f"confounder {name} needs timezone-aware "
                            "measured_at")
        elif treatment_at is not None and measured >= treatment_at:
            problems.append(
                f"confounder {name} measured at/after treatment "
                "(bad control)")
    return {"pass": not problems, "problems": problems,
            "confounders": sorted(seen), "live_execution": False,
            "live_trading_authorized": False}


MAX_SAMPLE = 100_000
MAX_PERMUTATIONS = 100_000
# Shuffle work budget: permutations * pooled size.  Without it a caller
# could hang the worker with permutations=10**12 or huge samples.
MAX_PERMUTATION_WORK = 20_000_000


def _sample(name, values):
    if not isinstance(values, (list, tuple)) or len(values) < 2:
        raise ValueError(f"{name} needs at least 2 observations")
    if len(values) > MAX_SAMPLE:
        raise ValueError(f"{name} exceeds {MAX_SAMPLE} observations")
    out = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not _finite(value):
            raise ValueError(f"{name} values must be finite numbers")
        out.append(float(value))
    return out


def _permutation_pvalue(treated, control, observed, seed, permutations):
    pooled = treated + control
    n_treated, total = len(treated), len(pooled)
    combos = math.comb(total, n_treated)
    if combos <= 2000:  # exact enumeration, fully deterministic
        extreme = 0
        for idx in itertools.combinations(range(total), n_treated):
            chosen = set(idx)
            t = [pooled[i] for i in idx]
            c = [pooled[i] for i in range(total) if i not in chosen]
            if abs(_mean(t) - _mean(c)) >= abs(observed) \
                    - 1e-12:
                extreme += 1
        return extreme / combos, "exact"
    if permutations * total > MAX_PERMUTATION_WORK:
        raise ValueError("permutation work budget exceeded; "
                         "reduce permutations or sample size")
    rng = random.Random(seed)
    extreme = 0
    for _ in range(permutations):
        shuffled = pooled[:]
        rng.shuffle(shuffled)
        t, c = shuffled[:n_treated], shuffled[n_treated:]
        if abs(_mean(t) - _mean(c)) >= abs(observed):
            extreme += 1
    return (extreme + 1) / (permutations + 1), "permutation"


def _mean(values):
    # Scaled mean: sum()/fmean overflow on same-sign extremes such as
    # [1e308, 1e308] even though the mean itself is representable.
    scale = max(abs(v) for v in values)
    if scale == 0.0:
        return 0.0
    return scale * (sum(v / scale for v in values) / len(values))


def _effect(treated, control):
    # A genuine difference beyond float range fails closed instead of
    # returning inf with a no_effect_detected verdict.
    effect = _mean(treated) - _mean(control)
    if not math.isfinite(effect):
        raise ValueError("effect size is not finite")
    return effect


def estimate_effect(treated, control, *, placebo_treated=None,
                    placebo_control=None, seed=7, permutations=999,
                    alpha=0.05) -> Dict:
    """Difference in means + permutation p-value + placebo falsification."""
    treated, control = _sample("treated", treated), _sample("control",
                                                             control)
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) \
            or not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if isinstance(permutations, bool) \
            or not isinstance(permutations, int) \
            or not 99 <= permutations <= MAX_PERMUTATIONS:
        raise ValueError(
            f"permutations must be an integer in [99, {MAX_PERMUTATIONS}]")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if permutations * (len(treated) + len(control)) \
            > MAX_PERMUTATION_WORK and math.comb(
                len(treated) + len(control), len(treated)) > 2000:
        raise ValueError("permutation work budget exceeded; "
                         "reduce permutations or sample size")
    effect = _effect(treated, control)
    pvalue, method = _permutation_pvalue(treated, control, effect, seed,
                                         permutations)
    out = {"effect": effect, "p_value": pvalue, "method": method,
           "n_treated": len(treated), "n_control": len(control),
           "significant": pvalue < alpha, "placebo": None,
           "falsified": False, "live_execution": False,
           "live_trading_authorized": False}
    if (placebo_treated is None) != (placebo_control is None):
        raise ValueError("placebo needs both treated and control samples")
    if placebo_treated is not None:
        pt = _sample("placebo_treated", placebo_treated)
        pc = _sample("placebo_control", placebo_control)
        placebo_effect = _effect(pt, pc)
        placebo_p, _ = _permutation_pvalue(pt, pc, placebo_effect, seed,
                                           permutations)
        out["placebo"] = {"effect": placebo_effect, "p_value": placebo_p,
                          "significant": placebo_p < alpha}
        # A significant pre-treatment "effect" falsifies the design: the
        # groups already differed before treatment existed.
        out["falsified"] = placebo_p < alpha
    out["verdict"] = ("falsified_by_placebo" if out["falsified"]
                      else "effect_detected" if out["significant"]
                      else "no_effect_detected")
    return out
