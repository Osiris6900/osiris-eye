"""#413 institutional-hardening primitives (round 5 re-audit).

Pure, deterministic, fail-closed functions over caller-supplied synthetic /
recorded inputs.  Nothing here contacts a venue, vendor, host or reviewer,
places an order, or certifies production readiness: each function either
computes a checkable quantity or refuses (``ok=False`` / ``unknown``) when
evidence is missing or malformed.  Paper-only throughout;
``live_trading_authorized`` is always False.  External remainders (licensed
data, sandbox credentials, second host, independent review/signoff) are
documented in docs/workstreams/EPIC_413_R5.md and cannot be satisfied here.
"""
import hashlib
import json
import math
from datetime import UTC, datetime

def _finite(value) -> bool:
    """math.isfinite that never crashes: a huge int (e.g. 10**400 from
    JSON) is invalid evidence/input, not an OverflowError traceback."""
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False



_PAPER = {"live_execution": False, "live_trading_authorized": False,
          "paper_only": True}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and _finite(v)


def _ts(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, str):
        try:
            d = datetime.fromisoformat(v)
        except ValueError:
            return None
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    return None


def _out(ok, **kw):
    return {"ok": ok, **kw, **_PAPER}


# 1. Historical backtesting: walk-forward OOS evidence validation ---------
def walk_forward_evidence(folds, *, min_folds=3, require_costs=True):
    """Validate folds [{train_start,train_end,test_start,test_end,
    oos_return,costs_included}]: train strictly before test (embargo gap
    allowed, overlap/lookahead not), test windows non-overlapping and
    chronological, costs included.  Missing/malformed => not evidence."""
    if not isinstance(folds, (list, tuple)) or len(folds) < min_folds \
            or min_folds < 1:
        return _out(False, verdict="insufficient_folds", folds=0,
                    violations=["insufficient_folds"])
    violations, parsed, prev_test_end = [], [], None
    for i, f in enumerate(folds):
        if not isinstance(f, dict):
            violations.append(f"fold{i}:malformed"); continue
        ts = [_ts(f.get(k)) for k in
              ("train_start", "train_end", "test_start", "test_end")]
        if any(t is None for t in ts) or not _num(f.get("oos_return")):
            violations.append(f"fold{i}:missing_fields"); continue
        tr_s, tr_e, te_s, te_e = ts
        if not tr_s < tr_e <= te_s < te_e:
            violations.append(f"fold{i}:window_order_or_overlap")
        if prev_test_end is not None and te_s < prev_test_end:
            violations.append(f"fold{i}:test_windows_overlap")
        prev_test_end = max(prev_test_end or te_e, te_e)
        if require_costs and f.get("costs_included") is not True:
            violations.append(f"fold{i}:costs_not_included")
        parsed.append(f["oos_return"])
    ok = not violations and len(parsed) == len(folds)
    return _out(ok, verdict="oos_evidence_valid" if ok else "invalid",
                folds=len(folds),
                mean_oos_return=(sum(parsed) / len(parsed)) if ok else None,
                worst_oos_return=min(parsed) if ok else None,
                violations=violations)


# 2. Model lifecycle: promotion gate (never auto-promotes) ----------------
def model_promotion_gate(*, dataset_hash, model_version, rollback_version,
                         psi, leakage_checked, max_psi=0.2):
    """Eligibility for *human* review only.  Requires lineage hash, drift
    within bound, explicit leakage check, and a distinct rollback version.
    Even when eligible, ``promoted`` stays False: independent signoff is an
    external human action this code cannot perform or fabricate."""
    v = []
    if not isinstance(dataset_hash, str) or len(dataset_hash) < 16:
        v.append("missing_dataset_lineage")
    if not model_version or not rollback_version \
            or model_version == rollback_version:
        v.append("no_distinct_rollback_version")
    if not _num(psi) or psi < 0 or not _num(max_psi) or max_psi <= 0:
        v.append("drift_unknown")
    elif psi > max_psi:
        v.append("drift_exceeds_bound")
    if leakage_checked is not True:
        v.append("leakage_not_checked")
    return _out(not v, verdict="eligible_for_human_review" if not v
                else "blocked", promoted=False,
                human_approval_required=True, violations=v)


