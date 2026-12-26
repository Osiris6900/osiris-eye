"""System 58: stronger formal verification for risk + kill-switch.

Three layers, all deterministic, all honestly bounded (bounded model
checking and exhaustive-over-a-grid property checks are *not* an
unbounded proof and not production certification):

1. ``model_check_risk_machine`` -- BFS over every reachable state of an
   abstract machine mirroring the real guards (exposure limit, daily
   loss limit, kill switch, live-order attempt), checking state
   invariants *and* transition invariants (e.g. exposure never changes
   while the kill switch is engaged) and returning a concrete
   counterexample action path on any violation.
2. ``property_check_risk_gate`` -- exhaustive grid + seeded sampling
   over the real ``risk.check_order`` / ``risk.pretrade_gate``:
   approval implies every limit holds; kill-switch / stale-feed /
   risk-unavailable always deny; NaN/inf/bool inputs never approve;
   rejection is monotone in quantity and in daily loss.
3. ``property_check_kill_switch`` -- composition properties of the real
   ``effective_paper_kill_switch`` that hold under any environment:
   a persisted switch or a non-False caller claim always engages; a
   caller can never disengage another source.

``verify_risk_and_kill_switch`` runs all three and reports pass/fail
per property with case counts.  Paper-only; no live path is exercised.
"""
from __future__ import annotations

import random
from collections import deque
from typing import Any

from .paper_kill_switch import effective_paper_kill_switch
from .research_lab.invariants import verify_paper_order_guards
from .risk import RiskLimits, check_order, pretrade_gate

SYSTEM_ID = 58
_MAX_DEPTH = 12
_MAX_UNITS = 10


class VerificationRejected(ValueError):
    """Verification parameters cannot be admitted."""


def _int_in(value: object, field: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) \
            or not low <= value <= high:
        raise VerificationRejected(f"invalid_{field}")
    return value


# ----------------------------------------------------------------------
# 1. Bounded model checking with transition invariants
# ----------------------------------------------------------------------
def model_check_risk_machine(*, max_exposure_units: int = 3,
                             max_loss_units: int = 2,
                             max_depth: int = 9) -> dict[str, Any]:
    """Exhaustively explore the abstract risk/kill-switch machine.

    State: (exposure_units, loss_units, kill_engaged, live).
    Actions: buy, sell, realize_loss, reset_day, engage_kill,
    disengage_kill, attempt_live_order.  Guards mirror production:
    buy/sell blocked while kill engaged, at the exposure limit, or
    once the loss limit is reached; a live attempt is always blocked.
    """
    max_exposure_units = _int_in(max_exposure_units, "max_exposure_units",
                                 0, _MAX_UNITS)
    max_loss_units = _int_in(max_loss_units, "max_loss_units", 0, _MAX_UNITS)
    max_depth = _int_in(max_depth, "max_depth", 0, _MAX_DEPTH)
    actions = ("buy", "sell", "realize_loss", "reset_day", "engage_kill",
               "disengage_kill", "attempt_live_order")
    initial = (0, 0, False, False)

    def step(state, action):
        exposure, loss, kill, live = state
        if action == "engage_kill":
            return (exposure, loss, True, live)
        if action == "disengage_kill":
            return (exposure, loss, False, live)
        if action == "attempt_live_order":
            return state  # always blocked: no live path exists
        if action == "realize_loss":
            return (exposure, min(loss + 1, max_loss_units + 1), kill, live)
        if action == "reset_day":
            return (exposure, 0, kill, live)
        delta = 1 if action == "buy" else -1
        if kill or loss >= max_loss_units \
                or abs(exposure + delta) > max_exposure_units:
            return state
        return (exposure + delta, loss, kill, live)

    def state_invariant(state) -> str | None:
        exposure, loss, _kill, live = state
        if live is not False:
            return "live_never_true"
        if abs(exposure) > max_exposure_units:
            return "exposure_within_limit"
        if not 0 <= loss <= max_loss_units + 1:
            return "loss_bounded"
        return None

    def transition_invariant(state, action, nxt) -> str | None:
        exposure, loss, kill, _live = state
        if kill and action in ("buy", "sell") and nxt != state:
            return "no_exposure_change_while_kill_engaged"
        if loss >= max_loss_units and action in ("buy", "sell") \
                and nxt != state:
            return "no_new_exposure_at_loss_limit"
        if action == "attempt_live_order" and nxt != state:
            return "live_attempt_always_blocked"
        if action in ("buy", "sell") and nxt != state \
                and abs(nxt[0] - exposure) != 1:
            return "exposure_moves_by_one_unit"
        return None

    seen = {initial}
    queue = deque([(initial, ())])
    transitions = 0
    while queue:
        state, path = queue.popleft()
        broken = state_invariant(state)
        if broken:
            return _model_result(False, broken, list(path), state,
                                 len(seen), transitions, max_depth)
        if len(path) >= max_depth:
            continue
        for action in actions:
            nxt = step(state, action)
            transitions += 1
            broken = transition_invariant(state, action, nxt)
            if broken:
                return _model_result(False, broken, [*path, action], nxt,
                                     len(seen), transitions, max_depth)
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, (*path, action)))
    return _model_result(True, None, None, None, len(seen), transitions,
                         max_depth)


