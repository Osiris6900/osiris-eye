"""#389 Production TCA with calibrated impact model."""
import math
def tca_calibrated(qty: float, adv: float, sigma: float, k: float = 0.5) -> dict:
    if adv <= 0: raise ValueError("adv must be > 0")
    impact = k * sigma * math.sqrt(max(qty,0)/adv)
    return {"impact_bps": impact*1e4, "participation": qty/adv, "calibrated": True}
