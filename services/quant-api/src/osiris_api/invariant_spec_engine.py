"""System 58 deepening: temporal invariant specs over concrete traces.

Existing formal code model-checks abstract risk/kill-switch machines
and checks a fixed set of trace invariants. This engine adds a
declarative spec layer an operator can point at any caller-supplied
state trace:

* ``always`` / ``never`` -- a predicate holds at every / no state;
* ``eventually_within`` -- a predicate first holds at index <= steps;
* ``response_within`` -- every trigger state is followed by a response
  state within ``steps`` (a liveness/response property);
* ``monotonic`` -- a numeric field never decreases (or never increases).

Fail-closed honesty: a state missing the named field, or holding a
value of the wrong type for the operator, is a violation, never a
skip. A ``response_within`` property whose trigger never fires is
reported ``vacuous`` and the overall verdict becomes
``inconclusive_vacuous`` rather than a pass -- vacuous truth is not
evidence the response works. Checking one trace is not a proof:
``unbounded_proof`` and ``production_certification`` stay False.
Paper-only.
"""
from __future__ import annotations

from typing import Any

from ._systems_f_common import PAPER_ONLY, integer, name, strict
from ._systems_f_common import finite as _finite_raw

SYSTEM_ID = 58


def finite(value, field):
    try:
        return _finite_raw(value, field)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{field} must be a finite number") from None
_OPERATORS = ("eq", "ne", "lt", "le", "gt", "ge")
_KINDS = ("always", "never", "eventually_within", "response_within",
          "monotonic")


def _predicate(raw: Any, field: str) -> tuple[str, str, Any]:
    strict(raw, {"field", "operator", "value"})
    state_field = name(raw["field"], f"{field}.field")
    operator = raw["operator"]
    if operator not in _OPERATORS:
        raise ValueError(f"{field}.operator must be one of {_OPERATORS}")
    value = raw["value"]
    if isinstance(value, (bool, str)):
        if operator not in ("eq", "ne"):
            raise ValueError(
                f"{field}: bool/string values only support eq/ne")
        if isinstance(value, str):
            value = name(value, f"{field}.value")
    else:
        value = finite(value, f"{field}.value")
    return state_field, operator, value


def _holds(state: dict, predicate: tuple[str, str, Any]) -> bool | None:
    """True/False, or None when the state cannot be judged (violation)."""
    state_field, operator, value = predicate
    if state_field not in state:
        return None
    actual = state[state_field]
    if isinstance(value, bool):
        return (actual is value) if operator == "eq" else (actual is not value) \
            if isinstance(actual, bool) else None
    if isinstance(value, str):
        if not isinstance(actual, str):
            return None
        return (actual == value) if operator == "eq" else (actual != value)
    if isinstance(actual, bool) or not isinstance(actual, (int, float)):
        return None
    try:
        actual = float(actual)
    except OverflowError:
        return None
    return {"eq": actual == value, "ne": actual != value,
            "lt": actual < value, "le": actual <= value,
            "gt": actual > value, "ge": actual >= value}[operator]