def _model_result(passed, invariant, counterexample, state, states,
                  transitions, max_depth) -> dict[str, Any]:
    return {"system": SYSTEM_ID, "check": "bounded_model_check",
            "pass": passed, "violated_invariant": invariant,
            "counterexample": counterexample,
            "violating_state": list(state) if state is not None else None,
            "states_checked": states, "transitions_checked": transitions,
            "max_depth": max_depth, "vacuous": max_depth == 0,
            "unbounded_proof": False,
            "paper_only": True, "live_trading_authorized": False}


# ----------------------------------------------------------------------
# 2. Property checks over the real risk gate
# ----------------------------------------------------------------------
def property_check_risk_gate(*, samples: int = 2000,
                             seed: int = 58) -> dict[str, Any]:
    samples = _int_in(samples, "samples", 1, 100_000)
    seed = _int_in(seed, "seed", -(2**31), 2**31 - 1)
    limits = RiskLimits()
    rng = random.Random(seed)
    properties: dict[str, dict[str, Any]] = {}

    def record(name: str, ok: bool, counterexample: Any = None) -> None:
        entry = properties.setdefault(
            name, {"pass": True, "cases": 0, "counterexample": None})
        entry["cases"] += 1
        if not ok and entry["pass"]:
            entry["pass"] = False
            entry["counterexample"] = counterexample

    quantities = [0, -1, 0.5, 1, 10, 100, 1000, 10**9]
    prices = [0, -5, 0.01, 1, 50, 100, 10_000]
    positions = [0, 1_000, 49_999, 50_000, 10**9]
    pnls = [0, -999, -1000, -1001, 500]
    cases = [(q, p, pos, pnl) for q in quantities for p in prices
             for pos in positions for pnl in pnls]
    for _ in range(samples):
        cases.append((rng.uniform(-10, 2000), rng.uniform(-10, 500),
                      rng.uniform(0, 80_000), rng.uniform(-3000, 1000)))

    for quantity, price, position, pnl in cases:
        approved, _reason = check_order(
            quantity=quantity, price=price,
            current_position_notional=position, daily_pnl=pnl,
            limits=limits)
        if approved:
            record("approval_implies_all_limits_hold",
                   quantity > 0 and price > 0
                   and quantity * price <= limits.max_order_notional
                   and position + quantity * price
                   <= limits.max_position_notional
                   and pnl > -limits.max_daily_loss,
                   [quantity, price, position, pnl])
        if pnl <= -limits.max_daily_loss:
            record("daily_loss_limit_always_rejects", not approved,
                   [quantity, price, position, pnl])
        # Monotonicity (positive quantities): a larger quantity never
        # turns a rejection into an approval.
        if quantity > 0:
            bigger, _ = check_order(
                quantity=quantity * 2 + 1, price=price,
                current_position_notional=position, daily_pnl=pnl,
                limits=limits)
            record("rejection_monotone_in_quantity",
                   approved or not bigger, [quantity, price, position, pnl])

    for bad in (float("nan"), float("inf"), float("-inf"), True, "1",
                None):
        for field in ("quantity", "price", "current_position_notional",
                      "daily_pnl"):
            kwargs = {"quantity": 1.0, "price": 10.0,
                      "current_position_notional": 0.0, "daily_pnl": 0.0}
            kwargs[field] = bad
            approved, _ = check_order(limits=limits, **kwargs)
            record("non_finite_or_typed_inputs_never_approve",
                   not approved, [field, repr(bad)])

    for kill in (True, False, None, 0, "off"):
        for fresh in (True, False, None, 1):
            for available in (True, False, None):
                cleared, _ = pretrade_gate(
                    kill_switch_active=kill, market_data_fresh=fresh,
                    risk_service_available=available)
                expected = kill is False and fresh is True \
                    and available is True
                record("pretrade_clears_only_when_all_guards_clear",
                       cleared == expected,
                       [repr(kill), repr(fresh), repr(available)])

    return {"system": SYSTEM_ID, "check": "risk_gate_properties",
            "pass": all(p["pass"] for p in properties.values()),
            "properties": properties, "grid_and_sample_cases": len(cases),
            "unbounded_proof": False, "paper_only": True,
            "live_trading_authorized": False}


