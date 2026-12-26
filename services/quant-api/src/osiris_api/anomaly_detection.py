"""System 48: Anomaly Detection (dedicated module).

Univariate ensemble over a caller-supplied series:

- robust z-score (median / MAD, with an IQR fallback when MAD is
  zero; a constant series fails closed instead of dividing by 0);
- causal EWMA-residual z-score (each point judged only against
  data before it, so flags never use the future).

The ensemble score is the mean of the two absolute z-scores.
Optionally, aligned multivariate ``features`` are scored with a
shrinkage-covariance Mahalanobis distance (diagonal shrinkage,
Gauss-Jordan inverse, dimension capped) and a Wilson-Hilferty
chi-square threshold approximation, labelled as an approximation.

If caller ``labels`` are supplied, precision/recall/F1/false-
positive-rate are reported *on those labels only* -- in-sample
calibration evidence, never a validated detector:
``labelled_event_calibration_validated`` stays False and the
system stays partial in the 70-system registry.  Paper-only;
an anomaly flag blocks nothing and authorizes nothing by itself.
"""
from __future__ import annotations

import math
from typing import Any

from ._systems_a_common import (
    PAPER_ONLY,
    aligned_series,
    finite,
    mean,
    series,
)

_MAX_OBSERVATIONS = 50_000
_MAX_FEATURES = 8
_MAX_FLAGGED_REPORTED = 100


def _quantile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _robust_z(values: list[float]) -> tuple[list[float], str]:
    ordered = sorted(values)
    median = _quantile(ordered, 0.5)
    mad = _quantile(sorted(abs(v - median) for v in values), 0.5)
    scale = 1.4826 * mad
    method = "median_mad"
    if scale == 0.0:
        iqr = _quantile(ordered, 0.75) - _quantile(ordered, 0.25)
        scale = iqr / 1.349
        method = "median_iqr_fallback_mad_zero"
    if scale == 0.0:
        raise ValueError("series is constant; anomaly scale is undefined")
    return [(v - median) / scale for v in values], method


def _ewma_residual_z(values: list[float],
                     alpha: float) -> tuple[list[float], int]:
    """Causal: point t is scored against EWMA of points before t.

    Returns (scores, warmup_points): points scored while the EWMA
    variance was still 0 get z=0 by construction -- an early spike
    there is invisible to this half of the ensemble, and the count
    is reported instead of letting 0.0 read as "normal".
    """
    scores = [0.0]
    warmup = 1
    level = values[0]
    var = 0.0
    for t in range(1, len(values)):
        residual = values[t] - level
        scale = math.sqrt(var) if var > 0 else 0.0
        if scale > 0:
            scores.append(residual / scale)
        else:
            scores.append(0.0)
            warmup += 1
        var = (1 - alpha) * var + alpha * residual ** 2
        level = (1 - alpha) * level + alpha * values[t]
    return scores, warmup


def _rescale_extreme(values: list[float]) -> list[float]:
    """Scale-invariant scores must not overflow/underflow on units.

    Values around 1e308 crashed residual**2 with OverflowError (not
    a fail-closed ValueError); values around 1e-200 underflowed the
    scale to a fake constant series.  Robust/EWMA z-scores are
    unchanged by a positive rescale.
    """
    scale = max(abs(v) for v in values)
    if scale == 0.0 or 1e-50 <= scale <= 1e50:
        return values
    return [v / scale for v in values]


