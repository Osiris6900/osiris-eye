"""#393 Production drift monitoring with alerts."""
import math
def psi_alert(base, cur, threshold: float = 0.2) -> dict:
    lo, hi = min(base+cur), max(base+cur)
    if hi <= lo: return {"psi": 0, "alert": False}
    width = (hi-lo)/10
    def hist(a):
        h = [0]*10
        for v in a: h[min(9, int((v-lo)/width))] += 1
        return [c/len(a) for c in h]
    pb, pc = hist(base), hist(cur)
    psi = sum((max(c,1e-6)-max(b,1e-6))*math.log(max(c,1e-6)/max(b,1e-6)) for b,c in zip(pb,pc))
    return {"psi": psi, "alert": psi > threshold, "threshold": threshold}
