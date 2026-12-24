"""Fail-closed paper signal conflict resolver.

Several strategies and models may submit a signal for one instrument at one
timestamp. This module elects a single paper direction only when every signal
is well-formed, fresh, uniquely identified, and in consensus. Any conflict or
defect refuses the decision. Refusal is the only outcome when the book is
ambiguous.

Weights, confidences, and thresholds are `Decimal` values. Float inputs are
rejected so binary rounding cannot decide a tie or a threshold.

Priorities and risk overrides can only restrict a decision, never create
one: when every signal carries a ``priority``, the highest-priority signals
must agree with the elected direction or the book is refused, and an active
``risk_override`` (``veto`` or ``force_hold``) always refuses the elected
direction. A malformed, expired, or not-yet-active override is refused too;
a supplied risk control is never silently ignored, and no override can elect
``buy`` or ``sell``.

Every record carries ``record_sha256`` binding its full contents.
``SignalConflictLedger`` adds idempotency (one ``decision_id`` binds one
input hash; replays return the stored record, conflicting reuse is refused)
and a hash-chained audit trail verifiable with ``verify_audit_chain``.

Nothing in this module submits an order or reads the live-execution switch.
`live_execution_authorized` on every record is the literal false. A caller
cannot opt into live trading by adding a field.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
from collections import Counter
from decimal import (
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    FloatOperation,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    Underflow,
    localcontext,
)
from typing import Any

from .decimal_safety import bounded_decimal

SCHEMA = "osiris.paper-signal-conflict.v2"
POLICY_VERSION = "paper-signal-conflict-fail-closed-v2"
AUDIT_SCHEMA = "osiris.paper-signal-conflict-audit.v1"
# Hardcoded off. The returned record assigns these literals again so a patched
# constant cannot authorize a live order.
LIVE_EXECUTION_AUTHORIZED = False
LIVE_EXECUTION_ENABLED = False

POLICY_VIEW = {
    "max_signals": 32,
    "min_agreeing_signals": 2,
    "min_confidence": "0.5",
    "min_consensus_ratio": "0.67",
    "min_elected_effective_weight": "1",
    "max_priority": 1000000,
    "priority_policy": "highest_priority_must_agree_or_refuse",
    "risk_override_policy": "restrict_only_never_elect",
}
MAX_SIGNALS = POLICY_VIEW["max_signals"]
MIN_AGREEING_SIGNALS = POLICY_VIEW["min_agreeing_signals"]
MIN_CONFIDENCE = Decimal(POLICY_VIEW["min_confidence"])
MIN_CONSENSUS_RATIO = Decimal(POLICY_VIEW["min_consensus_ratio"])
MIN_ELECTED_EFFECTIVE_WEIGHT = Decimal(POLICY_VIEW["min_elected_effective_weight"])
MAX_WEIGHT = Decimal(1000000)
MAX_DECIMAL_PLACES = 8
MAX_COEFFICIENT_DIGITS = 18
MAX_MS = 2**63 - 1
MAX_PROVENANCE = 200
MAX_PRIORITY = POLICY_VIEW["max_priority"]
GENESIS_RECORD_SHA256 = "0" * 64
# A chain longer than the ledger's maximum capacity cannot be one this
# module produced; refuse it before per-envelope verification work.
MAX_AUDIT_CHAIN = 100_000
# Canonical fixed-point text for any legitimate weight is a few dozen
# characters; this bound only stops exponent expansion (1e100000).
_MAX_CANONICAL_DIGITS = 2048

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_REQUEST_FIELDS = {"instrument", "as_of_ms", "signals", "decision_id", "risk_override"}
_SIGNAL_FIELDS = {
    "strategy_id",
    "model_id",
    "provenance",
    "direction",
    "confidence",
    "weight",
    "issued_ms",
    "horizon_ms",
    "expires_ms",
    "priority",
}
_RISK_OVERRIDE_FIELDS = {"override_id", "action", "reason", "issued_ms", "expires_ms"}
_RISK_OVERRIDE_ACTIONS = {"veto", "force_hold"}
_DIRECTIONS = {"buy", "sell", "hold"}
_FRESHNESS_CODES = {"stale_signal", "signal_not_yet_valid"}
_LIVE_FIELDS = {
    "live_execution_authorized",
    "live_execution_enabled",
    "live_execution",
    "execution_authorized",
    "live_trading_authorized",
}
_NON_FINITE_TOKENS = {
    "nan",
    "+nan",
    "-nan",
    "inf",
    "+inf",
    "-inf",
    "infinity",
    "+infinity",
    "-infinity",
    "snan",
    "+snan",
    "-snan",
}


def _arithmetic_context() -> Context:
    context = Context(prec=80)
    context.traps[Inexact] = True
    context.traps[Rounded] = True
    context.traps[InvalidOperation] = True
    context.traps[DivisionByZero] = True
    context.traps[Overflow] = True
    context.traps[Underflow] = True
    context.traps[FloatOperation] = True
    return context


def _canonical_decimal(number: Decimal) -> str:
    parts = number.as_tuple()
    if not number.is_finite() or len(parts.digits) > _MAX_CANONICAL_DIGITS \
            or not isinstance(parts.exponent, int) \
            or abs(parts.exponent) > _MAX_CANONICAL_DIGITS:
        raise ValueError("decimal_out_of_range")
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _reason(code: str, **fields: Any) -> dict[str, Any]:
    reason: dict[str, Any] = {"code": code}
    for key, value in fields.items():
        if value is not None:
            reason[key] = value
    return reason


def _sort_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _bounded_json(value: object, depth: int = 0) -> object:
    if depth > 4:
        return {"truncated": True}
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if len(value) <= 256:
            return value
        return {"truncated_str": len(value)}
    if isinstance(value, int):
        if abs(value) > MAX_MS:
            return {"oversized_int": True}
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return {"float": "nan"}
        if math.isinf(value):
            return {"float": "inf" if value > 0 else "-inf"}
        return {"float": format(value, ".17g")}
    if isinstance(value, Decimal):
        if not value.is_finite():
            return {"decimal": "non_finite"}
        try:
            return {"decimal": _canonical_decimal(value)}
        except ValueError:
            return {"decimal": "out_of_range"}
    if isinstance(value, list):
        return [_bounded_json(item, depth + 1) for item in value[:MAX_SIGNALS]]
    if isinstance(value, dict):
        if len(value) > 256:
            return {"truncated_dict": len(value)}
        projected: dict[str, object] = {}
        keys = sorted((key for key in value if isinstance(key, str)), key=lambda item: item[:128])
        for index, key in enumerate(keys):
            if index >= 24:
                break
            projected[key[:128]] = _bounded_json(value[key], depth + 1)
        return projected
    return {"type": type(value).__name__}


def _project_number(value: object) -> object:
    number, code = _classify_number(value, "weight")
    if number is not None and code is None:
        return _canonical_decimal(number)
    return _bounded_json(value)


def _project_signal(value: object) -> object:
    if not isinstance(value, dict) or len(value) > 24:
        return _bounded_json(value)
    projected: dict[str, object] = {}
    keys = sorted(key for key in value if isinstance(key, str))
    for key in keys[:24]:
        if key in {"confidence", "weight"}:
            projected[key] = _project_number(value[key])
        else:
            projected[key] = _bounded_json(value[key])
    return projected


def _project_request(request: object) -> object:
    if not isinstance(request, dict) or len(request) > 16:
        return _bounded_json(request)
    projected: dict[str, object] = {}
    for key in sorted(key for key in request if isinstance(key, str)):
        if key == "signals" and isinstance(request[key], list):
            rows = request[key]
            if len(rows) > MAX_SIGNALS:
                projected["signals"] = {"count": len(rows), "truncated": True}
            else:
                signals = [_project_signal(item) for item in rows]
                signals.sort(key=_sort_key)
                projected["signals"] = signals
        else:
            projected[key] = _bounded_json(request[key])
    return projected


def _inputs_hash(request: object) -> str:
    try:
        payload = {
            "policy": POLICY_VIEW,
            "policy_version": POLICY_VERSION,
            "request": _project_request(request),
        }
        raw = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, DecimalException):
        raw = b'{"unhashable":true}'
    if len(raw) > 1_048_576:
        raw = hashlib.sha256(raw[:1_048_576]).digest()
        return hashlib.sha256(b"oversized:" + raw).hexdigest()
    return hashlib.sha256(raw).hexdigest()


def _closed_record(
    *,
    inputs_sha256: str,
    instrument: str | None,
    as_of_ms: int | None,
    decision_id: str | None,
    reasons: list[dict[str, Any]],
    dispositions: list[dict[str, Any]],
    resolution: str | None,
    elected_ids: list[str],
    elected_weight: Decimal | None,
    total_weight: Decimal | None,
    highest_priority: int | None = None,
    risk_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if reasons or resolution not in _DIRECTIONS:
        outcome = "refused"
        resolution = None
        elected_ids = []
        elected_text = None
    else:
        outcome = "resolved"
        elected_text = _canonical_decimal(elected_weight) if elected_weight is not None else None
    total_text = _canonical_decimal(total_weight) if total_weight is not None else None
    dispositions = sorted(dispositions, key=_sort_key)
    record = {
        "schema": SCHEMA,
        "policy_version": POLICY_VERSION,
        "policy": dict(POLICY_VIEW),
        "instrument": instrument,
        "as_of_ms": as_of_ms,
        "decision_id": decision_id,
        "inputs_sha256": inputs_sha256,
        "resolution_outcome": outcome,
        "resolution": resolution,
        "refusal_reasons": sorted(reasons, key=_sort_key),
        "elected_strategy_ids": sorted(elected_ids),
        "elected_effective_weight": elected_text,
        "total_effective_weight": total_text,
        "signal_dispositions": dispositions,
        "highest_priority": highest_priority,
        "risk_override": risk_override,
        "live_execution_authorized": False,
        "live_execution_enabled": False,
        "orders_placed": 0,
        "paper_only": True,
    }
    record["record_sha256"] = _record_sha256(record)
    return record


def _record_sha256(record: dict[str, Any]) -> str:
    body = {key: value for key, value in record.items() if key != "record_sha256"}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


_RECORD_FIELDS = {
    "schema", "policy_version", "policy", "instrument", "as_of_ms",
    "decision_id", "inputs_sha256", "resolution_outcome", "resolution",
    "refusal_reasons", "elected_strategy_ids", "elected_effective_weight",
    "total_effective_weight", "signal_dispositions", "highest_priority",
    "risk_override", "live_execution_authorized", "live_execution_enabled",
    "orders_placed", "paper_only", "record_sha256",
}
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _decimal_text_ok(value: object, *, allow_none: bool) -> bool:
    if value is None:
        return allow_none
    if not isinstance(value, str) or len(value) > 64:
        return False
    try:
        # Bounded parse first: "1e100000" must refuse without expanding
        # into a 100k-character canonical string for comparison.
        number = bounded_decimal(value)
        return number.is_finite() and number >= 0 \
            and _canonical_decimal(number) == value
    except (ValueError, DecimalException):
        return False


def verify_decision_record(record: object) -> bool:
    """True only for an untampered record that still authorizes nothing live.

    The seal is unkeyed, so a resealed record must also be internally
    consistent: exact field set, the current policy verbatim, typed
    identifiers/hashes/weights, and outcome/reasons/elected-ids that agree
    with each other. Previously a resealed record could carry extra
    fields, a rewritten policy, ``orders_placed=0.0``, a non-hash
    ``inputs_sha256``, or a "resolved" outcome alongside refusal reasons
    and still verify.
    """
    if not isinstance(record, dict) or set(record) != _RECORD_FIELDS:
        return False
    if record.get("schema") != SCHEMA or record.get("policy_version") != POLICY_VERSION:
        return False
    if record.get("policy") != POLICY_VIEW:
        return False
    if record.get("live_execution_authorized") is not False:
        return False
    if record.get("live_execution_enabled") is not False:
        return False
    if record.get("paper_only") is not True or type(record.get("orders_placed")) is not int \
            or record["orders_placed"] != 0:
        return False
    for field in ("instrument", "decision_id"):
        if record[field] is not None and not _identifier(record[field]):
            return False
    if record["as_of_ms"] is not None and (
            type(record["as_of_ms"]) is not int
            or not 0 <= record["as_of_ms"] <= MAX_MS):
        return False
    if not isinstance(record["inputs_sha256"], str) \
            or _HEX64.fullmatch(record["inputs_sha256"]) is None:
        return False
    if record["highest_priority"] is not None and (
            type(record["highest_priority"]) is not int
            or not 0 <= record["highest_priority"] <= MAX_PRIORITY):
        return False
    if record["risk_override"] is not None and not isinstance(record["risk_override"], dict):
        return False
    reasons, elected = record["refusal_reasons"], record["elected_strategy_ids"]
    dispositions = record["signal_dispositions"]
    if not isinstance(reasons, list) or len(reasons) > 256 or any(
            not isinstance(reason, dict) or not _identifier(reason.get("code"))
            for reason in reasons):
        return False
    if not isinstance(elected, list) or len(elected) > MAX_SIGNALS or any(
            not _identifier(item) for item in elected) \
            or elected != sorted(set(elected)):
        return False
    if not isinstance(dispositions, list) or len(dispositions) > MAX_SIGNALS:
        return False
    for row in dispositions:
        if not isinstance(row, dict) or set(row) not in (
                {"strategy_id", "model_id", "direction", "effective_weight",
                 "disposition"},
                {"strategy_id", "model_id", "direction", "effective_weight",
                 "disposition", "priority"}):
            return False
        if not _identifier(row["strategy_id"]) or not _identifier(row["model_id"]) \
                or row["direction"] not in _DIRECTIONS \
                or row["disposition"] not in ("elected", "not_elected", "refused") \
                or not _decimal_text_ok(row["effective_weight"], allow_none=False):
            return False
        if "priority" in row and (type(row["priority"]) is not int
                                  or not 0 <= row["priority"] <= MAX_PRIORITY):
            return False
    if not _decimal_text_ok(record["elected_effective_weight"], allow_none=True) \
            or not _decimal_text_ok(record["total_effective_weight"], allow_none=True):
        return False
    outcome, resolution = record.get("resolution_outcome"), record.get("resolution")
    if outcome == "refused":
        if resolution is not None or not reasons or elected \
                or record["elected_effective_weight"] is not None:
            return False
    elif outcome == "resolved":
        if resolution not in _DIRECTIONS or reasons or not elected \
                or record["instrument"] is None or record["as_of_ms"] is None \
                or record["elected_effective_weight"] is None \
                or record["total_effective_weight"] is None:
            return False
        elected_rows = [row for row in dispositions
                        if row["disposition"] == "elected"]
        if sorted(row["strategy_id"] for row in elected_rows) != elected \
                or any(row["direction"] != resolution for row in elected_rows):
            return False
        # Weights must cross-sum against the dispositions they claim to
        # summarize; a resealed record inflating its elected weight is
        # not the decision the dispositions describe.
        try:
            with localcontext(_arithmetic_context()):
                elected_sum = sum(
                    (Decimal(row["effective_weight"]) for row in elected_rows),
                    Decimal(0))
                total_sum = sum(
                    (Decimal(row["effective_weight"]) for row in dispositions),
                    Decimal(0))
        except DecimalException:
            return False
        if _canonical_decimal(elected_sum) != record["elected_effective_weight"] \
                or _canonical_decimal(total_sum) != record["total_effective_weight"]:
            return False
    else:
        return False
    digest = record.get("record_sha256")
    if not isinstance(digest, str) or _HEX64.fullmatch(digest) is None:
        return False
    try:
        return _record_sha256(record) == digest
    except (TypeError, ValueError):
        return False


def _catastrophic(inputs_sha256: str | None = None) -> dict[str, Any]:
    return _closed_record(
        inputs_sha256=inputs_sha256 or hashlib.sha256(b"resolution_failed").hexdigest(),
        instrument=None,
        as_of_ms=None,
        decision_id=None,
        reasons=[_reason("resolution_failed")],
        dispositions=[],
        resolution=None,
        elected_ids=[],
        elected_weight=None,
        total_weight=None,
    )


def _identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _timestamp(value: object, field: str, strategy_id: str | None) -> tuple[int | None, dict | None]:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_MS:
        return None, _reason("invalid_timestamp", field=field, strategy_id=strategy_id)
    return value, None


def _classify_number(value: object, kind: str) -> tuple[Decimal | None, str | None]:
    """Return a finite Decimal, or a refusal code. Floats never become Decimals."""
    non_finite = f"non_finite_{kind}"
    invalid = f"invalid_{kind}"
    if isinstance(value, bool) or value is None:
        return None, invalid
    if isinstance(value, float):
        return None, non_finite if not math.isfinite(value) else invalid
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, non_finite
    elif isinstance(value, str):
        if value.strip().lower() in _NON_FINITE_TOKENS:
            return None, non_finite
    elif not isinstance(value, int):
        return None, invalid
    try:
        number = bounded_decimal(value)
    except (ValueError, DecimalException):
        return None, invalid
    if not number.is_finite():
        return None, non_finite
    exponent = number.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or exponent < -MAX_DECIMAL_PLACES
        or len(number.as_tuple().digits) > MAX_COEFFICIENT_DIGITS
    ):
        return None, invalid
    return number, None


def _provenance_code(value: object) -> str | None:
    if value is None or value == "":
        return "missing_provenance"
    if not isinstance(value, str) or value.strip() == "":
        return "invalid_provenance"
    if len(value) > MAX_PROVENANCE or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return "invalid_provenance"
    return None


def _parse_signal(
    signal: object, index: int, as_of_ms: int | None
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Parse one signal.

    Freshness defects are reasons, but a fresh-or-stale signal with valid
    numbers is still returned so a stale opposing book reports both defects.
    """
    reasons: list[dict[str, Any]] = []
    if not isinstance(signal, dict) or len(signal) > 24:
        return None, [_reason("invalid_signal", index=index)]
    extra = set(signal) - _SIGNAL_FIELDS
    # Mixed-type keys must refuse with reasons, not crash sorted().
    for key in sorted(extra, key=lambda k: (not isinstance(k, str), str(k)[:128])):
        if key in _LIVE_FIELDS:
            reasons.append(_reason("live_authorization_forbidden", field=key, index=index))
        else:
            reasons.append(_reason("unexpected_field", field=str(key)[:128], index=index))

    strategy_id = signal.get("strategy_id")
    if "strategy_id" not in signal or strategy_id in ("", None):
        reasons.append(_reason("missing_strategy_id", index=index))
        strategy_ok = None
    elif not _identifier(strategy_id):
        reasons.append(_reason("invalid_strategy_id", index=index))
        strategy_ok = None
    else:
        strategy_ok = strategy_id

    model_id = signal.get("model_id")
    if "model_id" not in signal or model_id in ("", None):
        reasons.append(_reason("missing_model_id", strategy_id=strategy_ok, index=index))
        model_ok = None
    elif not _identifier(model_id):
        reasons.append(_reason("invalid_model_id", strategy_id=strategy_ok, index=index))
        model_ok = None
    else:
        model_ok = model_id

    if "provenance" not in signal:
        reasons.append(_reason("missing_provenance", strategy_id=strategy_ok, index=index))
        provenance = None
    else:
        provenance_code = _provenance_code(signal.get("provenance"))
        if provenance_code:
            reasons.append(_reason(provenance_code, strategy_id=strategy_ok, index=index))
            provenance = None
        else:
            provenance = signal["provenance"]

    direction = signal.get("direction")
    if direction not in _DIRECTIONS:
        reasons.append(_reason("invalid_direction", strategy_id=strategy_ok, index=index))
        direction_ok = None
    else:
        direction_ok = direction

    if "confidence" not in signal:
        reasons.append(_reason("invalid_confidence", strategy_id=strategy_ok, index=index))
        confidence = None
    else:
        confidence, confidence_code = _classify_number(signal.get("confidence"), "confidence")
        if confidence_code or confidence is None:
            reasons.append(
                _reason(confidence_code or "invalid_confidence", strategy_id=strategy_ok, index=index)
            )
            confidence = None
        elif confidence <= 0 or confidence > 1:
            reasons.append(_reason("invalid_confidence", strategy_id=strategy_ok, index=index))
            confidence = None

    if "weight" not in signal:
        reasons.append(_reason("invalid_weight", strategy_id=strategy_ok, index=index))
        weight = None
    else:
        weight, weight_code = _classify_number(signal.get("weight"), "weight")
        if weight_code or weight is None:
            reasons.append(_reason(weight_code or "invalid_weight", strategy_id=strategy_ok, index=index))
            weight = None
        elif weight <= 0 or weight > MAX_WEIGHT:
            reasons.append(_reason("invalid_weight", strategy_id=strategy_ok, index=index))
            weight = None

    priority = None
    if "priority" in signal:
        candidate = signal.get("priority")
        if isinstance(candidate, bool) or not isinstance(candidate, int) or not 0 <= candidate <= MAX_PRIORITY:
            reasons.append(_reason("invalid_priority", strategy_id=strategy_ok, index=index))
        else:
            priority = candidate

    issued = horizon = expires = None
    if "issued_ms" not in signal:
        reasons.append(_reason("missing_timestamp", field="issued_ms", strategy_id=strategy_ok, index=index))
    else:
        issued, issued_reason = _timestamp(signal.get("issued_ms"), "issued_ms", strategy_ok)
        if issued_reason:
            reasons.append(issued_reason)
    if "horizon_ms" not in signal:
        reasons.append(_reason("missing_horizon", strategy_id=strategy_ok, index=index))
    else:
        horizon, horizon_reason = _timestamp(signal.get("horizon_ms"), "horizon_ms", strategy_ok)
        if horizon_reason:
            reasons.append(_reason("invalid_horizon", strategy_id=strategy_ok, index=index))
        elif horizon == 0:
            reasons.append(_reason("invalid_horizon", strategy_id=strategy_ok, index=index))
            horizon = None
    if "expires_ms" not in signal:
        reasons.append(_reason("missing_timestamp", field="expires_ms", strategy_id=strategy_ok, index=index))
    else:
        expires, expires_reason = _timestamp(signal.get("expires_ms"), "expires_ms", strategy_ok)
        if expires_reason:
            reasons.append(expires_reason)

    if issued is not None and horizon is not None and expires is not None:
        if horizon > MAX_MS - issued:
            reasons.append(_reason("horizon_overflow", strategy_id=strategy_ok, index=index))
        elif expires != issued + horizon:
            reasons.append(_reason("horizon_expiry_mismatch", strategy_id=strategy_ok, index=index))
    freshness: list[dict[str, Any]] = []
    horizon_inconsistent = any(
        reason["code"] in {"horizon_overflow", "horizon_expiry_mismatch"} for reason in reasons
    )
    if (
        as_of_ms is not None
        and issued is not None
        and expires is not None
        and horizon is not None
        and not horizon_inconsistent
    ):
        if as_of_ms < issued:
            freshness.append(
                _reason(
                    "signal_not_yet_valid",
                    strategy_id=strategy_ok,
                    issued_ms=issued,
                    as_of_ms=as_of_ms,
                    index=index,
                )
            )
        elif as_of_ms > expires:
            freshness.append(
                _reason(
                    "stale_signal",
                    strategy_id=strategy_ok,
                    expires_ms=expires,
                    as_of_ms=as_of_ms,
                    index=index,
                )
            )
    reasons.extend(freshness)

    incomplete = None in (
        strategy_ok,
        model_ok,
        provenance,
        direction_ok,
        confidence,
        weight,
        issued,
        horizon,
        expires,
    )
    if reasons and (incomplete or any(reason not in freshness for reason in reasons)):
        return None, reasons
    try:
        effective = weight * confidence
    except DecimalException:
        return None, reasons + [_reason("inexact_arithmetic", strategy_id=strategy_ok, index=index)]
    return {
        "strategy_id": strategy_ok,
        "model_id": model_ok,
        "provenance": provenance,
        "direction": direction_ok,
        "confidence": confidence,
        "weight": weight,
        "effective": effective,
        "issued_ms": issued,
        "horizon_ms": horizon,
        "expires_ms": expires,
        "priority": priority,
        "index": index,
    }, reasons


