"""Offline fail-closed paper fill reconciliation; never submits orders.

JSON input: {orders:[{id,symbol,side,quantity}],fills:[{id,order_id,quantity,price}]}.
Detects duplicate IDs, orphan fills, overfills, and invalid economics.
"""
import argparse
from decimal import Context, Decimal, DecimalException, Inexact, InvalidOperation
import json
from pathlib import Path

def positive(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number > 0 else None
    except (InvalidOperation, TypeError):
        return None

def reconcile(data, *, historical_replay=False):
    errors, orders, filled, fill_ids = [], {}, {}, set()
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list) or not isinstance(data.get("fills"), list):
        return {"passed": False, "errors": ["orders and fills arrays required"]}
    kill_switch_active = data.get("kill_switch_active", False)
    market_data_fresh = data.get("market_data_fresh", True)
    if type(kill_switch_active) is not bool or type(market_data_fresh) is not bool:
        return {"passed": False, "errors": ["invalid execution gate configuration"]}
    # Global paper execution gates: a disabled feed or operator kill switch
    # blocks every new fill, regardless of the rest of the ledger's validity.
    if not historical_replay and kill_switch_active and data["fills"]:
        return {"passed": False, "errors": ["kill switch active: paper fills blocked"]}
    if not historical_replay and not market_data_fresh and data["fills"]:
        return {"passed": False, "errors": ["stale market data: paper fills blocked"]}
    accounting = Context(prec=28)
    accounting.traps[Inexact] = True
    for order in data["orders"]:
        if not isinstance(order, dict):
            errors.append("invalid order object"); continue
        oid = order.get("id")
        if not isinstance(oid, str) or not oid or oid in orders:
            errors.append("missing or duplicate order id"); continue
        if order.get("side") not in ("buy", "sell") or not isinstance(order.get("symbol"), str) or not order["symbol"]:
            errors.append(f"{oid}: invalid symbol or side")
        qty = positive(order.get("quantity"))
        if qty is None:
            errors.append(f"{oid}: invalid order quantity")
        orders[oid] = qty
        filled[oid] = Decimal("0")
    for fill in data["fills"]:
        if not isinstance(fill, dict):
            errors.append("invalid fill object"); continue
        fid, oid = fill.get("id"), fill.get("order_id")
        if not isinstance(fid, str) or not fid or fid in fill_ids:
            errors.append("missing or duplicate fill id"); continue
        fill_ids.add(fid)
        qty, price = positive(fill.get("quantity")), positive(fill.get("price"))
        if not isinstance(oid, str) or oid not in orders:
            errors.append(f"{fid}: orphan fill"); continue
        if qty is None or price is None:
            errors.append(f"{fid}: invalid fill quantity or price"); continue
        try:
            filled[oid] = accounting.add(filled[oid], qty)
        except DecimalException:
            errors.append(f"{fid}: fill quantity outside accounting range")
            continue
        if orders[oid] is not None and filled[oid] > orders[oid]:
            errors.append(f"{oid}: overfilled")
    # Deterministic cash/position replay in fill order; no broker or network access.
    # All arithmetic uses Decimal, and every fill is linked to a validated order.
    try:
        cash = Decimal(str(data.get("starting_cash", "100000")))
        if not cash.is_finite() or cash < 0:
            cash = None
    except (InvalidOperation, TypeError, ValueError):
        cash = None
    if cash is None:
        errors.append("invalid starting cash")
        cash = Decimal("0")
    positions = {}
    order_meta = {o["id"]: o for o in data["orders"] if isinstance(o, dict) and isinstance(o.get("id"), str) and o.get("id")}
    seen = set()
    for fill in data["fills"]:
        if not isinstance(fill, dict):
            continue
        fid, oid = fill.get("id"), fill.get("order_id")
        if not isinstance(fid, str) or not fid or not isinstance(oid, str) or fid in seen:
            continue
        seen.add(fid)
        order = order_meta.get(oid)
        qty, price = positive(fill.get("quantity")), positive(fill.get("price"))
        if not order or qty is None or price is None or order.get("side") not in ("buy", "sell") or not isinstance(order.get("symbol"), str) or not order["symbol"]:
            continue
        symbol = order["symbol"]
        position = positions.get(symbol, Decimal("0"))
        try:
            notional = accounting.multiply(qty, price)
            if order["side"] == "buy":
                if cash < notional:
                    errors.append(f"{fid}: insufficient paper cash")
                    continue
                new_cash = accounting.subtract(cash, notional)
                new_position = accounting.add(position, qty)
            else:
                if position < qty:
                    errors.append(f"{fid}: insufficient paper position")
                    continue
                new_cash = accounting.add(cash, notional)
                new_position = accounting.subtract(position, qty)
        except DecimalException:
            errors.append(f"{fid}: fill outside accounting range")
            continue
        cash, positions[symbol] = new_cash, new_position
    return {"passed": not errors, "errors": errors,
            "filled_quantity": {k: str(v) for k,v in filled.items()},
            "cash": str(cash), "positions": {k: str(v) for k,v in sorted(positions.items())}}

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("ledger", type=Path)
    a = p.parse_args()
    result = reconcile(json.loads(a.ledger.read_text()))
    print(json.dumps(result))
    raise SystemExit(not result["passed"])