def _require_finite_result(value: Any) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("anomaly result is not finite")
    elif isinstance(value, dict):
        for item in value.values():
            _require_finite_result(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_finite_result(item)


def _invert(matrix: list[list[float]]) -> list[list[float]]:
    """Gauss-Jordan inverse with partial pivoting; fails closed."""
    n = len(matrix)
    aug = [row[:] + [1.0 if i == j else 0.0 for j in range(n)]
           for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            raise ValueError("feature covariance is singular even "
                             "after shrinkage")
        aug[col], aug[pivot] = aug[pivot], aug[col]
        divisor = aug[col][col]
        aug[col] = [v / divisor for v in aug[col]]
        for row in range(n):
            if row != col and aug[row][col] != 0.0:
                factor = aug[row][col]
                aug[row] = [v - factor * p
                            for v, p in zip(aug[row], aug[col])]
    return [row[n:] for row in aug]


def _mahalanobis(features: dict[str, list[float]],
                 shrinkage: float) -> dict[str, Any]:
    names = sorted(features)
    k = len(names)
    n = len(features[names[0]])
    # Per-feature rescale by max |value|: Mahalanobis distance (and
    # diagonal shrinkage) is invariant under it, but the inverse's
    # absolute 1e-12 pivot floor is not -- features in 1e-100 units
    # were declared singular and 1e200 units overflowed covariance.
    scaled: dict[str, list[float]] = {}
    for name in names:
        peak = max(abs(x) for x in features[name])
        scaled[name] = ([v / peak for v in features[name]]
                        if peak > 0 else list(features[name]))
    features = scaled
    means = {name: mean(features[name]) for name in names}
    cov = [[sum((features[a][t] - means[a]) * (features[b][t] - means[b])
                 for t in range(n)) / (n - 1) for b in names]
           for a in names]
    for i in range(k):
        for j in range(k):
            target = cov[i][i] if i == j else 0.0
            cov[i][j] = (1 - shrinkage) * cov[i][j] + shrinkage * target
        if cov[i][i] <= 0:
            raise ValueError(f"feature {names[i]} is constant")
    inverse = _invert(cov)
    distances = []
    for t in range(n):
        diff = [features[name][t] - means[name] for name in names]
        dist_sq = sum(diff[i] * inverse[i][j] * diff[j]
                      for i in range(k) for j in range(k))
        distances.append(math.sqrt(max(dist_sq, 0.0)))
    # Wilson-Hilferty approximation to the chi-square(k) 99% point.
    z99 = 2.3263478740408408
    chi2_99 = k * (1 - 2 / (9 * k) + z99 * math.sqrt(2 / (9 * k))) ** 3
    threshold = math.sqrt(chi2_99)
    flagged = [t for t, d in enumerate(distances) if d > threshold]
    return {
        "features": names,
        "shrinkage_to_diagonal": shrinkage,
        "distance_threshold": threshold,
        "threshold_method": "wilson_hilferty_chi2_99pct_approximation",
        "flagged_count": len(flagged),
        "flagged_fraction": len(flagged) / n,
        "flagged_indexes": flagged[:_MAX_FLAGGED_REPORTED],
        "distance_scope": "in_sample_mean_covariance_masking_possible",
        "max_distance": max(distances),
        "max_distance_index": distances.index(max(distances)),
    }


def evaluate_anomaly(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    allowed = {"values", "threshold", "ewma_alpha", "labels",
               "features", "shrinkage"}
    unknown = set(payload) - allowed
    if unknown:
        raise ValueError(f"unknown fields: {sorted(unknown)}")
    values = series(payload.get("values"), "values", min_len=30)
    n = len(values)
    if n > _MAX_OBSERVATIONS:
        raise ValueError(f"at most {_MAX_OBSERVATIONS} observations")
    threshold = finite(payload.get("threshold", 3.5), "threshold")
    if threshold <= 0:
        raise ValueError("threshold must be > 0")
    alpha = finite(payload.get("ewma_alpha", 0.1), "ewma_alpha")
    if not 0.0 < alpha < 1.0:
        raise ValueError("ewma_alpha must be in (0, 1)")
    if payload.get("features") is None and payload.get("shrinkage") is not None:
        # Silently ignoring a supplied shrinkage would let a caller
        # believe a Mahalanobis run happened when none did.
        raise ValueError("shrinkage requires features")

    scaled_values = _rescale_extreme(values)
    robust, robust_method = _robust_z(scaled_values)
    ewma, ewma_warmup = _ewma_residual_z(scaled_values, alpha)
    scores = [(abs(r) + abs(e)) / 2.0 for r, e in zip(robust, ewma)]
    flagged = [t for t, s in enumerate(scores) if s >= threshold]
    top = sorted(range(n), key=lambda t: scores[t], reverse=True)[:10]

    result: dict[str, Any] = {
        "system": 48, **PAPER_ONLY,
        "observations": n,
        "threshold": threshold,
        "ensemble": "mean(|robust_z|, |causal_ewma_residual_z|)",
        # The robust half uses the full series (future included), so
        # ensemble flags are not causal even though the EWMA half is.
        "score_causality": "robust_z_full_series_lookahead_"
                           "ewma_z_causal_ensemble_not_causal",
        "robust_method": robust_method,
        "ewma_alpha": alpha,
        "ewma_warmup_points_scored_zero": ewma_warmup,
        "threshold_scope": "caller_chosen_in_sample_not_calibrated",
        "flagged_count": len(flagged),
        "flagged_fraction": len(flagged) / n,
        "flagged_indexes": flagged[:_MAX_FLAGGED_REPORTED],
        "flagged_truncated": len(flagged) > _MAX_FLAGGED_REPORTED,
        "top_scores": [{"index": t, "score": scores[t],
                        "robust_z": robust[t], "ewma_z": ewma[t]}
                       for t in top],
        "labelled_event_calibration_validated": False,
    }

    labels = payload.get("labels")
    if labels is not None:
        if (not isinstance(labels, (list, tuple)) or len(labels) != n
                or any(isinstance(x, bool) is False
                       and x not in (0, 1) for x in labels)):
            raise ValueError("labels must be booleans or 0/1 aligned "
                             "with values")
        truth = [bool(x) for x in labels]
        flagged_set = set(flagged)
        tp = sum(1 for t in flagged_set if truth[t])
        fp = len(flagged_set) - tp
        fn = sum(1 for t in range(n) if truth[t] and t not in flagged_set)
        tn = n - tp - fp - fn
        precision = tp / (tp + fp) if tp + fp else None
        recall = tp / (tp + fn) if tp + fn else None
        # tp=0 with both fp and fn present is F1 = 0, not undefined:
        # the old `if precision and recall` reported None for a
        # detector that flagged only wrong points and missed every
        # labelled event -- the worst outcome read as "no score".
        if precision is None or recall is None:
            f1 = None
        elif precision + recall == 0:
            f1 = 0.0
        else:
            f1 = 2 * precision * recall / (precision + recall)
        result["label_evaluation"] = {
            "true_positives": tp, "false_positives": fp,
            "false_negatives": fn, "true_negatives": tn,
            "precision": precision, "recall": recall, "f1": f1,
            "false_positive_rate": fp / (fp + tn) if fp + tn else None,
            "true_negative_rate": tn / (fp + tn) if fp + tn else None,
            "scope": "in_sample_on_supplied_labels_only",
        }
    else:
        result["label_evaluation"] = None

    if payload.get("features") is not None:
        features = aligned_series(payload["features"], "features",
                                  min_len=30)
        if len({name.casefold() for name in features}) != len(features):
            # {"X": .., "x": ..} would double-count one feature in
            # the Mahalanobis distance under two names.
            raise ValueError(
                "features must be unique ignoring case")
        if len(features) > _MAX_FEATURES:
            raise ValueError(f"at most {_MAX_FEATURES} features")
        if len(next(iter(features.values()))) != n:
            raise ValueError("features must align with values length")
        shrinkage = finite(payload.get("shrinkage", 0.1), "shrinkage")
        if not 0.0 <= shrinkage < 1.0:
            raise ValueError("shrinkage must be in [0, 1)")
        result["mahalanobis"] = _mahalanobis(features, shrinkage)
    else:
        result["mahalanobis"] = None
    _require_finite_result(result)
    return result
