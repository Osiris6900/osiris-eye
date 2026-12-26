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
                "events_checked": checked,
                # An empty trace passes vacuously; label it so the pass
                # is never read as evidence about a real trace.
                "vacuous": checked == 0,
                "live_execution": False,
                "live_trading_authorized": False}

    if not _finite(max_exposure) or max_exposure < 0:
        return result([{"index": -1, "invariant": "parameters",
                        "detail": "max_exposure must be finite and >= 0"}], 0)
    if not isinstance(events, (list, tuple)) or len(events) > 100_000:
        return result([{"index": -1, "invariant": "parameters",
                        "detail": "events must be a sequence of at most "
                                  "100000"}], 0)

    violations: List[Dict] = []

    def violate(index, invariant, detail):
        violations.append({"index": index, "invariant": invariant,
                           "detail": detail})

    orders: Dict[str, Dict] = {}
    filled_qty: Dict[str, float] = {}
    position_notional: Dict[str, float] = {}
    ledger_txns: set = set()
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
            if not isinstance(order_id, str) or not order_id.strip() \
                    or len(order_id) > 128:
                violate(index, "well_formed", "order.id required")
                continue
            order_id = order_id.strip()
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
            # "AAA" / " aaa " are one exposure bucket; splitting them
            # would let each bucket pass under the limit separately.
            orders[order_id] = {"symbol": symbol.strip().upper(),
                                "qty": float(qty), "price": float(price)}
            filled_qty[order_id] = 0.0

        elif kind == "fill":
            order_id = event.get("order_id")
            qty, price, side = event.get("qty"), event.get("price"), \
                event.get("side")
            if isinstance(order_id, str):
                order_id = order_id.strip()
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
            try:
                exposure = math.fsum(
                    abs(v) for v in position_notional.values())
            except OverflowError:
                exposure = math.inf
            if exposure > max_exposure + _TOL:
                violate(index, "exposure_limit",
                        f"exposure {exposure} exceeds {max_exposure}")

        elif kind == "ledger":
            txn_id = event.get("txn_id")
            if not isinstance(txn_id, str) or not txn_id.strip() or len(txn_id) > 128:
                violate(index, "well_formed", "ledger.txn_id required")
                continue
            txn_id = txn_id.strip()
            if txn_id in ledger_txns:
                # Replaying a balanced transaction double-counts it
                # while still summing to zero per copy.
                violate(index, "idempotency",
                        f"duplicate ledger txn id {txn_id!r}")
                continue
            ledger_txns.add(txn_id)
            entries = event.get("entries")
            if not isinstance(entries, (list, tuple)) or not entries or len(entries) > 10_000:
                violate(index, "ledger_conservation",
                        "ledger transaction needs 1..10000 entries")
                continue
            amounts, malformed = [], False
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("account"), str) or not entry["account"].strip() or len(entry["account"]) > 128 or not _finite(entry.get("amount")):
                    malformed = True
                    break
                amounts.append(float(entry["amount"]))
            if malformed:
                violate(index, "well_formed",
                        "ledger entries need account and finite amount")
            else:
                # fsum is exact under cancellation (1e308 + 1e308 -
                # 1e308 - 1e308), where naive summation overflowed to
                # inf and flagged a balanced transaction; tolerance
                # scales with magnitude for the same reason.
                try:
                    total = math.fsum(amounts)
                    scale = math.fsum(abs(a) for a in amounts)
                except OverflowError:
                    total, scale = math.inf, math.inf
                if abs(total) > 1e-6 + 1e-9 * scale:
                    violate(index, "ledger_conservation",
                            f"transaction sums to {total}, not zero")

        else:
            violate(index, "well_formed", f"unknown event type {kind!r}")

    return result(violations, len(events))


def verify_transition_system(initial: Hashable,
                             actions: Sequence[str],
                             step: Callable[[Hashable, str], Hashable],
                             invariant: Callable[[Hashable], bool],
                             max_depth: int,
                             max_states: int = 100_000) -> Dict:
    """Bounded model checking by BFS over all action sequences.

    ``step(state, action)`` returns the next state (return ``state`` itself
    for a blocked/no-op action).  Every distinct reachable state within
    ``max_depth`` actions is checked against ``invariant``; the first
    violation is returned with its full action path as a counterexample.
    Deterministic: actions are explored in the given order.
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 0 <= max_depth <= 64:
        raise ValueError("max_depth must be an integer in [0, 64]")
    if isinstance(max_states, bool) or not isinstance(max_states, int) or not 1 <= max_states <= 1_000_000:
        raise ValueError("max_states must be an integer in [1, 1000000]")
    # A bare string is a sequence of one-letter "actions"; refuse it.
    if not isinstance(actions, (list, tuple)) or not actions or len(actions) > 64 or any(not isinstance(a, str) or not a or len(a) > 128 for a in actions):
        raise ValueError("actions must be 1..64 non-empty strings")
    if len(set(actions)) != len(actions):
        raise ValueError("actions must be unique")
    try:
        hash(initial)
    except TypeError:
        raise ValueError("initial state must be hashable") from None

    seen = {initial}
    queue = deque([(initial, ())])
    transitions = 0
    while queue:
        state, path = queue.popleft()
        verdict = invariant(state)
        if not isinstance(verdict, bool):
            raise ValueError("invariant must return a bool")
        if not verdict:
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
            try:
                known = nxt in seen
            except TypeError:
                raise ValueError(
                    "step must return a hashable state") from None
            if not known:
                if len(seen) >= max_states:
                    # Budget exhausted is inconclusive, never a pass:
                    # unexplored states could hold the counterexample.
                    raise ValueError(
                        "state_space_budget_exceeded: exploration "
                        "incomplete, no verdict")
                seen.add(nxt)
                queue.append((nxt, path + (action,)))
    return {"pass": True, "states_checked": len(seen),
            "transitions": transitions, "counterexample": None,
            "max_depth": max_depth, "vacuous": max_depth == 0,
            "live_execution": False,
            "live_trading_authorized": False}


def paper_order_system(max_exposure_units: int):
    """Abstract paper-order machine: (exposure_units, kill_engaged, live).

    Guards: a buy/sell of one unit is blocked while the kill switch is
    engaged or when it would push |exposure| past the limit; a live-order
    attempt is always blocked (``live`` can never become True).  Returns
    ``(initial, actions, step, invariant)`` for ``verify_transition_system``.
    """
    if isinstance(max_exposure_units, bool) or not isinstance(max_exposure_units, int) or not 0 <= max_exposure_units <= 1000:
        raise ValueError("max_exposure_units must be an integer in [0, 1000]")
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