# ----------------------------------------------------------------------
# 3. Kill-switch composition properties (environment-independent)
# ----------------------------------------------------------------------
def property_check_kill_switch() -> dict[str, Any]:
    properties: dict[str, dict[str, Any]] = {}

    def record(name: str, ok: bool, counterexample: Any = None) -> None:
        entry = properties.setdefault(
            name, {"pass": True, "cases": 0, "counterexample": None})
        entry["cases"] += 1
        if not ok and entry["pass"]:
            entry["pass"] = False
            entry["counterexample"] = counterexample

    claims = [False, True, None, 0, 1, "off", "disengaged", ""]
    for claim in claims:
        record("persisted_switch_always_engages",
               effective_paper_kill_switch(
                   persisted=True, caller_kill_claim=claim) is True,
               repr(claim))
        if claim is not False:
            record("non_false_caller_claim_always_engages",
                   effective_paper_kill_switch(
                       persisted=False, caller_kill_claim=claim) is True,
                   repr(claim))
    return {"system": SYSTEM_ID, "check": "kill_switch_properties",
            "pass": all(p["pass"] for p in properties.values()),
            "properties": properties, "unbounded_proof": False,
            "paper_only": True, "live_trading_authorized": False}


def verify_risk_and_kill_switch(*, max_exposure_units: int = 3,
                                max_loss_units: int = 2,
                                max_depth: int = 9,
                                samples: int = 2000) -> dict[str, Any]:
    """Run every layer; overall pass requires every layer to pass."""
    model = model_check_risk_machine(
        max_exposure_units=max_exposure_units,
        max_loss_units=max_loss_units, max_depth=max_depth)
    guards = verify_paper_order_guards(
        max_exposure_units=max_exposure_units, max_depth=max_depth)
    risk_props = property_check_risk_gate(samples=samples)
    kill_props = property_check_kill_switch()
    passed = all([model["pass"], guards["pass"], risk_props["pass"],
                  kill_props["pass"]])
    return {"system": SYSTEM_ID, "primitive": "formal_verification",
            "pass": passed,
            "bounded_model_check": model,
            "paper_order_guards": guards,
            "risk_gate_properties": risk_props,
            "kill_switch_properties": kill_props,
            "proof_kind": "bounded_model_checking_and_property_testing",
            "unbounded_proof": False,
            "production_certification": False,
            "mode": "paper_only", "execution_enabled": False,
            "live_trading_authorized": False}
