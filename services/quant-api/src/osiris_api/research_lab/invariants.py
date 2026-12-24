"""#415 Formal verification slice — invariant checking for paper trading.

Two complementary, deterministic checkers (no live path exists here):

1. ``check_trace`` validates a concrete event trace against the platform
   invariants: no live orders, exposure limit at every prefix, kill-switch
   blocks new orders, ledger conservation (every transaction sums to zero),
   order-id idempotency, and fills only against known prior orders within
   their quantity.  Malformed events are violations, never silently skipped
   (fail-closed).

2. ``verify_transition_system`` is a bounded model checker: breadth-first
   exploration of every reachable state up to ``max_depth`` actions,
   checking an invariant in each state and returning a concrete
   counterexample path when one fails.  ``paper_order_system`` instantiates
   it for the abstract paper-order state machine (exposure units + kill
   switch), so the guards themselves are proved over the explored space
   rather than sampled.

Bounded exploration is not an unbounded proof and passing checks are not
production certification; ``live_trading_authorized`` stays False.
"""
import math
from collections import deque
from typing import Callable, Dict, Hashable, List, Sequence, Tuple

_TOL = 1e-9


def _finite(value) -> bool:
    # Huge int is invalid input, never an OverflowError crash.
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) \
            and math.isfinite(value)
    except OverflowError:
        return False


def check_trace(events, max_exposure) -> Dict:
    """Check a paper-trading event trace against the platform invariants.

    Event shapes (all dicts with a ``type``):
      order:        {id, mode: "paper", symbol, qty, price}
      fill:         {order_id, qty, price, side: "buy"|"sell"}
      kill_switch:  {engaged: bool}
      ledger:       {txn_id, entries: [{account, amount}, ...]}
    Exposure is the absolute filled notional summed per symbol, netted by
    side, checked after every fill.
    """
    def result(violations, checked):
        return {"pass": not violations, "violations": violations,
                "events_checked": checked, "live_execution": False,
                "live_trading_authorized": False}

    if not _finite(max_exposure) or max_exposure < 0:
        return result([{"index": -1, "invariant": "parameters",
                        "detail": "max_exposure must be finite and >= 0"}], 0)
    if not isinstance(events, (list, tuple)):
        return result([{"index": -1, "invariant": "parameters",
                        "detail": "events must be a sequence"}], 0)

    violations: List[Dict] = []

    def violate(index, invariant, detail):
        violations.append({"index": index, "invariant": invariant,
                           "detail": detail})

    orders: Dict[str, Dict] = {}
    filled_qty: Dict[str, float] = {}
    position_notional: Dict[str, float] = {}
    kill_engaged = False

    for index, event in enumerate(events):
        if not isinstance(event, dict) or not isinstance(
                event.get("type"), str):
            violate(index, "well_formed", "event must be a dict with a type")
            continue
        kind = event["type"]

        if kind == "kill_switch":
            if not isinstance(event.get("engaged"), bool):
                violate(index, "well_formed",
                        "kill_switch.engaged must be a bool")
            else:
                kill_engaged = event["engaged"]

        elif kind == "order":
            order_id = event.get("id")
            if not isinstance(order_id, str) or not order_id.strip():
                violate(index, "well_formed", "order.id required")
                continue
            if order_id in orders:
                violate(index, "idempotency",
                        f"duplicate order id {order_id!r}")
                continue
            # Fail-closed: anything not explicitly paper is a live order.
            if event.get("mode") != "paper":
                violate(index, "no_live_orders",
                        f"order {order_id!r} mode is not 'paper'")
            if kill_engaged:
                violate(index, "kill_switch",
                        f"order {order_id!r} accepted while kill switch "
                        "engaged")
            qty, price = event.get("qty"), event.get("price")
            symbol = event.get("symbol")
            if not _finite(qty) or qty <= 0 or not _finite(price) \
                    or price <= 0 or not isinstance(symbol, str) \
                    or not symbol.strip():
                violate(index, "well_formed",
                        "order needs symbol, qty > 0 and price > 0")
                continue
            orders[order_id] = {"symbol": symbol, "qty": float(qty),
                                "price": float(price)}
            filled_qty[order_id] = 0.0

        elif kind == "fill":
            order_id = event.get("order_id")
            qty, price, side = event.get("qty"), event.get("price"), \
                event.get("side")
            if not isinstance(order_id, str) or order_id not in orders:
                violate(index, "known_order",
                        "fill references unknown or future order")
                continue
            if not _finite(qty) or qty <= 0 or not _finite(price) \
                    or price <= 0 or side not in ("buy", "sell"):
                violate(index, "well_formed",
                        "fill needs qty > 0, price > 0, side buy/sell")
                continue
            filled_qty[order_id] += float(qty)
            if filled_qty[order_id] > orders[order_id]["qty"] + _TOL:
                violate(index, "fill_within_order",
                        f"cumulative fill exceeds order {order_id!r} qty")
            symbol = orders[order_id]["symbol"]
            signed = float(qty) * float(price) * (1 if side == "buy" else -1)
            position_notional[symbol] = \
                position_notional.get(symbol, 0.0) + signed
            exposure = sum(abs(v) for v in position_notional.values())
            if exposure > max_exposure + _TOL:
                violate(index, "exposure_limit",
                        f"exposure {exposure} exceeds {max_exposure}")

        elif kind == "ledger":
            entries = event.get("entries")
            if not isinstance(entries, (list, tuple)) or not entries:
                violate(index, "ledger_conservation",
                        "ledger transaction needs entries")
                continue
            total, malformed = 0.0, False
            for entry in entries:
                if not isinstance(entry, dict) \
                        or not isinstance(entry.get("account"), str) \
                        or not entry["account"].strip() \
                        or not _finite(entry.get("amount")):
                    malformed = True
                    break
                total += float(entry["amount"])
            if malformed:
                violate(index, "well_formed",
                        "ledger entries need account and finite amount")
            elif abs(total) > 1e-6:
                violate(index, "ledger_conservation",
                        f"transaction sums to {total}, not zero")

        else:
            violate(index, "well_formed", f"unknown event type {kind!r}")

    return result(violations, len(events))


