"""#414 platform-expansion slices (round 5) — paper-only primitives.

Deterministic, synthetic-input, fail-closed logic for the packages that
had no in-repo primitive yet: sandbox connectivity state, futures
margin/expiry, cross-market arbitrage research checks, alternative-data
entitlement/PIT gating, 4-label regime + OOS scoring, execution
simulation (queue/partial/impact/cancel-race), paper treasury
reconciliation, IAM key-rotation/privileged-access review, compliance
retention reporting, progressive-rollout/artifact verification, and
model-governance approval/safe-disable.

Nothing here connects to a venue, moves money, bills anyone, makes a
legal determination, or authorizes live trading.  Billing/payments are
deliberately absent (owner decision + provider required).  Every result
carries ``live_trading_authorized=False``; malformed input raises or
returns an explicit denial, never a plausible-looking success.
"""
import hashlib
import math
from typing import Dict, List

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



LIVE = {"live_execution": False, "live_trading_authorized": False}


def _num(name, v, *, lo=None, hi=None, strict_lo=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) \
            or not _finite(v):
        raise ValueError(f"{name} must be a finite number")
    if lo is not None and (v <= lo if strict_lo else v < lo):
        raise ValueError(f"{name} out of range")
    if hi is not None and v > hi:
        raise ValueError(f"{name} out of range")
    return float(v)


# --- 1. Exchange/broker sandbox connectivity ---------------------------
class SandboxSession:
    """Capability matrix + disconnect/replay state machine (no sockets).

    Sequence numbers must be contiguous; a gap or duplicate after
    reconnect fails closed until a snapshot resync is declared.
    """

    CAPABILITIES = {"market_data": True, "paper_orders": True,
                    "live_orders": False, "withdrawals": False}

    def __init__(self, venue: str):
        if not isinstance(venue, str) or not venue.strip():
            raise ValueError("venue required")
        self.venue, self.state, self._next_seq = venue, "disconnected", None
        self.audit: List[Dict] = []

    def _log(self, event, ok, reason):
        self.audit.append({"event": event, "ok": ok, "reason": reason})

    def capability(self, name) -> Dict:
        allowed = self.CAPABILITIES.get(name, False)
        return {"venue": self.venue, "capability": name,
                "allowed": allowed, "fail_closed": not allowed, **LIVE}

    def connect(self, snapshot_seq) -> Dict:
        if isinstance(snapshot_seq, bool) \
                or not isinstance(snapshot_seq, int) or snapshot_seq < 0:
            raise ValueError("snapshot_seq must be a non-negative integer")
        self.state, self._next_seq = "connected", snapshot_seq + 1
        self._log("connect", True, "snapshot_applied")
        return {"pass": True, "state": self.state, **LIVE}

    def disconnect(self) -> Dict:
        self.state = "disconnected"
        self._log("disconnect", True, "explicit")
        return {"pass": True, "state": self.state, **LIVE}

    def apply_message(self, seq) -> Dict:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError("seq must be a non-negative integer")
        if self.state != "connected":
            self._log("message", False, "not_connected")
            return {"pass": False, "reason": "not_connected",
                    "fail_closed": True, **LIVE}
        if seq != self._next_seq:
            reason = "duplicate_seq" if seq < self._next_seq \
                else "seq_gap_requires_resync"
            self.state = "resync_required"
            self._log("message", False, reason)
            return {"pass": False, "reason": reason, "state": self.state,
                    "fail_closed": True, **LIVE}
        self._next_seq += 1
        return {"pass": True, "state": self.state,
                "next_seq": self._next_seq, **LIVE}


