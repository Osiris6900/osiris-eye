"""Shared fail-closed validation for systems 50/51/57/58 (batch F).

Paper/research only: ``live_trading_authorized`` is always False and no
helper here executes an operator action, pages anyone, certifies a
causal claim, or proves a program correct. Booleans are rejected
wherever a number is expected (``bool`` is an ``int`` subclass), as are
NaN and infinities. Unknown payload fields are rejected, never ignored.
"""
from __future__ import annotations

import math
from typing import Any

PAPER_ONLY = {"paper_only": True, "live_trading_authorized": False}


def strict(payload: Any, required: set[str],
           optional: set[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    keys = set(payload)
    if keys - required - set(optional):
        raise ValueError(
            f"unknown fields: {sorted(keys - required - set(optional))}")
    if required - keys:
        raise ValueError(f"missing fields: {sorted(required - keys)}")
    return payload


def finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{field} must be a finite number")
    return out


def integer(value: Any, field: str, *, minimum: int | None = None,
            maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be <= {maximum}")
    return value


def name(value: Any, field: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() \
            or len(value) > max_len:
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def series(value: Any, field: str, *, min_len: int = 1,
           max_len: int = 10_000) -> list[float]:
    if not isinstance(value, (list, tuple)) \
            or not min_len <= len(value) <= max_len:
        raise ValueError(
            f"{field} must be a list of {min_len}..{max_len} numbers")
    return [finite(v, f"{field}[{i}]") for i, v in enumerate(value)]


def mean(values: list[float]) -> float:
    return sum(values) / len(values)


def sample_variance(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return sum((v - m) ** 2 for v in values) / (len(values) - 1)
