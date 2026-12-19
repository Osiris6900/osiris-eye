"""Deterministic, offline paper order journal with restart replay.

Never connects to an exchange. A persisted JSON snapshot is replayed after restart.
All mutations are rejected before append when risk controls or ledger validation fail.
"""
from copy import deepcopy

if __package__:
    from .check_paper_ledger import reconcile
else:
    from check_paper_ledger import reconcile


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
    # Validate the persisted projection and command log before the idempotency
    # shortcut too; otherwise a duplicate request could mask a corrupted journal.
    recover(snapshot)
    cid = command.get("command_id")
    if not isinstance(cid, str) or not cid:
        raise ValueError("command_id required")
    if cid in history:
        prior = history[cid]
        if not isinstance(prior, dict) or not isinstance(prior.get("command"), dict):
            raise ValueError("corrupt command journal")
        if prior["command"] != command:
            raise ValueError("idempotency key reused with different payload")
        return snapshot, {"status": "duplicate", "command_id": cid}
    if snapshot.get("kill_switch", False) is not False or snapshot.get("kill_switch_active", False) is not False:
        raise ValueError("kill switch active")
    if snapshot.get("market_data_fresh", False) is not True:
        raise ValueError("stale or unverified market data")
    kind = command.get("type")
    candidate = {**snapshot, "orders": [*orders], "fills": [*fills], "commands": dict(history)}
    if kind == "order":
        order = command.get("order")
        if not isinstance(order, dict):
            raise ValueError("invalid order")
        candidate["orders"].append(deepcopy(order))
    elif kind == "fill":
        fill = command.get("fill")
        if not isinstance(fill, dict):
            raise ValueError("invalid fill")
        candidate["fills"].append(deepcopy(fill))
    else:
        raise ValueError("unsupported command type")
    # Keep journal-level risk controls aligned with ledger-level controls.
    result = reconcile(candidate)
    if not result["passed"]:
        raise ValueError("; ".join(result["errors"]))
    candidate["commands"][cid] = {"command": deepcopy(command)}
    return candidate, {"status": "accepted", "command_id": cid, "ledger": result}


def recover(snapshot):
    """Validate a persisted snapshot before resuming paper simulation."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("commands"), dict):
        raise ValueError("invalid persisted journal")
    if type(snapshot.get("kill_switch", False)) is not bool:
        raise ValueError("invalid execution gate configuration")
    for cid, item in snapshot["commands"].items():
        if not isinstance(cid, str) or not cid or not isinstance(item, dict) or not isinstance(item.get("command"), dict) or item["command"].get("command_id") != cid:
            raise ValueError("corrupt command journal")
    # Match persisted orders and fills against the command log before replaying
    # historical accounting, which remains available during an emergency halt.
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
    result = reconcile(snapshot, historical_replay=True)
    if not result["passed"]:
        raise ValueError("; ".join(result["errors"]))
    return result
