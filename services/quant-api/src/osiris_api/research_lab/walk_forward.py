"""System 17 (Backtesting Engine) deepening — walk-forward planning.

Point-in-time/cost integrity checks exist; what was missing is the
fold geometry that keeps a backtest honest in the first place:

* expanding or rolling walk-forward folds over ``n_observations``;
* a purge gap between train end and test start (labels that look
  forward overlap the test window otherwise);
* an embargo after each test window before its data may re-enter
  training in later folds (rolling mode only: an expanding train
  window starts at 0 and always contains the embargoed indices, so
  embargo + expanding is rejected instead of silently ignored while
  still reporting leakage-free geometry);
* a leakage audit of the produced folds (train/test disjoint, purge
  honoured, test windows ordered and non-overlapping);
* train-vs-test score decay, so in-sample brilliance that evaporates
  out of sample is a number, not a vibe.

Honest limits: correct fold geometry does not make a backtest true --
survivorship, licensed history, costs and corporate actions are
separate gates, and score decay on caller-supplied scores proves
nothing about a strategy.  Paper/research only.
"""
import math
import statistics
from typing import Dict, List, Optional

MAX_OBSERVATIONS = 10_000_000
MAX_FOLDS = 10_000
MODES = ("expanding", "rolling")


def _integer(value, label, *, minimum, maximum=MAX_OBSERVATIONS):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be in [{minimum}, {maximum}]")
    return value


def plan_walk_forward(n_observations, *, train_size, test_size,
                      purge=0, embargo=0, mode="expanding",
                      step: Optional[int] = None,
                      label_horizon=0) -> Dict:
    """Produce purged walk-forward folds as [start, end) index ranges.

    Raises ValueError on malformed geometry (fail-closed).  A plan with
    zero feasible folds is reported as such, not raised, because "your
    history is too short for that geometry" is an answer.
    """
    n = _integer(n_observations, "n_observations", minimum=1)
    train = _integer(train_size, "train_size", minimum=1)
    test = _integer(test_size, "test_size", minimum=1)
    purge = _integer(purge, "purge", minimum=0)
    embargo = _integer(embargo, "embargo", minimum=0)
    label_horizon = _integer(label_horizon, "label_horizon", minimum=0)
    if purge < label_horizon:
        # A label looking `label_horizon` ahead from the last train
        # row reads into the test window unless purge covers it;
        # reporting leakage-free geometry then would be false.
        raise ValueError(
            "purge must be at least label_horizon so train labels "
            "cannot read into the test window")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if embargo > 0 and mode == "expanding":
        raise ValueError(
            "embargo cannot be honoured in expanding mode "
            "(train window always re-includes embargoed indices); "
            "use mode='rolling'")
    step = test if step is None else _integer(step, "step", minimum=1)

    folds: List[Dict] = []
    test_start = train + purge
    embargo_until = 0  # first index allowed back into rolling training
    while test_start + test <= n:
        if len(folds) >= MAX_FOLDS:
            raise ValueError(f"plan exceeds {MAX_FOLDS} folds; widen step")
        train_end = test_start - purge
        train_start = 0 if mode == "expanding" else train_end - train
        if mode == "rolling" and embargo > 0 \
                and train_start < embargo_until:
            # Embargoed data would re-enter training: slide the whole
            # fold forward until the window clears the embargo.
            shift = embargo_until - train_start
            test_start += shift
            continue
        folds.append({
            "fold": len(folds),
            "train_start": train_start, "train_end": train_end,
            "purge_start": train_end, "purge_end": test_start,
            "test_start": test_start, "test_end": test_start + test,
            "train_observations": train_end - train_start,
            "test_observations": test,
        })
        embargo_until = test_start + test + embargo
        test_start += step

    violations = []
    previous_test_end = None
    for fold in folds:
        if embargo > 0 and previous_test_end is not None \
                and fold["train_start"] < previous_test_end + embargo \
                and previous_test_end < fold["train_end"]:
            violations.append(
                f"fold {fold['fold']}: embargo not honoured")
        if fold["train_end"] > fold["test_start"] - purge:
            violations.append(f"fold {fold['fold']}: purge not honoured")
        if fold["train_start"] < fold["test_end"] \
                and fold["test_start"] < fold["train_end"]:
            violations.append(f"fold {fold['fold']}: train/test overlap")
        if previous_test_end is not None \
                and fold["test_start"] < previous_test_end:
            violations.append(
                f"fold {fold['fold']}: test windows overlap or unordered")
        previous_test_end = fold["test_end"]
    # Unique tested indices: overlapping test windows (step < test_size)
    # must not double-count coverage past 1.0.  Interval union, not a
    # per-index set (test windows can span millions of observations).
    tested = 0
    union_start = union_end = None
    for f in folds:
        if union_start is None:
            union_start, union_end = f["test_start"], f["test_end"]
        elif f["test_start"] <= union_end:
            union_end = max(union_end, f["test_end"])
        else:
            tested += union_end - union_start
            union_start, union_end = f["test_start"], f["test_end"]
    if union_start is not None:
        tested += union_end - union_start
    return {
        "system": 17,
        "mode": mode,
        "n_observations": n,
        "train_size": train, "test_size": test,
        "purge": purge, "embargo": embargo, "step": step,
        "label_horizon": label_horizon,
        "label_horizon_evaluated": label_horizon > 0,
        "folds": folds,
        "fold_count": len(folds),
        "tested_observations": tested,
        "test_coverage_fraction": tested / n,
        "leakage_violations": violations,
        "leakage_free_geometry": not violations,
        "verdict": ("invalid_geometry" if violations
                    else "planned" if folds
                    else "insufficient_history"),
        "licensed_history_validated": False,
        "survivorship_checked": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }


