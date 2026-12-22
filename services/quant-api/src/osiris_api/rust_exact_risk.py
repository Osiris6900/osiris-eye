"""Runtime wiring for the Rust exact-decimal risk veto (paper-only).

Mark freshness, reference-price deviation and fill-time cash/position
sufficiency were decided by Python ``Decimal``/``Fraction`` arithmetic
alone. The Rust risk kernel now decides the same checks with exact
scaled-integer arithmetic -- no floats -- in
``crates/risk-kernel/src/exact_risk.rs``, pinned to the Python mirror
below by the shared vectors in ``tests/exact_risk_conformance.csv``.
This bridge makes the boundary real when the operator configures it,
following the ``rust_kill_switch`` pattern:

- ``OSIRIS_RUST_EXACT_RISK_BIN`` + ``OSIRIS_RUST_EXACT_RISK_SHA256``:
  the ``risk-veto-eval`` binary is digest-pinned and invoked per
  decision; its verdict must agree with the Python mirror or the
  order is vetoed.
- ``OSIRIS_RUST_EXACT_RISK_REQUIRED=1``: fail closed (veto) when the
  binary is not configured, instead of silently falling back to
  Python-only.
- Neither set: legacy Python-only behaviour, reported honestly by
  :func:`rust_exact_risk_status` as ``python_only`` -- never claimed
  as Rust-verified. Deployment must set REQUIRED=1 with a pinned
  binary for the Rust authority to be mandatory.

``OSIRIS_RUST_EXACT_RISK_MAX_DEVIATION_BPS`` bounds the order price
against the independent stored mark (default 2000 = 20%); an invalid
value fails closed whenever the bridge is configured or required.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path

BIN_ENV = "OSIRIS_RUST_EXACT_RISK_BIN"
SHA_ENV = "OSIRIS_RUST_EXACT_RISK_SHA256"
REQUIRED_ENV = "OSIRIS_RUST_EXACT_RISK_REQUIRED"
DEVIATION_BPS_ENV = "OSIRIS_RUST_EXACT_RISK_MAX_DEVIATION_BPS"
DEFAULT_MAX_DEVIATION_BPS = 2000
_TIMEOUT_SECONDS = 5
_MAX_OUTPUT_BYTES = 4096
_SCHEMA = "osiris.risk-veto-eval.v1"
APPROVED_REASON = "approved_for_simulation_only"
_REASONS = frozenset({
    APPROVED_REASON,
    "exact_risk_invalid_input",
    "stale_market_data",
    "reference_price_deviation_exceeded",
    "max_order_notional_exceeded",
    "max_position_notional_exceeded",
    "exposure_budget_exceeded",
    "insufficient_paper_cash",
    "insufficient_paper_position",
    "fee_exceeds_sell_proceeds",
    "invalid_order_or_position",
})
_DECIMAL_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\Z")
_FIELDS = (
    "side", "quantity", "price", "fee", "cash", "held_quantity",
    "position_notional", "gross_exposure", "max_order_notional",
    "max_position_notional", "max_gross_exposure", "mark_price",
    "mark_age_seconds", "max_mark_age_seconds",
    "max_future_skew_seconds", "max_deviation_bps",
)


def rust_exact_risk_status() -> dict:
    configured = bool(os.getenv(BIN_ENV, "").strip()
                      and os.getenv(SHA_ENV, "").strip())
    return {
        "configured": configured,
        "required": os.getenv(REQUIRED_ENV, "").strip() == "1",
        "mode": "rust_and_python" if configured else "python_only",
        "live_trading_authorized": False,
    }


def max_deviation_bps() -> int | None:
    raw = os.getenv(DEVIATION_BPS_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_DEVIATION_BPS
    try:
        value = int(raw, 10)
    except ValueError:
        return None
    return value if 1 <= value <= 1_000_000 else None


def _parse(text: object) -> Fraction | None:
    """Mirror of Rust ``ExactDecimal::parse`` bounds and spelling."""
    if not isinstance(text, str) or not _DECIMAL_RE.fullmatch(text):
        return None
    if len(text) > 4096 + 32:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    parts = number.as_tuple()
    # Rust bounds the significant coefficient (leading zeros stripped)
    # at 4096 digits and |scale| at 4096; mirror both exactly.
    mantissa = text.lower().split("e")[0].replace("-", "").replace(".", "")
    significant = len(mantissa.lstrip("0"))
    if significant > 4096 or abs(parts.exponent) > 4096:
        return None
    return Fraction(number)


def exact_decision(material: dict) -> str:
    """Python mirror of Rust ``exact_risk_decision``, same ordering.

    ``material`` maps the ``_FIELDS`` names to decimal strings;
    ``mark_price``/``mark_age_seconds`` may be ``None`` (absent).
    """
    values = {}
    for field in _FIELDS:
        if field in ("side", "max_deviation_bps"):
            continue
        raw = material.get(field)
        if raw is None and field in ("mark_price", "mark_age_seconds"):
            values[field] = None
            continue
        parsed = _parse(raw)
        if parsed is None:
            return "exact_risk_invalid_input"
        values[field] = parsed
    side = material.get("side")
    bps = material.get("max_deviation_bps")
    if side not in ("BUY", "SELL") or type(bps) is not int \
            or not 1 <= bps <= 1_000_000:
        return "exact_risk_invalid_input"
    if (values["quantity"] <= 0 or values["price"] <= 0
            or values["fee"] < 0 or values["held_quantity"] < 0
            or values["position_notional"] < 0
            or values["gross_exposure"] < 0
            or values["max_order_notional"] <= 0
            or values["max_position_notional"] <= 0
            or values["max_gross_exposure"] <= 0
            or values["max_mark_age_seconds"] <= 0
            or values["max_future_skew_seconds"] < 0
            or (values["mark_price"] is not None
                and values["mark_price"] <= 0)):
        return "exact_risk_invalid_input"
    age = values["mark_age_seconds"]
    if age is None or age > values["max_mark_age_seconds"] \
            or age < -values["max_future_skew_seconds"]:
        return "stale_market_data"
    mark = values["mark_price"]
    if mark is not None and abs(values["price"] - mark) * 10_000 > bps * mark:
        return "reference_price_deviation_exceeded"
    notional = values["quantity"] * values["price"]
    if notional > values["max_order_notional"]:
        return "max_order_notional_exceeded"
    if side == "BUY":
        if values["position_notional"] + notional \
                > values["max_position_notional"]:
            return "max_position_notional_exceeded"
        if values["gross_exposure"] + notional \
                > values["max_gross_exposure"]:
            return "exposure_budget_exceeded"
        if notional + values["fee"] > values["cash"]:
            return "insufficient_paper_cash"
    else:
        if values["quantity"] > values["held_quantity"]:
            return "insufficient_paper_position"
        if values["fee"] > notional:
            return "fee_exceeds_sell_proceeds"
        if notional > values["position_notional"] \
                or notional > values["gross_exposure"]:
            return "invalid_order_or_position"
    return APPROVED_REASON


def rust_exact_risk_veto(material: dict) -> tuple[bool, str]:
    """Return (vetoed, reason).

    Unconfigured and not required: ``(False, "python_only")`` legacy.
    Configured: the digest-pinned Rust verdict must agree with the
    Python mirror; disagreement, a broken binary, or REQUIRED with
    no binary all veto. A mirror/Rust rejection vetoes with that
    reason even if the float gate approved.
    """
    status = rust_exact_risk_status()
    if not status["configured"]:
        if status["required"]:
            return True, "rust_exact_risk_unavailable"
        return False, "rust_exact_risk_not_configured"
    python_reason = exact_decision(material)
    lines = []
    for field in _FIELDS:
        value = material.get(field)
        lines.append(f"{field}={'absent' if value is None else value}")
    try:
        binary = Path(os.environ[BIN_ENV]).resolve(strict=True)
        expected = os.environ[SHA_ENV].strip().lower()
        if (not binary.is_file() or len(expected) != 64
                or hashlib.sha256(binary.read_bytes()).hexdigest() != expected):
            return True, "rust_exact_risk_unavailable"
        result = subprocess.run(
            [str(binary)],
            input=("\n".join(lines) + "\n").encode(),
            capture_output=True, timeout=_TIMEOUT_SECONDS,
            check=False, env={},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return True, "rust_exact_risk_unavailable"
    if len(result.stdout) > _MAX_OUTPUT_BYTES or result.returncode != 0:
        return True, "rust_exact_risk_unavailable"
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, UnicodeDecodeError):
        return True, "rust_exact_risk_unavailable"
    if (not isinstance(verdict, dict)
            or verdict.get("schema") != _SCHEMA
            or verdict.get("live_trading_authorized") is not False
            or type(verdict.get("approved")) is not bool
            or verdict.get("reason") not in _REASONS
            or verdict["approved"] is not (verdict["reason"] == APPROVED_REASON)):
        return True, "rust_exact_risk_unavailable"
    if verdict["reason"] != python_reason:
        return True, "rust_exact_risk_disagreement"
    if python_reason != APPROVED_REASON:
        return True, python_reason
    return False, "rust_verified"