def _identity_reasons(parsed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    counts = Counter(signal["strategy_id"] for signal in parsed)
    for strategy_id, count in sorted(counts.items()):
        if count > 1:
            reasons.append(_reason("duplicate_strategy_id", strategy_id=strategy_id))
    groups: dict[str, set[str]] = {}
    for strategy_id in counts:
        groups.setdefault(strategy_id.casefold(), set()).add(strategy_id)
    for strategy_ids in groups.values():
        if len(strategy_ids) > 1:
            reasons.append(_reason("ambiguous_strategy_id", strategy_ids=sorted(strategy_ids)))
    return reasons


def _disposition(signal: dict[str, Any], *, resolution: str | None) -> dict[str, Any]:
    if resolution is None:
        state = "refused"
    elif signal["direction"] == resolution:
        state = "elected"
    else:
        state = "not_elected"
    row = {
        "strategy_id": signal["strategy_id"],
        "model_id": signal["model_id"],
        "direction": signal["direction"],
        "effective_weight": _canonical_decimal(signal["effective"]),
        "disposition": state,
    }
    if signal.get("priority") is not None:
        row["priority"] = signal["priority"]
    return row


def _consensus(
    parsed: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str | None, list[str], Decimal | None, Decimal | None]:
    reasons: list[dict[str, Any]] = []
    for signal in parsed:
        if signal["confidence"] < MIN_CONFIDENCE:
            reasons.append(
                _reason(
                    "confidence_below_minimum",
                    strategy_id=signal["strategy_id"],
                    confidence=_canonical_decimal(signal["confidence"]),
                    required=_canonical_decimal(MIN_CONFIDENCE),
                )
            )
    try:
        total = sum((signal["effective"] for signal in parsed), Decimal(0))
        buy = [signal for signal in parsed if signal["direction"] == "buy"]
        sell = [signal for signal in parsed if signal["direction"] == "sell"]
        buy_weight = sum((signal["effective"] for signal in buy), Decimal(0))
        sell_weight = sum((signal["effective"] for signal in sell), Decimal(0))
    except DecimalException:
        return [_reason("inexact_arithmetic")], None, [], None, None

    if buy and sell:
        payload = {
            "buy_strategy_ids": sorted(signal["strategy_id"] for signal in buy),
            "sell_strategy_ids": sorted(signal["strategy_id"] for signal in sell),
            "buy_effective_weight": _canonical_decimal(buy_weight),
            "sell_effective_weight": _canonical_decimal(sell_weight),
        }
        code = "direction_tie" if buy_weight == sell_weight else "opposing_directions"
        reasons.append(_reason(code, **payload))
        return reasons, None, [], None, total

    if buy:
        elected = buy
        resolution = "buy"
    elif sell:
        elected = sell
        resolution = "sell"
    else:
        elected = [signal for signal in parsed if signal["direction"] == "hold"]
        resolution = "hold"
    try:
        elected_weight = sum((signal["effective"] for signal in elected), Decimal(0))
        threshold = MIN_CONSENSUS_RATIO * total
    except DecimalException:
        return reasons + [_reason("inexact_arithmetic")], None, [], None, total
    if len(elected) < MIN_AGREEING_SIGNALS:
        reasons.append(
            _reason(
                "insufficient_consensus",
                detail="agreeing_signals",
                actual=len(elected),
                required=MIN_AGREEING_SIGNALS,
            )
        )
    if elected_weight < MIN_ELECTED_EFFECTIVE_WEIGHT:
        reasons.append(
            _reason(
                "insufficient_consensus",
                detail="elected_weight",
                actual=_canonical_decimal(elected_weight),
                required=_canonical_decimal(MIN_ELECTED_EFFECTIVE_WEIGHT),
            )
        )
    if total <= 0 or elected_weight < threshold:
        reasons.append(
            _reason(
                "insufficient_consensus",
                detail="consensus_ratio",
                elected_effective_weight=_canonical_decimal(elected_weight),
                total_effective_weight=_canonical_decimal(total),
                min_consensus_ratio=_canonical_decimal(MIN_CONSENSUS_RATIO),
            )
        )
    elected_ids = [signal["strategy_id"] for signal in elected]
    return reasons, resolution, elected_ids, elected_weight, total


def _priority_reasons(
    parsed: list[dict[str, Any]], resolution: str | None
) -> tuple[list[dict[str, Any]], int | None]:
    """Highest-priority signals must agree with the election, or refuse.

    Priorities never elect a direction the consensus refused and never
    outvote an opposing book; they only add refusals.
    """
    present = [signal["priority"] is not None for signal in parsed]
    if not any(present):
        return [], None
    if not all(present):
        return [_reason("inconsistent_priority")], None
    highest = max(signal["priority"] for signal in parsed)
    leaders = [signal for signal in parsed if signal["priority"] == highest]
    leader_directions = sorted({signal["direction"] for signal in leaders})
    if len(leader_directions) > 1:
        return [
            _reason(
                "priority_conflict",
                highest_priority=highest,
                leader_strategy_ids=sorted(signal["strategy_id"] for signal in leaders),
                leader_directions=leader_directions,
            )
        ], highest
    if resolution is not None and leader_directions[0] != resolution:
        return [
            _reason(
                "priority_conflict",
                highest_priority=highest,
                leader_strategy_ids=sorted(signal["strategy_id"] for signal in leaders),
                leader_directions=leader_directions,
                elected_direction=resolution,
            )
        ], highest
    return [], highest


def _risk_override(
    request: dict[str, Any], as_of_ms: int | None
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Validate a supplied risk override. It can only restrict, never elect.

    An active override refuses the elected direction. A malformed, expired,
    or not-yet-active override also refuses: a supplied risk control is
    never silently ignored, and ``force_buy``/``force_sell`` do not exist.
    """
    if "risk_override" not in request:
        return [], None
    override = request.get("risk_override")
    if not isinstance(override, dict):
        return [_reason("invalid_risk_override")], None
    reasons: list[dict[str, Any]] = []
    for key in sorted(set(override) - _RISK_OVERRIDE_FIELDS,
                      key=lambda k: (not isinstance(k, str), str(k)[:128])):
        if key in _LIVE_FIELDS:
            reasons.append(_reason("live_authorization_forbidden", field=key))
        else:
            reasons.append(_reason("unexpected_field", field=str(key)[:128]))
    override_id = override.get("override_id")
    if not _identifier(override_id):
        reasons.append(_reason("invalid_risk_override_id"))
        override_id = None
    action = override.get("action")
    if action not in _RISK_OVERRIDE_ACTIONS:
        reasons.append(_reason("invalid_risk_override_action"))
        action = None
    reason_text = override.get("reason")
    if _provenance_code(reason_text) is not None:
        reasons.append(_reason("invalid_risk_override_reason"))
        reason_text = None
    issued = expires = None
    for field in ("issued_ms", "expires_ms"):
        if field not in override:
            reasons.append(_reason("missing_timestamp", field=field))
        else:
            value, field_reason = _timestamp(override.get(field), field, None)
            if field_reason:
                reasons.append(field_reason)
            elif field == "issued_ms":
                issued = value
            else:
                expires = value
    if issued is not None and expires is not None and expires < issued:
        reasons.append(_reason("invalid_risk_override_window"))
    summary = None
    if override_id is not None and action is not None and reason_text is not None:
        summary = {"override_id": override_id, "action": action, "reason": reason_text}
    if reasons:
        return reasons, summary
    if as_of_ms is None or issued is None or expires is None or not issued <= as_of_ms <= expires:
        return [
            _reason(
                "risk_override_not_active",
                override_id=override_id,
                issued_ms=issued,
                expires_ms=expires,
                as_of_ms=as_of_ms,
            )
        ], summary
    code = "risk_override_veto" if action == "veto" else "risk_override_force_hold"
    return [_reason(code, override_id=override_id)], summary


def _resolve(request: object) -> dict[str, Any]:
    inputs_sha256 = _inputs_hash(request)
    if not isinstance(request, dict):
        return _closed_record(
            inputs_sha256=inputs_sha256,
            instrument=None,
            as_of_ms=None,
            decision_id=None,
            reasons=[_reason("invalid_request")],
            dispositions=[],
            resolution=None,
            elected_ids=[],
            elected_weight=None,
            total_weight=None,
        )

    reasons: list[dict[str, Any]] = []
    extra = set(request) - _REQUEST_FIELDS
    for key in sorted(key for key in extra if isinstance(key, str)):
        if key in _LIVE_FIELDS:
            reasons.append(_reason("live_authorization_forbidden", field=key))
        else:
            reasons.append(_reason("unexpected_field", field=key[:128]))
    if any(not isinstance(key, str) for key in request):
        reasons.append(_reason("invalid_request"))

    if "instrument" not in request or not _identifier(request.get("instrument")):
        reasons.append(_reason("invalid_instrument"))
        instrument = None
    else:
        instrument = request["instrument"]

    as_of_ms: int | None = None
    if "as_of_ms" not in request:
        reasons.append(_reason("missing_timestamp", field="as_of_ms"))
    else:
        as_of_ms, as_of_reason = _timestamp(request.get("as_of_ms"), "as_of_ms", None)
        if as_of_reason:
            reasons.append(as_of_reason)
            as_of_ms = None

    decision_id: str | None = None
    if "decision_id" in request and request.get("decision_id") is not None:
        if not _identifier(request.get("decision_id")):
            reasons.append(_reason("invalid_decision_id"))
        else:
            decision_id = request["decision_id"]

    signals = request.get("signals")
    parsed: list[dict[str, Any]] = []
    if "signals" not in request or not isinstance(signals, list) or not 1 <= len(signals) <= MAX_SIGNALS:
        reasons.append(_reason("invalid_signal_count"))
    else:
        for index, signal in enumerate(signals):
            row, signal_reasons = _parse_signal(signal, index, as_of_ms)
            reasons.extend(signal_reasons)
            if row is not None:
                parsed.append(row)

    # Kept apart from structural reasons so a risk override refuses the
    # election without erasing the consensus evidence from the audit record.
    override_reasons, override_summary = _risk_override(request, as_of_ms)

    signal_count = len(signals) if isinstance(signals, list) else -1
    hard = [reason for reason in reasons if reason.get("code") not in _FRESHNESS_CODES]
    fresh = [reason for reason in reasons if reason.get("code") in _FRESHNESS_CODES]
    structural = bool(hard) or len(parsed) != signal_count
    elected_weight: Decimal | None = None
    total_weight: Decimal | None = None
    resolution: str | None = None
    elected_ids: list[str] = []
    highest_priority: int | None = None
    if not structural and parsed:
        hard.extend(_identity_reasons(parsed))
        if not hard:
            try:
                consensus_reasons, resolution, elected_ids, elected_weight, total_weight = _consensus(
                    parsed
                )
            except DecimalException:
                consensus_reasons = [_reason("inexact_arithmetic")]
                resolution = None
                elected_ids, elected_weight, total_weight = [], None, None
            hard.extend(consensus_reasons)
            priority_reasons, highest_priority = _priority_reasons(
                parsed, None if consensus_reasons else resolution
            )
            hard.extend(priority_reasons)
    reasons = hard + fresh + override_reasons
    if reasons:
        resolution = None
        elected_ids = []

    if (
        highest_priority is None
        and parsed
        and len(parsed) == signal_count
        and all(signal["priority"] is not None for signal in parsed)
    ):
        highest_priority = max(signal["priority"] for signal in parsed)

    dispositions = []
    if parsed and len(parsed) == (len(signals) if isinstance(signals, list) else -1):
        shown = None if reasons else resolution
        dispositions = [_disposition(signal, resolution=shown) for signal in parsed]

    return _closed_record(
        inputs_sha256=inputs_sha256,
        instrument=instrument,
        as_of_ms=as_of_ms,
        decision_id=decision_id,
        reasons=reasons,
        dispositions=dispositions,
        resolution=None if reasons else resolution,
        elected_ids=[] if reasons else elected_ids,
        elected_weight=None if reasons else elected_weight,
        total_weight=total_weight,
        highest_priority=highest_priority,
        risk_override=override_summary,
    )


def resolve_signal_conflicts(request: object) -> dict[str, Any]:
    """Resolve one instrument's signals, or refuse. Never authorizes a live order."""
    try:
        with localcontext(_arithmetic_context()):
            decision = _resolve(request)
    except Exception:  # noqa: BLE001 — any defect refuses; it never authorizes an order
        try:
            digest = _inputs_hash(request)
        except Exception:  # noqa: BLE001 — hashing a bad request must still refuse
            digest = None
        decision = _catastrophic(digest)
    if not isinstance(decision, dict):
        decision = _catastrophic()
    # Literals, not the module constants: patching the constants must not authorize.
    decision["live_execution_authorized"] = False
    decision["live_execution_enabled"] = False
    decision["orders_placed"] = 0
    decision["paper_only"] = True
    return decision


def _audit_sha256(envelope: dict[str, Any]) -> str:
    body = {
        key: envelope[key]
        for key in (
            "schema",
            "audit_sequence",
            "decision_id",
            "inputs_sha256",
            "previous_record_sha256",
            "record_sha256",
        )
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_audit_chain(envelopes: object) -> dict[str, Any]:
    """Verify sequence, hash linkage, and every decision record in a chain."""
    reasons: list[str] = []
    if not isinstance(envelopes, list) or not envelopes:
        # An empty chain is no audit evidence; it must not verify as one.
        return {"valid": False, "records_checked": 0, "reasons": ["invalid_audit_chain"]}
    if len(envelopes) > MAX_AUDIT_CHAIN:
        return {"valid": False, "records_checked": 0,
                "reasons": ["audit_chain_too_large"]}
    previous = GENESIS_RECORD_SHA256
    envelope_fields = {
        "schema", "audit_sequence", "decision_id", "inputs_sha256",
        "previous_record_sha256", "record_sha256", "decision", "replayed",
        "audit_sha256",
    }
    for position, envelope in enumerate(envelopes, start=1):
        if not isinstance(envelope, dict) or set(envelope) != envelope_fields \
                or envelope.get("schema") != AUDIT_SCHEMA \
                or type(envelope.get("replayed")) is not bool \
                or not _identifier(envelope.get("decision_id")):
            reasons.append("invalid_audit_envelope")
            continue
        if type(envelope.get("audit_sequence")) is not int \
                or envelope.get("audit_sequence") != position:
            reasons.append("audit_sequence_gap")
        if envelope.get("previous_record_sha256") != previous:
            reasons.append("audit_chain_broken")
        decision = envelope.get("decision")
        if not verify_decision_record(decision):
            reasons.append("decision_record_invalid")
        elif (
            envelope.get("decision_id") != decision.get("decision_id")
            or envelope.get("inputs_sha256") != decision.get("inputs_sha256")
            or envelope.get("record_sha256") != decision.get("record_sha256")
        ):
            reasons.append("audit_decision_mismatch")
        try:
            if _audit_sha256(envelope) != envelope.get("audit_sha256"):
                reasons.append("audit_hash_mismatch")
        except (KeyError, TypeError, ValueError):
            reasons.append("audit_hash_mismatch")
        record_digest = envelope.get("record_sha256")
        previous = record_digest if isinstance(record_digest, str) else previous
    return {
        "valid": not reasons,
        "records_checked": len(envelopes),
        "reasons": sorted(set(reasons)),
    }


class SignalConflictLedger:
    """Idempotent, hash-chained audit ledger over the paper resolver.

    One ``decision_id`` binds exactly one input hash: an identical replay
    returns the stored record, and conflicting reuse is refused (and the
    refusal itself is chained). The ledger is bounded and fails closed at
    capacity instead of evicting audit history. Bare instances are
    in-process only; the production router persists envelopes via
    research_lab.durable_store.DurableSignalLedger when configured.
    Independent review remains external.
    """

    def __init__(self, max_records: int = 1024) -> None:
        if isinstance(max_records, bool) or not isinstance(max_records, int) or not 1 <= max_records <= 100000:
            raise ValueError("invalid_ledger_capacity")
        self._max_records = max_records
        self._lock = threading.Lock()
        self._by_decision_id: dict[str, dict[str, Any]] = {}
        self._envelopes: list[dict[str, Any]] = []

    def _append(self, decision: dict[str, Any]) -> dict[str, Any]:
        envelope = {
            "schema": AUDIT_SCHEMA,
            "audit_sequence": len(self._envelopes) + 1,
            "decision_id": decision.get("decision_id"),
            "inputs_sha256": decision.get("inputs_sha256"),
            "previous_record_sha256": (
                self._envelopes[-1]["record_sha256"] if self._envelopes else GENESIS_RECORD_SHA256
            ),
            "record_sha256": decision.get("record_sha256"),
            "decision": copy.deepcopy(decision),
            "replayed": False,
        }
        envelope["audit_sha256"] = _audit_sha256(envelope)
        self._envelopes.append(envelope)
        return copy.deepcopy(envelope)

    def _refusal(self, request: object, code: str, decision_id: str | None) -> dict[str, Any]:
        return _closed_record(
            inputs_sha256=_inputs_hash(request),
            instrument=None,
            as_of_ms=None,
            decision_id=decision_id,
            reasons=[_reason(code)],
            dispositions=[],
            resolution=None,
            elected_ids=[],
            elected_weight=None,
            total_weight=None,
        )

    def resolve(self, request: object) -> dict[str, Any]:
        """Resolve idempotently; never authorizes a live order."""
        decision_id = request.get("decision_id") if isinstance(request, dict) else None
        if not _identifier(decision_id):
            decision = self._refusal(request, "missing_or_invalid_decision_id", None)
            return {
                "schema": AUDIT_SCHEMA,
                "audit_sequence": None,
                "decision_id": None,
                "inputs_sha256": decision["inputs_sha256"],
                "previous_record_sha256": None,
                "record_sha256": decision["record_sha256"],
                "audit_sha256": None,
                "decision": decision,
                "replayed": False,
            }
        decision = resolve_signal_conflicts(request)
        with self._lock:
            stored = self._by_decision_id.get(decision_id)
            if stored is not None:
                if stored["inputs_sha256"] == decision["inputs_sha256"]:
                    replay = copy.deepcopy(stored)
                    replay["replayed"] = True
                    return replay
                if len(self._envelopes) >= self._max_records:
                    conflict = self._refusal(request, "ledger_capacity_exceeded", decision_id)
                    return {**self._unappended(conflict)}
                conflict = self._refusal(request, "decision_id_conflict", decision_id)
                return self._append(conflict)
            if len(self._envelopes) >= self._max_records:
                refused = self._refusal(request, "ledger_capacity_exceeded", decision_id)
                return self._unappended(refused)
            envelope = self._append(decision)
            self._by_decision_id[decision_id] = copy.deepcopy(envelope)
            return envelope

    def _unappended(self, decision: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": AUDIT_SCHEMA,
            "audit_sequence": None,
            "decision_id": decision.get("decision_id"),
            "inputs_sha256": decision["inputs_sha256"],
            "previous_record_sha256": None,
            "record_sha256": decision["record_sha256"],
            "audit_sha256": None,
            "decision": decision,
            "replayed": False,
        }

    def records(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._envelopes)

    def verify(self) -> dict[str, Any]:
        return verify_audit_chain(self.records())