# --- 2. Derivatives: futures margin + expiry settlement ----------------
def futures_margin(qty, price, multiplier, initial_rate,
                   maintenance_rate, equity) -> Dict:
    qty = _num("qty", qty)  # signed: long +, short -
    price = _num("price", price, lo=0, strict_lo=True)
    multiplier = _num("multiplier", multiplier, lo=0, strict_lo=True)
    initial_rate = _num("initial_rate", initial_rate, lo=0, hi=1)
    maintenance_rate = _num("maintenance_rate", maintenance_rate, lo=0, hi=1)
    equity = _num("equity", equity)
    if maintenance_rate > initial_rate:
        raise ValueError("maintenance_rate must be <= initial_rate")
    notional = abs(qty) * price * multiplier
    initial, maintenance = notional * initial_rate, notional * maintenance_rate
    return {"notional": notional, "initial_margin": initial,
            "maintenance_margin": maintenance,
            "excess_equity": equity - initial,
            "margin_call": equity < maintenance,
            "may_open": qty != 0 and initial > 0 and equity >= initial, "paper_only": True, **LIVE}


def expiry_settlement(qty, entry_price, settlement_price, multiplier,
                      *, expired: bool) -> Dict:
    if expired is not True:
        return {"pass": False, "reason": "not_expired",
                "fail_closed": True, **LIVE}
    qty = _num("qty", qty)
    entry = _num("entry_price", entry_price, lo=0, strict_lo=True)
    settle = _num("settlement_price", settlement_price, lo=0)
    mult = _num("multiplier", multiplier, lo=0, strict_lo=True)
    return {"pass": True, "pnl": qty * (settle - entry) * mult,
            "cash_settled_paper": True, **LIVE}


# --- 3. Cross-market arbitrage research (no executable claim) ----------
def arbitrage_research(buy, sell, *, fx_rate=1.0, fee_bps=0.0,
                       max_skew_s=1.0, qty=1.0) -> Dict:
    """Net-edge check; stale/skewed/thin quotes deny, never extrapolate.

    buy/sell: {price, ts, depth}.  Prices in their own currency; sell
    proceeds converted at fx_rate.  Research signal only.
    """
    for name, leg in (("buy", buy), ("sell", sell)):
        if not isinstance(leg, dict):
            raise ValueError(f"{name} leg must be an object")
        _num(f"{name}.price", leg.get("price"), lo=0, strict_lo=True)
        _num(f"{name}.ts", leg.get("ts"), lo=0)
        _num(f"{name}.depth", leg.get("depth"), lo=0)
    fx = _num("fx_rate", fx_rate, lo=0, strict_lo=True)
    fee = _num("fee_bps", fee_bps, lo=0, hi=10000) / 10000.0
    qty = _num("qty", qty, lo=0, strict_lo=True)
    skew = abs(buy["ts"] - sell["ts"])
    if skew > _num("max_skew_s", max_skew_s, lo=0):
        return {"pass": False, "reason": "quotes_not_synchronized",
                "skew_s": skew, "fail_closed": True, **LIVE}
    if min(buy["depth"], sell["depth"]) < qty:
        return {"pass": False, "reason": "insufficient_executable_depth",
                "fail_closed": True, **LIVE}
    cost = buy["price"] * qty * (1 + fee)
    proceeds = sell["price"] * fx * qty * (1 - fee)
    return {"pass": proceeds > cost, "net_edge": proceeds - cost,
            "skew_s": skew, "research_only": True,
            "executable_claim": False, **LIVE}


# --- 4. Alternative data: entitlement + point-in-time gate -------------
def alt_data_admit(record, *, entitled_sources, as_of) -> Dict:
    if not isinstance(record, dict):
        raise ValueError("record must be an object")
    _num("as_of", as_of, lo=0)
    source = record.get("source")
    if not isinstance(entitled_sources, (list, tuple, set, frozenset)) \
            or not isinstance(source, str) \
            or source not in entitled_sources:
        return {"pass": False, "reason": "source_not_entitled",
                "fail_closed": True, **LIVE}
    if not isinstance(record.get("provenance"), str) \
            or not record["provenance"].strip():
        return {"pass": False, "reason": "provenance_missing",
                "fail_closed": True, **LIVE}
    avail = _num("available_at", record.get("available_at"), lo=0)
    event = _num("event_at", record.get("event_at"), lo=0)
    if avail < event:
        return {"pass": False, "reason": "available_before_event",
                "fail_closed": True, **LIVE}
    if avail > as_of:  # would leak future information into as_of view
        return {"pass": False, "reason": "not_available_point_in_time",
                "fail_closed": True, **LIVE}
    return {"pass": True, "source": source, "point_in_time": True, **LIVE}