def verify_transition_system(initial: Hashable,
                             actions: Sequence[str],
                             step: Callable[[Hashable, str], Hashable],
                             invariant: Callable[[Hashable], bool],
                             max_depth: int) -> Dict:
    """Bounded model checking by BFS over all action sequences.

    ``step(state, action)`` returns the next state (return ``state`` itself
    for a blocked/no-op action).  Every distinct reachable state within
    ``max_depth`` actions is checked against ``invariant``; the first
    violation is returned with its full action path as a counterexample.
    Deterministic: actions are explored in the given order.
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) \
            or max_depth < 0:
        raise ValueError("max_depth must be an integer >= 0")
    if not actions or any(not isinstance(a, str) or not a for a in actions):
        raise ValueError("actions must be non-empty strings")
    if len(set(actions)) != len(actions):
        raise ValueError("actions must be unique")

    seen = {initial}
    queue = deque([(initial, ())])
    transitions = 0
    while queue:
        state, path = queue.popleft()
        if not invariant(state):
            return {"pass": False, "states_checked": len(seen),
                    "transitions": transitions,
                    "counterexample": list(path),
                    "violating_state": repr(state),
                    "live_execution": False,
                    "live_trading_authorized": False}
        if len(path) >= max_depth:
            continue
        for action in actions:
            nxt = step(state, action)
            transitions += 1
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, path + (action,)))
    return {"pass": True, "states_checked": len(seen),
            "transitions": transitions, "counterexample": None,
            "max_depth": max_depth, "live_execution": False,
            "live_trading_authorized": False}


def paper_order_system(max_exposure_units: int):
    """Abstract paper-order machine: (exposure_units, kill_engaged, live).

    Guards: a buy/sell of one unit is blocked while the kill switch is
    engaged or when it would push |exposure| past the limit; a live-order
    attempt is always blocked (``live`` can never become True).  Returns
    ``(initial, actions, step, invariant)`` for ``verify_transition_system``.
    """
    if isinstance(max_exposure_units, bool) \
            or not isinstance(max_exposure_units, int) \
            or max_exposure_units < 0:
        raise ValueError("max_exposure_units must be an integer >= 0")
    initial: Tuple[int, bool, bool] = (0, False, False)
    actions = ("buy", "sell", "engage_kill", "disengage_kill",
               "attempt_live_order")

    def step(state, action):
        exposure, kill, live = state
        if action == "engage_kill":
            return (exposure, True, live)
        if action == "disengage_kill":
            return (exposure, False, live)
        if action == "attempt_live_order":
            return state  # always blocked: no live path
        delta = 1 if action == "buy" else -1
        if kill or abs(exposure + delta) > max_exposure_units:
            return state
        return (exposure + delta, kill, live)

    def invariant(state):
        exposure, _kill, live = state
        return live is False and abs(exposure) <= max_exposure_units

    return initial, actions, step, invariant


def verify_paper_order_guards(max_exposure_units: int = 3,
                              max_depth: int = 8) -> Dict:
    """Prove (bounded) that the paper guards hold for all action sequences."""
    initial, actions, step, invariant = paper_order_system(
        max_exposure_units)
    out = verify_transition_system(initial, actions, step, invariant,
                                   max_depth)
    out["max_exposure_units"] = max_exposure_units
    return out
