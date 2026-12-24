"""#389 Transaction-cost analysis: square-root impact estimate, paper-only.

Honest labeling (R3): the square-root heuristic with a textbook ``k`` is NOT
calibrated, and this module no longer claims otherwise. ``calibrated`` is
True only when the caller supplies structurally valid, internally consistent
calibration evidence (dataset hash, sample count, fitted ``k`` actually used,
method, scope, fresh calibration timestamp). Even then the evidence is
caller-supplied and not independently verified against a calibration
registry, which the response states explicitly
(``calibration_independently_verified: False``); a verified registry would be
required to drop that qualifier. Anything else is labeled
``uncalibrated_research_heuristic``.
"""
import math
import re
from datetime import datetime, timezone

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MIN_SAMPLES = 100
_MAX_SAMPLES = 10_000_000
_MAX_EVIDENCE_TEXT = 128
_MAX_EVIDENCE_AGE_DAYS = 180
_FUTURE_SKEW_SECONDS = 300


def _number(name, value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:  # huge int: invalid input, never a crash
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def _validate_evidence(evidence, k, now):
    """Return (reasons, echo). Empty reasons = evidence consistent."""
    if evidence is None:
        return ["calibration_evidence_missing"], None
    if not isinstance(evidence, dict):
        return ["calibration_evidence_not_an_object"], None
    reasons = []
    dataset = evidence.get("dataset_sha256")
    if not isinstance(dataset, str) or not _HEX64.match(dataset):
        reasons.append("dataset_sha256_invalid")
    samples = evidence.get("sample_count")
    if isinstance(samples, bool) or not isinstance(samples, int) \
            or samples < _MIN_SAMPLES:
        reasons.append("sample_count_below_minimum")
    elif samples > _MAX_SAMPLES:
        reasons.append("sample_count_above_maximum")
    fitted_k = evidence.get("fitted_k")
    try:
        fitted_k_value = float(fitted_k) \
            if isinstance(fitted_k, (int, float)) \
            and not isinstance(fitted_k, bool) else None
    except OverflowError:
        fitted_k_value = None
    if fitted_k_value is None or not math.isfinite(fitted_k_value) \
            or fitted_k_value <= 0:
        reasons.append("fitted_k_invalid")
    elif not math.isclose(float(fitted_k), k, rel_tol=1e-9, abs_tol=1e-12):
        # Evidence for a different k does not calibrate the k actually used.
        reasons.append("fitted_k_does_not_match_k_used")
    for field in ("method", "scope"):
        value = evidence.get(field)
        if not isinstance(value, str) or not value.strip() \
                or len(value.strip()) > _MAX_EVIDENCE_TEXT:
            reasons.append(f"{field}_missing_or_too_long")
    calibrated_at = evidence.get("calibrated_at")
    parsed = None
    if isinstance(calibrated_at, datetime):
        parsed = calibrated_at
    elif isinstance(calibrated_at, str) and len(calibrated_at) <= 64:
        try:
            parsed = datetime.fromisoformat(calibrated_at.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        reasons.append("calibrated_at_invalid_or_naive")
    else:
        age = (now - parsed).total_seconds()
        if age < -_FUTURE_SKEW_SECONDS:
            reasons.append("calibration_evidence_from_future")
        elif age > _MAX_EVIDENCE_AGE_DAYS * 86400:
            reasons.append("calibration_evidence_stale")
    if reasons:
        return reasons, None
    echo = {"dataset_sha256": dataset, "sample_count": samples,
            "fitted_k": float(fitted_k), "method": evidence["method"].strip(),
            "scope": evidence["scope"].strip(),
            "calibrated_at": parsed.astimezone(timezone.utc).isoformat()}
    return [], echo


def tca_estimate(qty: float, adv: float, sigma: float, k: float = 0.5,
                 calibration_evidence=None, *, now=None) -> dict:
    qty = _number("qty", qty)
    adv = _number("adv", adv)
    sigma = _number("sigma", sigma)
    k = _number("k", k)
    if qty <= 0:
        raise ValueError("qty must be positive")
    if adv <= 0:
        raise ValueError("adv must be > 0")
    if sigma < 0 or k < 0:
        raise ValueError("sigma and k must be non-negative")
    if now is None:
        now = datetime.now(timezone.utc)
    elif not isinstance(now, datetime) or now.tzinfo is None \
            or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    reasons, echo = _validate_evidence(calibration_evidence, k, now)
    calibrated = not reasons
    participation = qty / adv
    impact = k * sigma * math.sqrt(participation)
    impact_bps = impact * 1e4
    if not (math.isfinite(participation) and math.isfinite(impact_bps)):
        # Finite inputs can still overflow (qty/adv, k*sigma, bps scaling):
        # an inf impact_bps is not a publishable cost estimate.
        raise ValueError("tca result is not finite")
    return {
        "impact_bps": impact_bps,
        "participation": participation,
        "participation_exceeds_adv": participation > 1,
        "model_validity": ("extrapolated_participation_above_adv"
                           if participation > 1 else "research_heuristic"),
        "k_used": k,
        "model": "square_root_impact",
        "calibrated": calibrated,
        "calibration_status": ("calibrated_evidence_supplied" if calibrated
                               else "uncalibrated_research_heuristic"),
        "calibration_label": (
            "calibrated against caller-supplied evidence "
            "(not independently verified)" if calibrated else
            "uncalibrated/research: square-root impact heuristic, "
            "k not fitted to realized execution costs"),
        "calibration_reasons": reasons,
        "calibration_evidence": echo,
        "calibration_independently_verified": False,
        "research_only": True,
        "live_trading_authorized": False,
    }


def tca_calibrated(qty: float, adv: float, sigma: float, k: float = 0.5,
                   calibration_evidence=None, *, now=None) -> dict:
    """Backward-compatible name; the *label* is now evidence-gated.

    Prefer :func:`tca_estimate`. This alias exists so existing callers keep
    working while receiving the honest ``calibrated`` value.
    """
    return tca_estimate(qty, adv, sigma, k,
                        calibration_evidence=calibration_evidence, now=now)