# 3. Smart order routing: sandbox venue selection, no live routing -------
def sor_select_venue(venues, *, side, qty, client_order_id):
    """Rank sandbox/paper venues by all-in cost bps = half-spread + fee +
    latency penalty (0.01 bps/ms, stated assumption).  Live venues, stale
    quotes and insufficient displayed qty are excluded, never routed to.
    Returns a deterministic idempotency key; ``routed`` is always False."""
    if side not in ("buy", "sell") or not _num(qty) or qty <= 0 \
            or not isinstance(client_order_id, str) \
            or not client_order_id.strip() \
            or not isinstance(venues, (list, tuple)) or not venues:
        return _out(False, verdict="invalid_request", routed=False,
                    selected=None, excluded=[])
    ranked, excluded = [], []
    for vn in venues:
        if not isinstance(vn, dict) or not vn.get("name"):
            excluded.append({"venue": None, "reason": "malformed"}); continue
        name = vn["name"]
        if vn.get("mode") not in ("sandbox", "paper"):
            excluded.append({"venue": name, "reason": "not_sandbox_or_paper"})
            continue
        vals = [vn.get(k) for k in
                ("spread_bps", "fee_bps", "latency_ms", "available_qty",
                 "quote_age_seconds", "max_quote_age_seconds")]
        if not all(_num(x) and x >= 0 for x in vals):
            excluded.append({"venue": name, "reason": "missing_quote_fields"})
            continue
        spread, fee, lat, avail, age, max_age = vals
        if age > max_age:
            excluded.append({"venue": name, "reason": "stale_quote"}); continue
        if avail < qty:
            excluded.append({"venue": name, "reason": "insufficient_qty"})
            continue
        ranked.append({"venue": name,
                       "cost_bps": spread / 2.0 + fee + 0.01 * lat})
    if not ranked:
        return _out(False, verdict="no_eligible_venue", routed=False,
                    selected=None, excluded=excluded)
    ranked.sort(key=lambda r: (r["cost_bps"], r["venue"]))
    best = ranked[0]
    key = hashlib.sha256(json.dumps(
        [client_order_id, best["venue"], side, qty],
        separators=(",", ":")).encode()).hexdigest()
    return _out(True, verdict="venue_selected_not_routed", routed=False,
                selected=best["venue"], cost_bps=best["cost_bps"],
                ranking=ranked, excluded=excluded, idempotency_key=key)


# 4. Portfolio optimization: capped allocation + stress/drawdown budget --
def constrained_allocation(weights, *, cap, stress_losses=None,
                           drawdown_budget=None):
    """Project non-negative target weights onto {sum=1, each<=cap} by
    iterative capping/redistribution.  Infeasible cap (cap*n<1) or a stress
    loss above the drawdown budget fails closed with no allocation."""
    if not isinstance(weights, dict) or not weights \
            or not all(isinstance(k, str) and k for k in weights) \
            or not all(_num(v) and v >= 0 for v in weights.values()) \
            or sum(weights.values()) <= 0 or not _num(cap) \
            or not 0 < cap <= 1 or cap * len(weights) < 1 - 1e-12:
        return _out(False, verdict="infeasible", allocation=None)
    alloc = {k: v / sum(weights.values()) for k, v in weights.items()}
    for _ in range(len(alloc) + 1):
        over = {k: v - cap for k, v in alloc.items() if v > cap + 1e-12}
        if not over:
            break
        excess = sum(over.values())
        for k in over:
            alloc[k] = cap
        free = [k for k in alloc if alloc[k] < cap - 1e-12]
        base = sum(alloc[k] for k in free)
        if not free or base <= 0:
            return _out(False, verdict="infeasible", allocation=None)
        for k in free:
            alloc[k] += excess * alloc[k] / base
    stress = None
    if stress_losses is not None or drawdown_budget is not None:
        if not isinstance(stress_losses, dict) \
                or set(stress_losses) != set(weights) \
                or not all(_num(v) and v >= 0
                           for v in stress_losses.values()) \
                or not _num(drawdown_budget) or drawdown_budget < 0:
            return _out(False, verdict="stress_inputs_invalid",
                        allocation=None)
        stress = sum(alloc[k] * stress_losses[k] for k in alloc)
        if stress > drawdown_budget + 1e-12:
            return _out(False, verdict="drawdown_budget_breached",
                        allocation=None, stress_loss=stress)
    return _out(True, verdict="allocated", allocation=alloc,
                stress_loss=stress,
                max_weight=max(alloc.values()))


