"""Deterministic, offline paper order journal with restart replay.

Never connects to an exchange. A persisted JSON snapshot is replayed after restart.
All mutations are rejected before append when risk controls or ledger validation fail.
"""
from decimal import Decimal, InvalidOperation
from check_paper_ledger import reconcile


def _positive(value):
    try:
        number = Decimal(str(value))
        return number.is_finite() and number > 0
    except (InvalidOperation, TypeError, ValueError):
        return False


def apply_command(snapshot, command):
    """Return (new_snapshot, result); caller persists snapshot atomically.

    Repeating an identical command ID returns the original outcome. Reusing it
    for a different payload fails closed, including after a process restart.
    """
    if not isinstance(snapshot, dict) or not isinstance(command, dict):
        raise ValueError("invalid journal input")
    orders = snapshot.get("orders")
    fills = snapshot.get("fills")
    history = snapshot.get("commands")
    if not isinstance(orders, list) or not isinstance(fills, list) or not isinstance(history, dict):
        raise ValueError("invalid journal schema")
    cid = command.get("command_id")
    if not isinstance(cid, str) or not cid:
        raise ValueError("command_id required")
    prior = history.get(cid)
    if prior is not None:
        if prior["command"] != command:
            raise ValueError("idempotency key reused with different payload")
        return snapshot, {"status": "duplicate", "command_id": cid}
    if snapshot.get("kill_switch", False) is not False:
        raise ValueError("kill switch active")
    if snapshot.get("market_data_fresh", False) is not True:
        raise ValueError("stale or unverified market data")
    kind = command.get("type")
    candidate = {**snapshot, "orders": [*orders], "fills": [*fills], "commands": dict(history)}
    if kind == "order":
        order = command.get("order")
        if not isinstance(order, dict) or not _positive(order.get("quantity")):
            raise ValueError("invalid order")
        if any(o.get("id") == order.get("id") for o in orders):
            raise ValueError("duplicate order id")
        candidate["orders"].append(dict(order))
    elif kind == "fill":
        fill = command.get("fill")
        if not isinstance(fill, dict) or not _positive(fill.get("quantity")) or not _positive(fill.get("price")):
            raise ValueError("invalid fill")
        if any(f.get("id") == fill.get("id") for f in fills):
            raise ValueError("duplicate fill id")
        candidate["fills"].append(dict(fill))
    else:
        raise ValueError("unsupported command type")
    # Keep journal-level risk controls aligned with ledger-level controls.
    result = reconcile(candidate)
    if not result["passed"]:
        raise ValueError("; ".join(result["errors"]))
    candidate["commands"][cid] = {"command": command}
    return candidate, {"status": "accepted", "command_id": cid, "ledger": result}


def recover(snapshot):
    """Validate a persisted snapshot before resuming paper simulation."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("commands"), dict):
        raise ValueError("invalid persisted journal")
    for cid, item in snapshot["commands"].items():
        if not isinstance(cid, str) or not cid or not isinstance(item, dict) or not isinstance(item.get("command"), dict) or item["command"].get("command_id") != cid:
            raise ValueError("corrupt command journal")
    # Validate the same controls after a process restart.
    # Historical fills remain valid when a kill switch is activated later.
    # Execution gates apply to new commands, not to accounting replay.
    # Verify that every persisted order and fill is backed by the command log.
    # This rejects injected or modified ledger entries on restart.
    logged_orders, logged_fills = [], []
    for item in snapshot["commands"].values():
        command = item["command"]
        if command.get("type") == "order" and isinstance(command.get("order"), dict):
            logged_orders.append(command["order"])
        elif command.get("type") == "fill" and isinstance(command.get("fill"), dict):
            logged_fills.append(command["fill"])
        else:
            raise ValueError("corrupt command type or payload")
    if logged_orders != snapshot.get("orders") or logged_fills != snapshot.get("fills"):
        raise ValueError("persisted ledger differs from command journal")
    # Gate fields must be well-formed booleans (fail closed on corruption),
    # but their current values do not invalidate already-recorded fills:
    # reconcile() would reject the whole ledger for a stale feed / active
    # kill switch, so replay accounting with the execution gates lifted.
    # apply_command() still enforces both gates for every new command.
    if not isinstance(snapshot.get("kill_switch", False), bool) or not isinstance(
        snapshot.get("market_data_fresh", True), bool
    ):
        raise ValueError("corrupt execution gate configuration")
    replay = {**snapshot, "kill_switch_active": False, "market_data_fresh": True}
    result = reconcile(replay)
    if not result["passed"]:
        raise ValueError("; ".join(result["errors"]))
    return result
