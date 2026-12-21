"""#413 round-5 institutional primitives: fail-closed, paper-only."""
import pytest

from osiris_api.research_lab import institutional as I

FOLDS = [{"train_start": f"202{i}-01-01", "train_end": f"202{i}-06-01",
          "test_start": f"202{i}-07-01", "test_end": f"202{i}-12-01",
          "oos_return": r, "costs_included": True}
         for i, r in enumerate((0.1, -0.02, 0.05))]


def test_walk_forward_valid_and_lookahead_rejected():
    r = I.walk_forward_evidence(FOLDS)
    assert r["ok"] and r["worst_oos_return"] == -0.02
    assert r["live_trading_authorized"] is False
    bad = [dict(f) for f in FOLDS]; bad[1]["test_start"] = "2021-05-01"
    assert not I.walk_forward_evidence(bad)["ok"]
    nocost = [dict(f, costs_included=False) for f in FOLDS]
    assert not I.walk_forward_evidence(nocost)["ok"]
    assert not I.walk_forward_evidence(FOLDS[:2])["ok"]


def test_model_gate_never_promotes():
    ok = I.model_promotion_gate(dataset_hash="a" * 32, model_version="v2",
                                rollback_version="v1", psi=0.05,
                                leakage_checked=True)
    assert ok["ok"] and ok["promoted"] is False
    assert ok["human_approval_required"] is True
    for kw in ({"psi":0.9}, {"leakage_checked":False},
               {"rollback_version":"v2"}, {"dataset_hash":""}):
        args = {"dataset_hash": "a" * 32, "model_version": "v2",
                    "rollback_version": "v1", "psi": 0.05,
                    "leakage_checked": True}
        args.update(kw)
        assert not I.model_promotion_gate(**args)["ok"]


VENUES = [
    {"name": "live-venue", "mode": "live", "spread_bps": 1, "fee_bps": 0,
     "latency_ms": 1, "available_qty": 999, "quote_age_seconds": 0,
     "max_quote_age_seconds": 5},
    {"name": "sandbox-b", "mode": "sandbox", "spread_bps": 10, "fee_bps": 2,
     "latency_ms": 100, "available_qty": 50, "quote_age_seconds": 1,
     "max_quote_age_seconds": 5},
    {"name": "sandbox-a", "mode": "paper", "spread_bps": 4, "fee_bps": 1,
     "latency_ms": 50, "available_qty": 50, "quote_age_seconds": 1,
     "max_quote_age_seconds": 5},
    {"name": "stale", "mode": "sandbox", "spread_bps": 0, "fee_bps": 0,
     "latency_ms": 0, "available_qty": 50, "quote_age_seconds": 99,
     "max_quote_age_seconds": 5}]


def test_sor_excludes_live_and_stale_never_routes():
    r = I.sor_select_venue(VENUES, side="buy", qty=10,
                           client_order_id="ord-1")
    assert r["ok"] and r["selected"] == "sandbox-a" and r["routed"] is False
    assert {e["reason"] for e in r["excluded"]} == \
        {"not_sandbox_or_paper", "stale_quote"}
    again = I.sor_select_venue(VENUES, side="buy", qty=10,
                               client_order_id="ord-1")
    assert again["idempotency_key"] == r["idempotency_key"]
    assert not I.sor_select_venue(VENUES, side="buy", qty=10_000,
                                  client_order_id="x")["ok"]
    assert not I.sor_select_venue(VENUES, side="hold", qty=1,
                                  client_order_id="x")["ok"]


def test_constrained_allocation_cap_and_stress_budget():
    r = I.constrained_allocation({"A": 0.9, "B": 0.05, "C": 0.05}, cap=0.5)
    assert r["ok"] and r["allocation"]["A"] == pytest.approx(0.5)
    assert sum(r["allocation"].values()) == pytest.approx(1.0)
    assert not I.constrained_allocation({"A": 1, "B": 1}, cap=0.4)["ok"]
    breach = I.constrained_allocation(
        {"A": 1, "B": 1}, cap=0.6, stress_losses={"A": 0.4, "B": 0.4},
        drawdown_budget=0.1)
    assert not breach["ok"] and breach["allocation"] is None
    assert not I.constrained_allocation({"A": float("nan")}, cap=1)["ok"]


