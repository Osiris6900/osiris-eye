"""#395 Brinson-Fachler attribution (complements existing attribution)."""
from typing import Dict
def brinson(wp: Dict[str,float], wb: Dict[str,float], rp: Dict[str,float], rb: Dict[str,float]) -> Dict:
    total_b = sum(wb[s]*rb.get(s,0.0) for s in wb)
    alloc = sel = inter = 0.0
    for s in wp:
        wpi, wbi = wp[s], wb.get(s,0.0)
        rpi, rbi = rp.get(s,0.0), rb.get(s,0.0)
        alloc += (wpi-wbi)*(rbi-total_b); sel += wbi*(rpi-rbi); inter += (wpi-wbi)*(rpi-rbi)
    return {"allocation": alloc, "selection": sel, "interaction": inter,
            "total_active": alloc+sel+inter, "research_primitive": True}
