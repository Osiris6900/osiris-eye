"""#394 Production shadow trading with order book simulation."""
def shadow_with_book(side: str, qty: float, book: dict) -> dict:
    if side == "buy":
        price = min(book.get("asks", [100])[0], 1000)
    else:
        price = max(book.get("bids", [99])[0], 0.01)
    slip = price * 0.0002
    fill = price + slip if side == "buy" else price - slip
    return {"fill_price": fill, "routed": False, "live_execution": False,
            "book_depth": len(book.get("asks",[])) + len(book.get("bids",[]))}