def evaluate_score_decay(train_scores, test_scores) -> Dict:
    """Compare in-sample vs out-of-sample scores fold by fold."""
    for label, scores in (("train_scores", train_scores),
                          ("test_scores", test_scores)):
        if not isinstance(scores, (list, tuple)) or not scores:
            raise ValueError(f"{label} must be a non-empty sequence")
        if len(scores) > MAX_FOLDS:
            raise ValueError(f"{label} exceeds {MAX_FOLDS}")
    if len(train_scores) != len(test_scores):
        raise ValueError("train_scores and test_scores length mismatch")

    def _clean(scores, label):
        cleaned = []
        for i, value in enumerate(scores):
            if isinstance(value, bool) \
                    or not isinstance(value, (int, float)):
                raise ValueError(f"{label}[{i}] must be a number")
            try:
                number = float(value)
            except OverflowError:
                raise ValueError(f"{label}[{i}] must be finite") from None
            if not math.isfinite(number):
                raise ValueError(f"{label}[{i}] must be finite")
            cleaned.append(number)
        return cleaned

    train = _clean(train_scores, "train_scores")
    test = _clean(test_scores, "test_scores")
    try:
        mean_train = statistics.fmean(train)
        mean_test = statistics.fmean(test)
    except OverflowError:
        raise ValueError("score means are not finite") from None
    if not (math.isfinite(mean_train) and math.isfinite(mean_test)
            and math.isfinite(mean_train - mean_test)):
        raise ValueError("score means are not finite")
    return {
        "system": 17,
        "folds": len(train),
        "mean_train_score": mean_train,
        "mean_test_score": mean_test,
        "mean_decay": mean_train - mean_test,
        # Undefined (None), never fabricated, when in-sample mean is 0.
        "retention_ratio": (mean_test / mean_train
                            if mean_train != 0
                            and math.isfinite(mean_test / mean_train)
                            else None),
        "folds_test_below_train": sum(
            1 for a, b in zip(train, test) if b < a),
        "thresholds_calibrated": False,
        "strategy_validated": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "paper_only": True,
    }