def test_book_metrics_and_crossed_rejected():
    r = I.book_snapshot_metrics([[99, 10], [98, 5]], [[101, 30], [102, 5]])
    assert r["ok"] and r["mid"] == 100 and r["microprice"] == 99.5
    assert r["imbalance"] == pytest.approx(-0.5)
    assert not I.book_snapshot_metrics([[101, 1]], [[100, 1]])["ok"]
    assert not I.book_snapshot_metrics([[99, 1], [100, 1]], [[101, 1]])["ok"]
    assert not I.book_snapshot_metrics([], [[101, 1]])["ok"]


def test_event_audit_rights_dedup_lookahead():
    ev = [{"source": "wire", "external_id": "1", "rights": "licensed",
           "published_at": "2026-01-01T00:00:00Z", "content": "x"},
          {"source": "wire", "external_id": "1", "rights": "licensed",
           "published_at": "2026-01-01T00:00:00Z", "content": "x"},
          {"source": "blog", "external_id": "2", "rights": "unknown",
           "published_at": "2026-01-01T00:00:00Z", "content": "y"},
          {"source": "wire", "external_id": "3", "rights": "public",
           "published_at": "2027-01-01T00:00:00Z", "content": "z"}]
    r = I.event_intelligence_audit(ev, signal_time="2026-06-01T00:00:00Z")
    assert len(r["kept"]) == 1 and r["duplicates"] == 1 and not r["ok"]
    assert len(r["violations"]) == 2


def _chain(hashes):
    return [{"seq": i + 1, "hash": h,
             "prev_hash": hashes[i - 1] if i else None}
            for i, h in enumerate(hashes)]


def test_journal_reconcile_consistent_splitbrain_missing():
    a = _chain(["h1", "h2", "h3"])
    assert I.journal_reconcile(a, _chain(["h1", "h2", "h3"]))["consistent"]
    sb = I.journal_reconcile(a, _chain(["h1", "XX", "h3"]))
    assert sb["verdict"] == "split_brain" and sb["split_brain_seqs"] == [2]
    miss = I.journal_reconcile(a, _chain(["h1", "h2"]))
    assert miss["missing_remote"] == [3] and not miss["ok"]
    broken = _chain(["h1", "h2"]); broken[1]["prev_hash"] = "nope"
    assert not I.journal_reconcile(broken, a)["ok"]


def test_dr_assessment_unknown_not_pass():
    r = I.dr_drill_assessment(incident_at="2026-01-02T00:00:00Z",
                              last_good_backup_at="2026-01-01T00:00:00Z",
                              restored_at="2026-01-02T01:00:00Z",
                              rto_target_seconds=7200,
                              rpo_target_seconds=90000)
    assert r["ok"] and r["rto_seconds"] == 3600 and r["rpo_seconds"] == 86400
    miss = I.dr_drill_assessment(incident_at=None,
                                 last_good_backup_at=None, restored_at=None,
                                 rto_target_seconds=1, rpo_target_seconds=1)
    assert miss["verdict"] == "unknown" and not miss["ok"]


def test_key_rotation_and_feed_freshness():
    r = I.key_rotation_status(
        [{"key_id": "k1", "created_at": "2026-01-01", "status": "active"},
         {"key_id": "k2", "created_at": None, "status": "active"},
         {"key_id": "k3", "created_at": "2020-01-01", "status": "revoked"}],
        now="2026-04-01", max_age_days=30)
    assert not r["ok"] and len(r["violations"]) == 2
    f = I.feed_freshness_alerts(
        [{"name": "a", "last_seen_at": "2026-01-01T00:00:00Z",
          "max_age_seconds": 3599},
         {"name": "b", "last_seen_at": None, "max_age_seconds": 60},
         {"name": "c", "last_seen_at": "2026-01-01T00:59:00Z",
          "max_age_seconds": 3600}], now="2026-01-01T01:00:00Z")
    assert f["fresh"] == ["c"] and len(f["alerts"]) == 2 and not f["ok"]
