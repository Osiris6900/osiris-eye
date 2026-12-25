"""Research-only primitives for OSIRIS advanced systems 9-20.

Fail-closed (#413/#415): bool/str are not numbers, zero-variance baselines
do not get an arbitrary unit denominator (a shift against a constant
reference is unbounded -> review/flag, reported as ``None`` not a fake
small z), phantom zero-quantity book levels are rejected, and simulation
work is bounded. Paper-only; nothing here routes or authorizes live.
"""
from datetime import datetime
from math import isfinite, sqrt
from statistics import mean

# Resource bounds (align with _systems_a_common): one payload must not turn
# a paper diagnostic into unbounded CPU/memory or an unbounded echo.
MAX_SERIES = 100_000
MAX_ROWS = 100_000
MAX_SIGNALS = 10_000
MAX_ASSETS = 10_000
MAX_TOTAL = 2_000_000

def _num(value, name="value"):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        out = float(value)
    except OverflowError:  # huge int is invalid input, never a crash
        raise ValueError(f"{name} must be a finite number") from None
    if not isfinite(out):
        raise ValueError(f"{name} must be a finite number")
    return out

def _finite_out(value, name):
    if value is not None and not isfinite(value):
        raise ValueError(f"{name} result is not finite")
    return value

def _int(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value

def vals(xs, name, n=1):
    if not isinstance(xs, (list, tuple)) or len(xs) > MAX_SERIES:
        raise ValueError(f"{name} requires {n}+ finite values (at most {MAX_SERIES})")
    out=[_num(x, name) for x in xs]
    if len(out)<n: raise ValueError(f"{name} requires {n}+ finite values")
    return out

def _scaled_shift(baseline, current, signed=False):
    """Mean shift / baseline sd, computed in scaled space.

    Squaring extreme finite deviations overflowed (OverflowError) and an
    inf sd would launder a real shift into 0.0/within-threshold. Scaling
    by the largest magnitude keeps every intermediate in [-2, 2]; the
    1e-12 constant-baseline rule is still applied in original units.
    None = unbounded shift (constant baseline, real diff, or overflow).
    """
    scale = max([abs(x) for x in baseline] + [abs(x) for x in current])
    if scale == 0:
        return 0.0
    rb = [x / scale for x in baseline]; rc = [x / scale for x in current]
    m = mean(rb); sd = sqrt(sum((x - m) ** 2 for x in rb) / len(rb))
    diff = mean(rc) - m
    if not signed:
        diff = abs(diff)
    if sd * scale > 1e-12:
        shift = diff / sd
        return shift if isfinite(shift) else None
    return 0.0 if diff == 0 else None

def order_book(bids, asks):
    def side(rows):
        if not isinstance(rows,(list,tuple)) or not rows or len(rows) > MAX_ROWS or any(not isinstance(x,dict) for x in rows):
            raise ValueError("invalid book levels")
        out=[(_num(x.get("price"),"price"),_num(x.get("quantity"),"quantity")) for x in rows]
        # Zero-quantity levels are phantom liquidity: a best price backed
        # by no quantity must not define spread/imbalance.
        if any(p<=0 or q<=0 for p,q in out): raise ValueError("invalid book levels")
        return out
    b,a=side(bids),side(asks); bp=max(p for p,q in b); ap=min(p for p,q in a)
    if bp>=ap: raise ValueError("crossed or locked book")
    bd=sum(q for p,q in b); ad=sum(q for p,q in a)
    if not (isfinite(bd) and isfinite(ad)):
        raise ValueError("book depth is not finite")
    # bp/2+ap/2: (bp+ap)/2 overflowed to inf at extreme prices and
    # laundered a 4000bps spread into 0.0. Imbalance likewise scaled.
    mid=bp/2+ap/2; s=max(bd,ad)
    return {"best_bid":bp,"best_ask":ap,"spread_bps":_finite_out((ap-bp)/mid*10000,"spread"),"depth_imbalance":(bd/s-ad/s)/(bd/s+ad/s),"bid_depth":bd,"ask_depth":ad}

def execution_sim(quantity, arrival_price, fills, fee_bps=0, side="buy"):
    """#389 paper-fill shortfall vs arrival; positive bps = adverse cost.

    Side-aware (a sell filled above arrival is price improvement, not cost),
    strict numeric types (bool/str rejected), fees included in the total
    executed shortfall. Unfilled opportunity cost is unknown, not zero.
    """
    def num(name, value):
        return _num(value, name)
    q, p, f = num("quantity", quantity), num("arrival_price", arrival_price), num("fee_bps", fee_bps)
    if isinstance(side, str):
        side = side.lower()
    if q <= 0 or p <= 0 or not 0 <= f <= 10_000 or side not in ("buy", "sell"):
        raise ValueError("invalid order inputs")
    if not isinstance(fills, (list, tuple)) or len(fills) > MAX_ROWS:
        raise ValueError("fills must be a list")
    done = notional = 0.0
    for x in fills:
        if not isinstance(x, dict):
            raise ValueError("each fill must be an object")
        fq, fp = num("fill quantity", x.get("quantity")), num("fill price", x.get("price"))
        if fq <= 0 or fp <= 0 or done + fq > q + 1e-9:
            raise ValueError("invalid or excess fills")
        done += fq; notional += fq * fp
    if not (isfinite(done) and isfinite(notional)):
        raise ValueError("fill totals are not finite")
    avg = _finite_out(notional / done, "average_fill_price") if done else None
    direction = 1 if side == "buy" else -1
    price_bps = _finite_out(direction * (avg - p) / p * 10000, "shortfall") if avg else None
    fees = _finite_out(notional * f / 10000, "fees")
    reference_notional = done * p
    fee_bps_effective = _finite_out(fees / reference_notional * 10000, "fee_bps") if done else None
    if avg:
        _finite_out(direction * (avg - p) * done, "slippage")
        _finite_out(price_bps + fee_bps_effective, "total_shortfall")
        _finite_out(direction * (avg - p) * done + fees, "total_shortfall")
    return {"side": side, "filled_quantity": done, "fill_ratio": done / q,
            "average_fill_price": avg,
            "implementation_shortfall_bps": price_bps,
            "price_shortfall_bps": price_bps,
            "slippage_amount": direction * (avg - p) * done if avg else None,
            "estimated_fees": fees, "fee_bps_effective": fee_bps_effective,
            "total_executed_shortfall_bps":
                price_bps + fee_bps_effective if avg else None,
            "total_executed_shortfall_amount":
                direction * (avg - p) * done + fees if avg else None,
            "unfilled_quantity": q - done,
            "unfilled_opportunity_cost": None,
            "unfilled_opportunity_cost_included": False,
            "live_execution": False, "live_trading_authorized": False}

def model_governance(reference,current,threshold=1):
    r=vals(reference,"reference",2); c=vals(current,"current",2); t=_num(threshold,"threshold")
    if t<0: raise ValueError("threshold must be non-negative")
    shift=_scaled_shift(r,c)
    return {"normalized_mean_shift":shift,"status":"review_required" if shift is None or shift>t else "within_threshold","deployment_authorized":False}

def knowledge_graph(nodes,edges):
    if not isinstance(nodes,(list,tuple)) or not isinstance(edges,(list,tuple)) \
            or len(nodes) > MAX_ROWS or len(edges) > MAX_ROWS \
            or any(not isinstance(x,dict) for x in (*nodes,*edges)):
        raise ValueError("nodes and edges must be lists of objects")
    # Ids are identities, not numbers to coerce: 123/True must not become
    # the string ids "123"/"True" and validate edges against them.
    ids=[x.get("id") for x in nodes]
    if any(not isinstance(x,str) or not x.strip() or len(x)>256 for x in ids) or len(ids)!=len(set(ids)): raise ValueError("node ids must be unique and non-empty")
    known=set(ids); bad=[i for i,e in enumerate(edges) if not isinstance(e.get("source"),str) or not isinstance(e.get("target"),str) or e.get("source") not in known or e.get("target") not in known or not isinstance(e.get("relation"),str) or not e["relation"].strip() or len(e["relation"])>256]
    return {"nodes":len(nodes),"edges":len(edges),"invalid_edge_indexes":bad,"integrity":"degraded" if bad else "valid","causality_validated":False}

def strategy_discovery(signals,returns):
    if not isinstance(signals,(list,tuple)) or not signals or len(signals)>MAX_SIGNALS: raise ValueError("signals must be a non-empty list")
    r=vals(returns,"returns",3)
    if len(signals)*len(r)>MAX_TOTAL: raise ValueError("signals matrix too large")
    out=[]
    for i,s in enumerate(signals):
        x=vals(s,f"signal {i}",3)
        if len(x)!=len(r): raise ValueError("signals and returns must align")
        # Scale before multiplying: extreme finite signal*return overflowed
        # to inf/OverflowError. Sharpe is scale-invariant; mean is rescaled
        # and must stay finite to be published.
        sx=max(abs(v) for v in x); sr=max(abs(v) for v in r)
        if sx==0 or sr==0:
            out.append({"candidate":i,"mean_return":0.0,"period_sharpe":0.0,"observations":len(r)-1}); continue
        p=[(x[j-1]/sx)*(r[j]/sr) for j in range(1,len(r))]; m=mean(p); sd=sqrt(sum((v-m)**2 for v in p)/len(p))
        mean_return=_finite_out(m*sx*sr,"mean_return")
        if sd*sx*sr>1e-12:
            sharpe=m/sd; sharpe=sharpe if isfinite(sharpe) else None
        else:
            sharpe=0.0 if m==0 else None
        out.append({"candidate":i,"mean_return":mean_return,"period_sharpe":sharpe,"observations":len(p)})
    return {"candidates":out,"multiple_testing_adjusted":False,"out_of_sample_validated":False}

def regime_change(values,window=20,threshold=2):
    x=vals(values,"values",4); w=_int(window,"window"); t=_num(threshold,"threshold")
    if w<2 or len(x)<2*w or t<=0: raise ValueError("insufficient windows or invalid threshold")
    a,b=x[-2*w:-w],x[-w:]; z=_scaled_shift(a,b,signed=True)
    return {"shift_z":z,"change_flag":z is None or abs(z)>=t,"method":"two_window_heuristic"}

def monte_carlo(mu,vol,periods=20,paths=1000,seed=7):
    import random
    mu,vol=_num(mu,"mean_return"),_num(vol,"volatility"); n,k=_int(periods,"periods"),_int(paths,"paths")
    if vol<0 or n<1 or n>10000 or k<10 or k>100000 or n*k>2000000: raise ValueError("invalid simulation parameters")
    seed=_int(seed,"seed")
    if not -(2**63) <= seed < 2**63: raise ValueError("seed out of bounds")
    rng=random.Random(seed); out=[]
    for _ in range(k):
        e=1.0
        for _ in range(n):
            r=rng.gauss(mu,vol)
            if r<=-1: e=0; break
            e*=1+r
        out.append(e-1)
    if not all(isfinite(v) for v in out): raise ValueError("simulation result is not finite")
    out.sort()
    return {"paths":k,"periods":n,"mean":mean(out),"p05":out[int(.05*(k-1))],"median":out[k//2],"p95":out[int(.95*(k-1))],"assumption":"iid_gaussian","forecast_or_guarantee":False}

def _parse_ts(value):
    if not isinstance(value,str) or not value.strip(): return None
    try: ts=datetime.fromisoformat(value.strip().replace("Z","+00:00"))
    except ValueError: return None
    return ts if ts.tzinfo is not None else None

def news_audit(items):
    if not isinstance(items,(list,tuple)) or len(items)>MAX_ROWS or any(not isinstance(x,dict) for x in items):
        raise ValueError("items must be a list of objects")
    issues=[]; seen=set()
    for i,x in enumerate(items):
        if not all(isinstance(x.get(k),str) and x[k].strip() for k in ("source","published_at","event_time","headline")):
            issues.append({"index":i,"code":"missing_provenance"})
        else:
            pub,evt=_parse_ts(x["published_at"]),_parse_ts(x["event_time"])
            if pub is None or evt is None:
                issues.append({"index":i,"code":"invalid_timestamp"})
            elif pub<evt:
                issues.append({"index":i,"code":"published_before_event"})
            key=(x["source"],x["published_at"],x["headline"])
            if key in seen: issues.append({"index":i,"code":"duplicate_item"})
            seen.add(key)
        if "sentiment" in x:
            try:
                sv=_num(x["sentiment"],"sentiment")
                if not -1<=sv<=1: raise ValueError()
            except ValueError: issues.append({"index":i,"code":"invalid_sentiment"})
    return {"received":len(items),"issues":issues,"sentiment_is_signal":False,"entitlements_verified":False}

def security_audit(permissions):
    allowed={"read_market_data","read_research","write_research","approve_release"}; issues=[]
    if isinstance(permissions,(list,tuple)) and len(permissions)>MAX_ROWS:
        raise ValueError("permissions list too large")
    if not isinstance(permissions,(list,tuple)) or not permissions:
        issues.append({"role":"","code":"no_permissions_audited"}); permissions=[]
    seen_roles=set()
    for p in permissions:
        if not isinstance(p,dict):
            issues.append({"role":"","code":"invalid_permission_entry"}); continue
        raw=p.get("permissions",[]); role=p.get("role","")
        if not isinstance(role,str) or not role.strip() or len(role)>128:
            issues.append({"role":"","code":"invalid_role"}); continue
        if role in seen_roles:
            issues.append({"role":role,"code":"duplicate_role"})
        seen_roles.add(role)
        if isinstance(raw,(str,bytes)) or not isinstance(raw,(list,tuple,set,frozenset)) or any(not isinstance(g,str) for g in raw):
            issues.append({"role":role,"code":"invalid_permissions"}); continue
        grants=set(raw)
        if grants-allowed: issues.append({"role":role,"code":"unknown_permission"})
        if "approve_release" in grants and role not in {"human_reviewer","administrator"}: issues.append({"role":role,"code":"privileged_grant"})
    return {"issues":issues,"status":"review_required" if issues else "syntactically_valid","authorization_enforced":False}

def attribution(asset_returns,weights):
    if not isinstance(asset_returns,dict) or not isinstance(weights,dict) or not asset_returns or len(asset_returns)>MAX_ASSETS or set(asset_returns)!=set(weights) or any(not isinstance(k,str) or not k.strip() or len(k)>128 for k in asset_returns): raise ValueError("asset keys must match")
    if sum(len(v) for v in asset_returns.values() if isinstance(v,(list,tuple)))>MAX_TOTAL: raise ValueError("asset returns matrix too large")
    rows={k:vals(v,k) for k,v in asset_returns.items()}
    if any(x<=-1 for v in rows.values() for x in v): raise ValueError("returns must be greater than -100%")
    if len({len(v) for v in rows.values()})!=1: raise ValueError("returns must align")
    w={k:_num(v,"weight") for k,v in weights.items()}
    if abs(sum(w.values())-1)>1e-6: raise ValueError("weights must sum to one")
    c={k:_finite_out(w[k]*mean(rows[k]),"contribution") for k in rows}
    return {"contributions":c,"portfolio_mean_return":_finite_out(sum(c.values()),"portfolio_mean_return"),"weight_sum":_finite_out(sum(w.values()),"weight_sum"),"method":"arithmetic_contribution"}

def compute_plan(tasks,workers):
    n,w=_int(tasks,"tasks"),_int(workers,"workers")
    if n<0 or n>10000000 or w<1 or w>10000: raise ValueError("invalid task/worker count")
    return {"tasks":n,"workers":w,"tasks_per_worker_ceiling":(n+w-1)//w,"distributed_execution":"not_started","runtime_measured":False}

def incident_assessment(checks):
    if not isinstance(checks,(list,tuple)) or not checks or len(checks)>MAX_ROWS \
            or any(not isinstance(c,dict) for c in checks):
        raise ValueError("checks required")
    allowed={"healthy","degraded","down","unknown"}; incidents=[]; seen=set()
    for c in checks:
        if c.get("status") not in allowed: raise ValueError("invalid component status")
        comp=c.get("component")
        if not isinstance(comp,str) or not comp.strip() or len(comp)>128 or comp in seen: raise ValueError("component names must be unique and non-empty")
        seen.add(comp)
        if "critical" in c and not isinstance(c["critical"],bool): raise ValueError("critical must be a boolean")
        if c["status"]!="healthy": incidents.append({"component":comp,"status":c["status"],"action":"block_new_risk" if c.get("critical",True) else "alert"})
    return {"overall":"incident" if incidents else "healthy","incidents":incidents,"new_risk_allowed":not any(x["action"]=="block_new_risk" for x in incidents),"automated_remediation":False}