# 5. Market microstructure: order-book snapshot metrics -------------------
def book_snapshot_metrics(bids, asks):
    """bids/asks: [[price, qty], ...] best-first.  Crossed, unsorted,
    non-positive or empty books are rejected rather than summarised."""
    def parse(side, descending):
        if not isinstance(side, (list, tuple)) or not side:
            return None
        out = []
        for lvl in side:
            if not isinstance(lvl, (list, tuple)) or len(lvl) != 2 \
                    or not all(_num(x) and x > 0 for x in lvl):
                return None
            out.append((float(lvl[0]), float(lvl[1])))
        prices = [p for p, _ in out]
        if prices != sorted(prices, reverse=descending) \
                or len(set(prices)) != len(prices):
            return None
        return out
    b, a = parse(bids, True), parse(asks, False)
    if b is None or a is None or b[0][0] >= a[0][0]:
        return _out(False, verdict="invalid_or_crossed_book")
    mid = (b[0][0] + a[0][0]) / 2.0
    bq, aq = b[0][1], a[0][1]
    return _out(True, verdict="ok", mid=mid, spread=a[0][0] - b[0][0],
                spread_bps=(a[0][0] - b[0][0]) / mid * 1e4,
                microprice=(a[0][0] * bq + b[0][0] * aq) / (bq + aq),
                imbalance=(bq - aq) / (bq + aq),
                bid_depth=sum(q for _, q in b),
                ask_depth=sum(q for _, q in a))


# 6. News/event intelligence: rights, provenance, dedup, lookahead -------
def event_intelligence_audit(events, *, signal_time):
    """Keep only events with licensed/public rights, full provenance
    (source, external_id, published_at) and published_at <= signal_time.
    Duplicates (same source+id, or same content hash) are dropped, counted,
    and never double-counted as independent evidence."""
    st = _ts(signal_time)
    if st is None or not isinstance(events, (list, tuple)):
        return _out(False, verdict="invalid_input", kept=[],
                    duplicates=0, violations=["invalid_input"])
    kept, seen_ids, seen_hashes, dups, violations = [], set(), set(), 0, []
    for i, e in enumerate(events):
        if not isinstance(e, dict) or not e.get("source") \
                or not e.get("external_id") \
                or _ts(e.get("published_at")) is None:
            violations.append(f"event{i}:missing_provenance"); continue
        if e.get("rights") not in ("licensed", "public"):
            violations.append(f"event{i}:rights_not_established"); continue
        if _ts(e["published_at"]) > st:
            violations.append(f"event{i}:published_after_signal"); continue
        content_hash = hashlib.sha256(json.dumps(
            e.get("content", ""), sort_keys=True,
            default=str).encode()).hexdigest()
        ident = (e["source"], e["external_id"])
        if ident in seen_ids or content_hash in seen_hashes:
            dups += 1; continue
        seen_ids.add(ident); seen_hashes.add(content_hash)
        kept.append({"source": e["source"], "external_id": e["external_id"],
                     "published_at": e["published_at"],
                     "content_hash": content_hash})
    return _out(not violations, verdict="audited" if not violations
                else "violations_found", kept=kept, duplicates=dups,
                violations=violations)


# 7. Distributed storage: journal chain verify + peer reconciliation -----
def journal_reconcile(local, remote):
    """Entries [{seq, hash, prev_hash}].  Verifies each chain links
    (prev_hash == previous hash, seq consecutive from first), then reports
    common prefix, missing seqs per side, and split-brain (same seq,
    different hash).  Consistency is reported, never assumed or repaired."""
    def index(entries):
        if not isinstance(entries, (list, tuple)):
            return None
        by_seq, prev = {}, None
        for e in entries:
            if not isinstance(e, dict) or not isinstance(e.get("seq"), int) \
                    or isinstance(e.get("seq"), bool) \
                    or not isinstance(e.get("hash"), str) or not e["hash"] \
                    or e["seq"] in by_seq:
                return None
            if prev is not None and (e["seq"] != prev["seq"] + 1
                                     or e.get("prev_hash") != prev["hash"]):
                return None
            by_seq[e["seq"]] = e["hash"]; prev = e
        return by_seq
    lo, re_ = index(local), index(remote)
    if lo is None or re_ is None:
        return _out(False, verdict="invalid_or_broken_chain",
                    consistent=False)
    shared = sorted(set(lo) & set(re_))
    split = [s for s in shared if lo[s] != re_[s]]
    common = 0
    for s in shared:
        if lo[s] != re_[s]:
            break
        common = s
    consistent = not split and set(lo) == set(re_)
    return _out(consistent,
                verdict="consistent" if consistent else
                ("split_brain" if split else "diverged_missing_entries"),
                consistent=consistent, common_prefix_through=common or None,
                split_brain_seqs=split,
                missing_local=sorted(set(re_) - set(lo)),
                missing_remote=sorted(set(lo) - set(re_)))


