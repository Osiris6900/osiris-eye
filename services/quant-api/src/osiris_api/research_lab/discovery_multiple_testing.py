"""System 19 (Strategy Discovery) deepening — multiple-testing control.

Trying 1,000 strategy variants and reporting the best p-value is how
false discoveries are manufactured.  The registry note for system 19
already said "multiple-testing/OOS discipline required"; the deflated
Sharpe helper exists elsewhere, but no family-wise / FDR correction of
candidate p-values did.  This module provides:

* Bonferroni and Holm (family-wise error rate) adjusted p-values;
* Benjamini-Hochberg (false discovery rate) adjusted p-values, plus
  Benjamini-Yekutieli adjusted p-values: BH only controls FDR under
  independence / positive dependence, while strategy variants tried
  on the same data are arbitrarily (often negatively) dependent, so
  BH alone is anti-conservative there.  BY pays the harmonic factor
  c(m) = sum(1/i) and controls FDR under arbitrary dependence;
* hidden-trial penalisation: if ``total_trials`` exceeds the reported
  candidates, the unreported trials are padded in as p=1.0, so
  selectively reporting only the winners cannot shrink the correction.

Honest limits: corrections assume the reported p-values are themselves
valid (point-in-time, cost-aware, out-of-sample — other systems' job)
and that ``total_trials`` is disclosed honestly.  Surviving correction
is not a validated alpha.  Paper/research only.
"""
import math
from typing import Dict, List

MAX_CANDIDATES = 100_000
MAX_NAME_LENGTH = 256


def _pvalue(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"candidate {name} p_value must be a number")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError(f"candidate {name} p_value must be finite") \
            from None
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise ValueError(f"candidate {name} p_value must be in [0, 1]")
    return number


def adjust_pvalues(candidates, *, alpha=0.05, total_trials=None) -> Dict:
    """Adjust candidate p-values for multiple testing.

    candidates: [{"name": str, "p_value": float}, ...] with unique names.
    total_trials: every variant actually tried, including unreported
    ones; must be >= len(candidates) when supplied.
    """
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)):
        raise ValueError("alpha must be in (0, 1)")
    try:
        alpha = float(alpha)
    except OverflowError:
        raise ValueError("alpha must be in (0, 1)") from None
    if not math.isfinite(alpha) or not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if not isinstance(candidates, (list, tuple)) or not candidates:
        raise ValueError("candidates must be a non-empty sequence")
    if len(candidates) > MAX_CANDIDATES:
        raise ValueError(f"at most {MAX_CANDIDATES} candidates")
    names: List[str] = []
    seen_names = set()
    pvals: List[float] = []
    for i, cand in enumerate(candidates):
        if not isinstance(cand, dict) \
                or set(cand) != {"name", "p_value"}:
            raise ValueError(
                f"candidate {i} must have exactly name and p_value")
        name = cand["name"]
        if not isinstance(name, str) or not name \
                or name != name.strip() or len(name) > MAX_NAME_LENGTH \
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            raise ValueError(
                f"candidate {i} name must be a non-blank string"
                " without padding/control characters, at most"
                f" {MAX_NAME_LENGTH} characters")
        # Set membership: a list scan is O(n^2) equality checks on the
        # bounded 100k-candidate input (CPU blow-up, ~minutes).
        if name in seen_names:
            raise ValueError(f"duplicate candidate {name}")
        seen_names.add(name)
        names.append(name)
        pvals.append(_pvalue(cand.get("p_value"), name))

    reported = len(pvals)
    if total_trials is None:
        total_trials = reported
    if isinstance(total_trials, bool) \
            or not isinstance(total_trials, int) \
            or total_trials < reported or total_trials > MAX_CANDIDATES:
        raise ValueError(
            "total_trials must be an integer >= reported candidates "
            f"and <= {MAX_CANDIDATES}")
    hidden = total_trials - reported
    # Unreported trials enter as p=1.0: they can only make the
    # correction stricter, never weaker.
    family = pvals + [1.0] * hidden
    m = total_trials
    order = sorted(range(m), key=lambda i: family[i])

    bonferroni = [min(1.0, m * p) for p in family]
    holm = [1.0] * m
    running = 0.0
    for rank, idx in enumerate(order):
        running = max(running, (m - rank) * family[idx])
        holm[idx] = min(1.0, running)
    bh = [1.0] * m
    running = 1.0
    for rank in range(m - 1, -1, -1):
        idx = order[rank]
        running = min(running, m / (rank + 1) * family[idx])
        bh[idx] = min(1.0, running)
    # Benjamini-Yekutieli: same step-up shape as BH with the harmonic
    # factor c(m); valid under arbitrary dependence between trials.
    harmonic = sum(1.0 / i for i in range(1, m + 1))
    by = [1.0] * m
    running = 1.0
    for rank in range(m - 1, -1, -1):
        idx = order[rank]
        running = min(running, harmonic * m / (rank + 1) * family[idx])
        by[idx] = min(1.0, running)

    rows = [{
        "name": names[i],
        "p_value": pvals[i],
        "bonferroni_adjusted": bonferroni[i],
        "holm_adjusted": holm[i],
        "bh_adjusted": bh[i],
        "by_adjusted": by[i],
        "survives_bonferroni": bonferroni[i] < alpha,
        "survives_holm": holm[i] < alpha,
        "survives_bh_fdr": bh[i] < alpha,
        "survives_by_fdr": by[i] < alpha,
    } for i in range(reported)]
    survivors_holm = [r["name"] for r in rows if r["survives_holm"]]
    return {
        "alpha": alpha,
        "reported_candidates": reported,
        "total_trials": total_trials,
        "hidden_trials_penalised": hidden,
        "expected_false_positives_at_alpha": alpha * m,
        "candidates": rows,
        "survivors_holm": survivors_holm,
        "survivors_bh_fdr": [r["name"] for r in rows
                             if r["survives_bh_fdr"]],
        "survivors_by_fdr": [r["name"] for r in rows
                             if r["survives_by_fdr"]],
        "by_harmonic_factor": harmonic,
        "dependence_note": (
            "BH assumes independence/positive dependence; BY controls "
            "FDR under arbitrary dependence between trials"),
        "verdict": ("survivors_after_family_wise_correction"
                    if survivors_holm
                    else "no_survivor_after_correction"),
        "validated_alpha": False,
        "live_execution": False,
        "live_trading_authorized": False,
    }
