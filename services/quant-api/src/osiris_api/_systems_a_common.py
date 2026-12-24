"""Shared fail-closed validation for systems 13/15/20/26/28/29/30.

Paper/research only: ``live_trading_authorized`` is always False and no
helper here routes an order, deploys a model, or grants a licence.
Booleans are rejected wherever a number is expected (``bool`` is an
``int`` subclass in Python, so it must be excluded explicitly), as are
NaN and infinities.
"""
from __future__ import annotations

import math
from typing import Any

PAPER_ONLY = {"paper_only": True, "live_trading_authorized": False}

# Resource bounds, not statistical policy: a caller series/mapping larger
# than this is refused before any per-element work, so one payload cannot
# turn a paper diagnostic into unbounded CPU/memory. 100k matches the
# largest explicit batch/history caps already used by callers.
MAX_SERIES_LEN = 100_000
MAX_MAPPING_ENTRIES = 10_000
MAX_ALIGNED_TOTAL = 2_000_000


def finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out


def integer(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def name(value: Any, field: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def series(value: Any, field: str, *, min_len: int = 1,
           max_len: int | None = None) -> list[float]:
    if max_len is None:
        max_len = MAX_SERIES_LEN
    if not isinstance(value, (list, tuple)) or len(value) < min_len:
        raise ValueError(f"{field} must be a list of at least {min_len} numbers")
    if len(value) > max_len:
        raise ValueError(f"{field} must be a list of at most {max_len} numbers")
    return [finite(v, f"{field}[{i}]") for i, v in enumerate(value)]


def mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise ValueError(f"{field} must be a non-empty object")
    if len(value) > MAX_MAPPING_ENTRIES:
        raise ValueError(
            f"{field} must be an object of at most {MAX_MAPPING_ENTRIES} entries")
    out: dict[str, Any] = {}
    for k, v in value.items():
        key = name(k, f"{field} key")
        if key in out:
            # {" A": .., "A": ..} must not silently keep only the last.
            raise ValueError(f"{field} has duplicate key {key!r} after trimming")
        out[key] = v
    return out


def aligned_series(value: Any, field: str, *, min_len: int = 3) -> dict[str, list[float]]:
    raw = mapping(value, field)
    # Bound the total work, not just each column: many individually-legal
    # series must not multiply into an unbounded aligned matrix. Lengths
    # are checked before any element is converted.
    total = 0
    for v in raw.values():
        if isinstance(v, (list, tuple)):
            total += len(v)
            if total > MAX_ALIGNED_TOTAL:
                raise ValueError(
                    f"{field} must contain at most {MAX_ALIGNED_TOTAL} numbers")
    out = {k: series(v, f"{field}.{k}", min_len=min_len) for k, v in raw.items()}
    lengths = {len(v) for v in out.values()}
    if len(lengths) != 1:
        raise ValueError(f"{field} series must all have the same length")
    return out


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def variance(values: list[float], *, sample: bool = True) -> float:
    if len(values) < 2:
        return 0.0
    m = mean(values)
    denom = len(values) - 1 if sample else len(values)
    return sum((v - m) ** 2 for v in values) / denom


def correlation(xs: list[float], ys: list[float]) -> float:
    if len(xs) != len(ys) or len(xs) < 2:
        raise ValueError("correlation needs two aligned series of length >= 2")
    mx, my = mean(xs), mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    if den == 0.0:
        raise ValueError("correlation undefined for a constant series")
    return num / den