# 8. DR/HA: measure a drill that actually happened (never fabricate one) -
def dr_drill_assessment(*, incident_at, last_good_backup_at, restored_at,
                        rto_target_seconds, rpo_target_seconds):
    """RTO = restored-incident, RPO = incident-last_good_backup.  Any
    missing/out-of-order timestamp yields verdict unknown, not a pass."""
    inc, bak, res = _ts(incident_at), _ts(last_good_backup_at), \
        _ts(restored_at)
    if None in (inc, bak, res) or not _num(rto_target_seconds) \
            or not _num(rpo_target_seconds) \
            or rto_target_seconds < 0 or rpo_target_seconds < 0 \
            or not bak <= inc <= res:
        return _out(False, verdict="unknown", rto_seconds=None,
                    rpo_seconds=None,
                    reason="missing_or_out_of_order_timestamps")
    rto, rpo = (res - inc).total_seconds(), (inc - bak).total_seconds()
    ok = rto <= rto_target_seconds and rpo <= rpo_target_seconds
    return _out(ok, verdict="targets_met" if ok else "targets_missed",
                rto_seconds=rto, rpo_seconds=rpo)


# 9. Security: key-rotation / secret-hygiene status -----------------------
def key_rotation_status(keys, *, now, max_age_days):
    """keys [{key_id, created_at, status}].  Active keys past max age,
    undated active keys, and revoked-but-presented-as-active states are
    violations.  Reports status only; rotation itself is an owner action."""
    n = _ts(now)
    if n is None or not _num(max_age_days) or max_age_days <= 0 \
            or not isinstance(keys, (list, tuple)) or not keys:
        return _out(False, verdict="unknown", violations=["invalid_input"])
    violations, ages = [], {}
    for k in keys:
        if not isinstance(k, dict) or not k.get("key_id") \
                or k.get("status") not in ("active", "revoked", "retired"):
            violations.append("malformed_key"); continue
        if k["status"] != "active":
            continue
        created = _ts(k.get("created_at"))
        if created is None or created > n:
            violations.append(f"{k['key_id']}:undated_or_future_key")
            continue
        age_days = (n - created).total_seconds() / 86400.0
        ages[k["key_id"]] = age_days
        if age_days > max_age_days:
            violations.append(f"{k['key_id']}:rotation_overdue")
    return _out(not violations,
                verdict="rotation_current" if not violations
                else "rotation_action_required",
                ages_days=ages, violations=violations)


# 10. Observability: feed-freshness / staleness alerts --------------------
def feed_freshness_alerts(feeds, *, now):
    """feeds [{name, last_seen_at, max_age_seconds}].  Missing/future
    timestamps alert as unknown-age; unknown is never reported fresh."""
    n = _ts(now)
    if n is None or not isinstance(feeds, (list, tuple)) or not feeds:
        return _out(False, verdict="unknown", alerts=["invalid_input"],
                    fresh=[])
    alerts, fresh, seen = [], [], set()
    for f in feeds:
        if not isinstance(f, dict) or not f.get("name") \
                or f["name"] in seen \
                or not _num(f.get("max_age_seconds")) \
                or f["max_age_seconds"] < 0:
            alerts.append(f"{f.get('name') if isinstance(f, dict) else None}"
                          ":malformed_or_duplicate"); continue
        seen.add(f["name"])
        seen_at = _ts(f.get("last_seen_at"))
        if seen_at is None or seen_at > n:
            alerts.append(f"{f['name']}:unknown_age")
        elif (n - seen_at).total_seconds() > f["max_age_seconds"]:
            alerts.append(f"{f['name']}:stale")
        else:
            fresh.append(f["name"])
    return _out(not alerts, verdict="all_fresh" if not alerts else "alert",
                alerts=alerts, fresh=fresh)
