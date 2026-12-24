"""#415 Hardware-acceleration CPU parity/determinism benchmark harness.

No GPU claim is made or accepted: candidates declaring a non-CPU device
are reported ``device_claim_not_verified`` and cannot pass, because this
harness runs only a deterministic CPU reference kernel (EWMA over a
synthetic series, fixed-order arithmetic).  A candidate passes only if
its outputs match the reference within tolerance AND repeated runs are
bitwise identical.  Timing is reported for the reference kernel only and
is never an acceptance criterion (wall-clock speed proves nothing about
correctness).
"""
import math
import time
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



MAX_SERIES = 100_000
MAX_CANDIDATES = 32


def _fail(reason, **extra):
    return {"pass": False, "reason": reason, "device_claim": "cpu_only",
            "gpu_verified": False, "live_execution": False,
            "live_trading_authorized": False, **extra}


def reference_ewma(series, alpha) -> List[float]:
    """Deterministic CPU reference: EWMA with fixed-order arithmetic."""
    if not isinstance(series, (list, tuple)) or not series \
            or len(series) > MAX_SERIES:
        raise ValueError("series must be non-empty and bounded")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) \
            or not _finite(alpha) or not 0 < alpha <= 1:
        raise ValueError("alpha must be in (0, 1]")
    values = []
    for item in series:
        if isinstance(item, bool) or not isinstance(item, (int, float)) \
                or not _finite(item):
            raise ValueError("series values must be finite numbers")
        values.append(float(item))
    out, current = [], values[0]
    for value in values:
        current = alpha * value + (1.0 - alpha) * current
        out.append(current)
    return out


def _outputs(value, length):
    if not isinstance(value, (list, tuple)) or len(value) != length:
        return None
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) \
                or not _finite(item):
            return None
        out.append(float(item))
    return out


def benchmark_harness(series, candidates, *, alpha=0.2,
                      tolerance=1e-9) -> Dict:
    """Compare candidate outputs against the CPU reference.

    ``candidates``: [{name, device, runs: [[outputs], [outputs], ...]}]
    with at least two runs so determinism is actually checked.
    """
    if isinstance(tolerance, bool) \
            or not isinstance(tolerance, (int, float)) \
            or not _finite(tolerance) or tolerance < 0:
        return _fail("invalid_tolerance")
    try:
        started = time.perf_counter()
        reference = reference_ewma(series, alpha)
        reference_seconds = time.perf_counter() - started
        repeat = reference_ewma(series, alpha)
    except ValueError as exc:
        return _fail(str(exc))
    if repeat != reference:  # reference itself must be deterministic
        return _fail("reference_nondeterministic")
    if not isinstance(candidates, (list, tuple)) or not candidates \
            or len(candidates) > MAX_CANDIDATES:
        return _fail("candidates_required_and_bounded")
    results = []
    for candidate in candidates:
        if not isinstance(candidate, dict) \
                or not isinstance(candidate.get("name"), str) \
                or not candidate["name"].strip():
            results.append({"name": None, "pass": False,
                            "reason": "malformed_candidate"})
            continue
        name = candidate["name"]
        if candidate.get("device") != "cpu":
            results.append({"name": name, "pass": False,
                            "reason": "device_claim_not_verified",
                            "device": candidate.get("device")})
            continue
        runs = candidate.get("runs")
        if not isinstance(runs, (list, tuple)) or len(runs) < 2:
            results.append({"name": name, "pass": False,
                            "reason": "determinism_needs_two_runs"})
            continue
        parsed = [_outputs(run, len(reference)) for run in runs]
        if any(run is None for run in parsed):
            results.append({"name": name, "pass": False,
                            "reason": "malformed_or_nonfinite_outputs"})
            continue
        deterministic = all(run == parsed[0] for run in parsed[1:])
        max_diff = max(abs(a - b) for a, b in zip(parsed[0], reference))
        parity = max_diff <= tolerance
        results.append({"name": name, "pass": bool(parity and deterministic),
                        "parity_pass": parity,
                        "determinism_pass": deterministic,
                        "max_abs_diff": max_diff,
                        "reason": "ok" if parity and deterministic else
                        ("parity_failed" if not parity
                         else "nondeterministic_outputs")})
    passed = all(r["pass"] for r in results)
    return {"pass": passed,
            "reason": "ok" if passed else "candidate_failed",
            "device_claim": "cpu_only", "gpu_verified": False,
            "series_length": len(reference), "alpha": float(alpha),
            "tolerance": float(tolerance),
            "reference_seconds": reference_seconds,
            "candidates": results,
            "live_execution": False, "live_trading_authorized": False}
