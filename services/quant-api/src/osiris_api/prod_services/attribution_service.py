"""#395 Production Brinson attribution with multi-period support."""
def brinson_multi_period(periods: list) -> dict:
    totals = {"allocation": 0, "selection": 0, "interaction": 0}
    for p in periods:
        wp, wb, rp, rb = p["wp"], p["wb"], p["rp"], p["rb"]
        total_b = sum(wb[s]*rb.get(s,0) for s in wb)
        for s in wp:
            wpi, wbi = wp[s], wb.get(s,0)
            rpi, rbi = rp.get(s,0), rb.get(s,0)
            totals["allocation"] += (wpi-wbi)*(rbi-total_b)
            totals["selection"] += wbi*(rpi-rbi)
            totals["interaction"] += (wpi-wbi)*(rpi-rbi)
    totals["total_active"] = sum(totals.values())
    totals["periods"] = len(periods)
    return totals