# --- 5. Market regime: 4 labels + OOS evaluation -----------------------
def regime_label(returns, *, vol_volatile=0.02, vol_crisis=0.05,
                 trend_threshold=0.01) -> Dict:
    if not isinstance(returns, (list, tuple)) or len(returns) < 5:
        raise ValueError("at least 5 returns required")
    vol_volatile = _num("vol_volatile", vol_volatile, lo=0, strict_lo=True)
    vol_crisis = _num("vol_crisis", vol_crisis, lo=0, strict_lo=True)
    trend_threshold = _num("trend_threshold", trend_threshold, lo=0)
    if vol_crisis < vol_volatile:
        raise ValueError("vol_crisis must be >= vol_volatile")
    rs = [_num("return", r) for r in returns]
    mean = sum(rs) / len(rs)
    vol = math.sqrt(sum((r - mean) ** 2 for r in rs) / len(rs))
    drift = sum(rs)
    if vol >= vol_crisis:
        label = "crisis"
    elif vol >= vol_volatile:
        label = "volatile"
    elif abs(drift) >= trend_threshold:
        label = "trending"
    else:
        label = "ranging"
    return {"label": label, "volatility": vol, "drift": drift, **LIVE}


def regime_oos(returns, *, window=10) -> Dict:
    """Label each window, score against next-window realized vol bucket.

    Strictly causal: label at t uses returns[t-window:t] only.
    """
    if not isinstance(returns, (list, tuple)) or len(returns) < window + 2:
        raise ValueError("insufficient returns for OOS evaluation")
    rs = [_num("return", r) for r in returns]
    hits = total = 0
    by_label: Dict[str, Dict] = {}
    for t in range(window, len(rs)):
        label = regime_label(rs[t - window:t])["label"]
        nxt = abs(rs[t])
        stressed = nxt >= 0.02
        predicted_stress = label in ("volatile", "crisis")
        hits += int(predicted_stress == stressed)
        total += 1
        bucket = by_label.setdefault(label, {"n": 0, "stressed_next": 0})
        bucket["n"] += 1
        bucket["stressed_next"] += int(stressed)
    return {"n": total, "stress_accuracy": hits / total if total else 0.0,
            "by_label": by_label, "causal": True, **LIVE}


# --- 6. Execution simulator: queue, partial, impact, cancel race -------
def simulate_execution(side, qty, limit_price, *, book, queue_ahead=0.0,
                       impact_bps_per_unit=0.0, cancel_before_fill=False) -> Dict:
    """Deterministic paper fill vs a supplied book [{price, qty}, ...]."""
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy/sell")
    qty = _num("qty", qty, lo=0, strict_lo=True)
    limit = _num("limit_price", limit_price, lo=0, strict_lo=True)
    ahead = _num("queue_ahead", queue_ahead, lo=0)
    impact_rate = _num("impact_bps_per_unit", impact_bps_per_unit, lo=0)
    if impact_rate * qty > 10000:
        raise ValueError("cumulative impact would exceed 100% of price")
    if not isinstance(cancel_before_fill, bool):
        raise ValueError("cancel_before_fill must be a boolean")
    if cancel_before_fill:
        return {"filled": 0.0, "remaining": qty, "cancelled": True,
                "avg_price": None, "paper_only": True, **LIVE}
    if not isinstance(book, (list, tuple)):
        raise ValueError("book must be a list of levels")
    levels = []
    for lvl in book:
        if not isinstance(lvl, dict):
            raise ValueError("book levels must be objects")
        p = _num("book.price", lvl.get("price"), lo=0, strict_lo=True)
        q = _num("book.qty", lvl.get("qty"), lo=0)
        if (side == "buy" and p <= limit) or (side == "sell" and p >= limit):
            levels.append((p, q))
    levels.sort(reverse=(side == "sell"))
    remaining, filled, cost = qty, 0.0, 0.0
    for price, avail in levels:
        usable = max(avail - ahead, 0.0)
        ahead = max(ahead - avail, 0.0)
        take = min(usable, remaining)
        impact = price * impact_rate / 10000.0 * take
        cost += take * price + (impact if side == "buy" else -impact)
        filled += take
        remaining -= take
        if remaining == 0:
            break
    return {"filled": filled, "remaining": remaining, "cancelled": False,
            "partial": 0 < filled < qty,
            "avg_price": cost / filled if filled else None,
            "paper_only": True, **LIVE}