def _check(trace: list[dict], spec: dict) -> dict[str, Any]:
    kind = spec["kind"]
    base = {"id": spec["id"], "kind": kind, "checked_states": len(trace),
            "vacuous": False, "first_counterexample_index": None}
    if kind in ("always", "never", "eventually_within"):
        predicate = _predicate({k: spec[k] for k in ("field", "operator", "value")}, "property")
        judgements = [_holds(state, predicate) for state in trace]
        if kind == "always":
            bad = [i for i, j in enumerate(judgements) if j is not True]
            return {**base, "pass": not bad,
                    "first_counterexample_index": bad[0] if bad else None}
        if kind == "never":
            bad = [i for i, j in enumerate(judgements) if j is not False]
            return {**base, "pass": not bad,
                    "first_counterexample_index": bad[0] if bad else None}
        steps = integer(spec["steps"], "property.steps", minimum=0,
                        maximum=10_000)
        hits = [i for i, j in enumerate(judgements) if j is True]
        passed = bool(hits) and hits[0] <= steps
        return {**base, "pass": passed, "steps": steps,
                "first_satisfying_index": hits[0] if hits else None,
                "first_counterexample_index": None if passed
                else min(steps, len(trace) - 1)}
    if kind == "response_within":
        trigger = _predicate(spec["trigger"], "property.trigger")
        response = _predicate(spec["response"], "property.response")
        steps = integer(spec["steps"], "property.steps", minimum=1,
                        maximum=10_000)
        triggers = [i for i, s in enumerate(trace)
                    if _holds(s, trigger) is True]
        unjudgeable = [i for i, s in enumerate(trace)
                       if _holds(s, trigger) is None]
        if unjudgeable:
            return {**base, "pass": False, "steps": steps,
                    "trigger_count": len(triggers),
                    "first_counterexample_index": unjudgeable[0]}
        if not triggers:
            return {**base, "pass": False, "vacuous": True, "steps": steps,
                    "trigger_count": 0}
        for i in triggers:
            window = trace[i + 1: i + 1 + steps]
            if not any(_holds(s, response) is True for s in window):
                return {**base, "pass": False, "steps": steps,
                        "trigger_count": len(triggers),
                        "first_counterexample_index": i}
        return {**base, "pass": True, "steps": steps,
                "trigger_count": len(triggers)}
    # monotonic
    state_field = name(spec["field"], "property.field")
    direction = spec["direction"]
    if direction not in ("nondecreasing", "nonincreasing"):
        raise ValueError(
            "property.direction must be nondecreasing/nonincreasing")
    if len(trace) < 2:
        # One state cannot evidence monotonicity: vacuous, not a pass
        # (same honesty rule as a response trigger that never fires).
        return {**base, "pass": False, "vacuous": True,
                "direction": direction}
    values: list[float] = []
    for i, state in enumerate(trace):
        raw = state.get(state_field)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return {**base, "pass": False, "direction": direction,
                    "first_counterexample_index": i}
        values.append(finite(raw, f"trace[{i}].{state_field}"))
    for i in range(1, len(values)):
        broken = values[i] < values[i - 1] if direction == "nondecreasing" \
            else values[i] > values[i - 1]
        if broken:
            return {**base, "pass": False, "direction": direction,
                    "first_counterexample_index": i}
    return {**base, "pass": True, "direction": direction}


_SPEC_KEYS = {
    "always": ({"id", "kind", "field", "operator", "value"}, set()),
    "never": ({"id", "kind", "field", "operator", "value"}, set()),
    "eventually_within": ({"id", "kind", "field", "operator", "value",
                           "steps"}, set()),
    "response_within": ({"id", "kind", "trigger", "response", "steps"},
                        set()),
    "monotonic": ({"id", "kind", "field", "direction"}, set()),
}


def evaluate_invariant_spec(payload: dict[str, Any]) -> dict[str, Any]:
    strict(payload, {"trace", "properties"})
    trace = payload["trace"]
    if not isinstance(trace, list) or not 1 <= len(trace) <= 10_000:
        raise ValueError("trace must be a list of 1..10000 states")
    for i, state in enumerate(trace):
        if not isinstance(state, dict) or not state or len(state) > 128:
            raise ValueError(
                f"trace[{i}] must be a non-empty object of at most 128 fields")
        for key, value in state.items():
            name(key, f"trace[{i}] key")
            if isinstance(value, str):
                if len(value) > 512:
                    raise ValueError(f"trace[{i}].{key} string too long")
            elif not isinstance(value, bool):
                finite(value, f"trace[{i}].{key}")
    properties = payload["properties"]
    if not isinstance(properties, list) \
            or not 1 <= len(properties) <= 100:
        raise ValueError("properties must be a list of 1..100 specs")
    seen: set[str] = set()
    results = []
    for i, spec in enumerate(properties):
        if not isinstance(spec, dict):
            raise ValueError(f"properties[{i}] must be an object")
        kind = spec.get("kind")
        if kind not in _KINDS:
            raise ValueError(
                f"properties[{i}].kind must be one of {_KINDS}")
        required, optional = _SPEC_KEYS[kind]
        strict(spec, required, optional)
        spec_id = name(spec["id"], f"properties[{i}].id")
        if spec_id.casefold() in seen:
            raise ValueError(f"duplicate property id {spec_id!r}")
        seen.add(spec_id.casefold())
        results.append(_check(trace, {**spec, "id": spec_id}))

    violated = [r for r in results if not r["pass"] and not r["vacuous"]]
    vacuous = [r for r in results if r["vacuous"]]
    if violated:
        verdict = "violated_on_trace"
    elif vacuous:
        verdict = "inconclusive_vacuous"
    else:
        verdict = "holds_on_trace"
    return {
        "system": SYSTEM_ID,
        "primitive": "temporal_invariant_spec_check",
        "verdict": verdict,
        "pass": verdict == "holds_on_trace",
        "trace_length": len(trace),
        "properties": results,
        "violated_property_ids": [r["id"] for r in violated],
        "vacuous_property_ids": [r["id"] for r in vacuous],
        "proof_kind": "concrete_trace_checking",
        "unbounded_proof": False,
        "production_certification": False,
        "evidence_class": "caller_supplied_snapshot",
        **PAPER_ONLY,
    }