# --- 7. Paper treasury reconciliation -----------------------------------
class PaperTreasury:
    """Cash/collateral/funding/settlement ledger; paper balances only."""

    ACCOUNTS = ("cash", "collateral", "funding", "settlement")

    def __init__(self):
        self.balances = {a: 0.0 for a in self.ACCOUNTS}
        self.entries: List[Dict] = []

    def post(self, account, amount, *, ref) -> Dict:
        if account not in self.ACCOUNTS:
            return {"pass": False, "reason": "unknown_account",
                    "fail_closed": True, **LIVE}
        amount = _num("amount", amount)
        if not isinstance(ref, str) or not ref.strip() \
                or any(e["ref"] == ref for e in self.entries):
            return {"pass": False, "reason": "duplicate_or_missing_ref",
                    "fail_closed": True, **LIVE}
        if self.balances[account] + amount < 0:
            return {"pass": False, "reason": "insufficient_paper_balance",
                    "fail_closed": True, **LIVE}
        self.balances[account] += amount
        self.entries.append({"account": account, "amount": amount,
                             "ref": ref})
        return {"pass": True, "balance": self.balances[account], **LIVE}

    def reconcile(self, expected: Dict) -> Dict:
        if not isinstance(expected, dict):
            raise ValueError("expected must be an object")
        mismatches = {a: {"expected": expected[a], "actual": None}
                      for a in expected if a not in self.ACCOUNTS}
        for account in self.ACCOUNTS:
            exp = _num(f"expected.{account}", expected.get(account, 0.0))
            if abs(exp - self.balances[account]) > 1e-9:
                mismatches[account] = {"expected": exp,
                                       "actual": self.balances[account]}
        return {"pass": not mismatches, "mismatches": mismatches,
                "balances": dict(self.balances), "paper_only": True, **LIVE}


# --- 9. IAM: key rotation + privileged-access review --------------------
def key_rotation_due(keys, *, now, max_age_s) -> Dict:
    _num("now", now, lo=0)
    _num("max_age_s", max_age_s, lo=0, strict_lo=True)
    due, unknown = [], []
    for k in keys or []:
        created = k.get("created_at") if isinstance(k, dict) else None
        if not isinstance(created, (int, float)) \
                or isinstance(created, bool) or not _finite(created) \
                or created < 0 or created > now:
            unknown.append(k.get("id") if isinstance(k, dict) else None)
        elif now - created > max_age_s or k.get("compromised"):
            due.append(k.get("id"))
    return {"rotation_due": due, "unknown_age_fail_closed": unknown,
            "pass": not due and not unknown, **LIVE}


def privileged_access_review(grants, *, now, stale_after_s) -> Dict:
    _num("now", now, lo=0)
    _num("stale_after_s", stale_after_s, lo=0, strict_lo=True)
    stale, unreviewed = [], []
    for g in grants or []:
        if not isinstance(g, dict):
            stale.append(None)
            unreviewed.append(None)
            continue
        if not g.get("privileged"):
            continue
        last = g.get("last_used_at")
        if not isinstance(last, (int, float)) or isinstance(last, bool) \
                or not _finite(last) or last < 0 or last > now \
                or now - last > stale_after_s:
            stale.append(g.get("subject"))
        if not g.get("reviewed_by"):
            unreviewed.append(g.get("subject"))
    return {"stale_privileged": stale, "unreviewed_privileged": unreviewed,
            "pass": not stale and not unreviewed, **LIVE}


# --- 10. Compliance: retention report (no legal determination) ----------
def retention_report(records, *, now, retention_s) -> Dict:
    _num("now", now, lo=0)
    _num("retention_s", retention_s, lo=0, strict_lo=True)
    overdue, missing_ts = [], []
    for r in records or []:
        created = r.get("created_at") if isinstance(r, dict) else None
        if not isinstance(created, (int, float)) \
                or isinstance(created, bool) or not _finite(created) \
                or created < 0 or created > now:
            missing_ts.append(r.get("id") if isinstance(r, dict) else None)
        elif now - created > retention_s \
                and r.get("legal_hold") is not True:
            overdue.append(r.get("id"))
    return {"past_retention": overdue, "missing_timestamp": missing_ts,
            "legal_determination": False,
            "note": "report only; counsel decides disposition", **LIVE}


# --- 12. Deployment: rollout gate + artifact manifest verification ------
def rollout_gate(*, current_pct, error_rate, max_error_rate,
                 signed_artifact: bool) -> Dict:
    current = _num("current_pct", current_pct, lo=0, hi=100)
    err = _num("error_rate", error_rate, lo=0, hi=1)
    cap = _num("max_error_rate", max_error_rate, lo=0, hi=1)
    if signed_artifact is not True:
        return {"action": "hold", "reason": "unsigned_artifact",
                "fail_closed": True, **LIVE}
    if err > cap:
        return {"action": "rollback", "reason": "error_budget_exceeded",
                "to_pct": 0, **LIVE}
    steps = [1, 5, 25, 50, 100]
    nxt = next((s for s in steps if s > current), 100)
    return {"action": "advance" if current < 100 else "complete",
            "to_pct": nxt, **LIVE}


def verify_artifact_manifest(files: Dict[str, bytes], manifest: Dict) -> Dict:
    """SHA-256 manifest check; any mismatch/missing/extra fails closed."""
    if not isinstance(files, dict) or not isinstance(manifest, dict) \
            or not manifest:
        return {"pass": False, "reason": "manifest_required",
                "fail_closed": True, **LIVE}
    bad = []
    for name, digest in manifest.items():
        data = files.get(name)
        if not isinstance(data, (bytes, bytearray)) \
                or not isinstance(digest, str) \
                or hashlib.sha256(bytes(data)).hexdigest() != digest:
            bad.append(name)
    extra = sorted(set(files) - set(manifest))
    return {"pass": not bad and not extra, "mismatched_or_missing": bad,
            "unlisted_files": extra, **LIVE}


# --- Cross-cutting model governance --------------------------------------
def model_governance_gate(*, oos_passed: bool, leakage_checked: bool,
                          drift_psi, independent_approval: bool,
                          max_psi=0.25) -> Dict:
    psi = _num("drift_psi", drift_psi, lo=0)
    blockers = []
    if oos_passed is not True:
        blockers.append("oos_not_passed")
    if leakage_checked is not True:
        blockers.append("leakage_not_checked")
    if psi > _num("max_psi", max_psi, lo=0):
        blockers.append("drift_exceeded")
    if independent_approval is not True:
        blockers.append("independent_approval_missing")
    return {"approved": not blockers, "blockers": blockers,
            "safe_disable": bool(blockers), "fail_closed": bool(blockers),
            **LIVE}
