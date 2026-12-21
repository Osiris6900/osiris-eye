"""#414 round-5 platform slices: paper-only, fail-closed."""
import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from osiris_api.research_lab import platform414 as p  # noqa: E402


def test_sandbox_capabilities_and_replay_gap_fail_closed():
    s = p.SandboxSession("sandbox-venue")
    assert s.capability("live_orders")["allowed"] is False
    assert s.capability("withdrawals")["allowed"] is False
    assert s.apply_message(1)["pass"] is False  # not connected
    s.connect(snapshot_seq=10)
    assert s.apply_message(11)["pass"] is True
    dup = s.apply_message(11)
    assert dup["pass"] is False and dup["reason"] == "duplicate_seq"
    assert s.apply_message(12)["reason"] == "not_connected"  # resync state
    s.connect(snapshot_seq=20)
    gap = s.apply_message(25)
    assert gap["reason"] == "seq_gap_requires_resync"
    assert gap["live_trading_authorized"] is False


def test_futures_margin_and_expiry():
    m = p.futures_margin(2, 100, 10, 0.1, 0.05, equity=150)
    assert m["notional"] == 2000 and m["initial_margin"] == 200
    assert m["may_open"] is False and m["margin_call"] is False
    assert p.futures_margin(2, 100, 10, 0.1, 0.05, 50)["margin_call"] is True
    with pytest.raises(ValueError):
        p.futures_margin(1, 100, 1, 0.05, 0.1, 999)  # maint > initial
    assert p.expiry_settlement(2, 100, 110, 10, expired=False)["pass"] is False
    assert p.expiry_settlement(2, 100, 110, 10, expired=True)["pnl"] == 200
    assert p.expiry_settlement(-2, 100, 110, 10, expired=True)["pnl"] == -200


def test_arbitrage_sync_fees_fx_depth():
    buy = {"price": 100, "ts": 10.0, "depth": 5}
    sell = {"price": 103, "ts": 10.5, "depth": 5}
    r = p.arbitrage_research(buy, sell, fee_bps=10, qty=2)
    assert r["pass"] is True and r["executable_claim"] is False
    assert p.arbitrage_research(buy, {**sell, "ts": 20})["reason"] == \
        "quotes_not_synchronized"
    assert p.arbitrage_research(buy, {**sell, "depth": 1},
                                qty=2)["reason"] == \
        "insufficient_executable_depth"
    # fees can erase the edge
    assert p.arbitrage_research(buy, sell, fee_bps=500)["pass"] is False


def test_alt_data_entitlement_and_pit():
    rec = {"source": "vendor-a", "provenance": "licence-1",
           "event_at": 100, "available_at": 110}
    assert p.alt_data_admit(rec, entitled_sources=["vendor-a"],
                            as_of=120)["pass"] is True
    assert p.alt_data_admit(rec, entitled_sources=[],
                            as_of=120)["reason"] == "source_not_entitled"
    assert p.alt_data_admit(rec, entitled_sources=["vendor-a"],
                            as_of=105)["reason"] == \
        "not_available_point_in_time"
    assert p.alt_data_admit({**rec, "provenance": None},
                            entitled_sources=["vendor-a"],
                            as_of=120)["reason"] == "provenance_missing"


def test_regime_labels_and_causal_oos():
    assert p.regime_label([0.001,-0.001]*5)["label"] == "ranging"
    assert p.regime_label([0.004] * 10)["label"] == "trending"
    assert p.regime_label([0.03, -0.03] * 5)["label"] == "volatile"
    assert p.regime_label([0.09, -0.09] * 5)["label"] == "crisis"
    calm = [0.001, -0.001] * 30
    oos = p.regime_oos(calm, window=10)
    assert oos["causal"] is True and oos["n"] == 50
    assert oos["stress_accuracy"] == 1.0
    with pytest.raises(ValueError):
        p.regime_label([0.01, float("nan")] * 5)


def test_execution_queue_partial_impact_cancel():
    book = [{"price": 100, "qty": 3}, {"price": 101, "qty": 10}]
    r = p.simulate_execution("buy", 5, 101, book=book, queue_ahead=2)
    assert r["filled"] == 5 and r["partial"] is False
    assert r["avg_price"] == pytest.approx((1 * 100 + 4 * 101) / 5)
    thin = p.simulate_execution("buy", 50, 100, book=book)
    assert thin["filled"] == 3 and thin["partial"] is True
    assert p.simulate_execution("buy", 5, 101, book=book,
                                cancel_before_fill=True)["cancelled"] is True
    impacted = p.simulate_execution("buy", 3, 100, book=book,
                                    impact_bps_per_unit=100)
    assert impacted["avg_price"] > 100


def test_treasury_reconciliation_and_idempotency():
    t = p.PaperTreasury()
    assert t.post("cash", 1000, ref="a1")["pass"] is True
    assert t.post("cash", 1000, ref="a1")["pass"] is False  # duplicate ref
    assert t.post("vault", 5, ref="a2")["pass"] is False
    t.post("collateral", 200, ref="a3")
    ok = t.reconcile({"cash": 1000, "collateral": 200})
    assert ok["pass"] is True and ok["paper_only"] is True
    bad = t.reconcile({"cash": 999, "collateral": 200})
    assert bad["pass"] is False and "cash" in bad["mismatches"]


def test_iam_rotation_and_privileged_review():
    keys = [{"id": "k1", "created_at": 0}, {"id": "k2", "created_at": 990},
            {"id": "k3"}]
    r = p.key_rotation_due(keys, now=1000, max_age_s=500)
    assert r["rotation_due"] == ["k1"]
    assert r["unknown_age_fail_closed"] == ["k3"] and r["pass"] is False
    grants = [{"subject": "alice", "privileged": True,
               "last_used_at": 0, "reviewed_by": None},
              {"subject": "bob", "privileged": False, "last_used_at": 0}]
    rev = p.privileged_access_review(grants, now=1000, stale_after_s=100)
    assert rev["stale_privileged"] == ["alice"]
    assert rev["unreviewed_privileged"] == ["alice"]


def test_retention_report_only():
    recs = [{"id": "r1", "created_at": 0},
            {"id": "r2", "created_at": 0, "legal_hold": True},
            {"id": "r3"}]
    r = p.retention_report(recs, now=10000, retention_s=100)
    assert r["past_retention"] == ["r1"]
    assert r["missing_timestamp"] == ["r3"]
    assert r["legal_determination"] is False


def test_rollout_and_manifest():
    assert p.rollout_gate(current_pct=5, error_rate=0.5,
                          max_error_rate=0.01,
                          signed_artifact=True)["action"] == "rollback"
    assert p.rollout_gate(current_pct=5, error_rate=0,
                          max_error_rate=0.01,
                          signed_artifact=False)["action"] == "hold"
    assert p.rollout_gate(current_pct=5, error_rate=0,
                          max_error_rate=0.01,
                          signed_artifact=True)["to_pct"] == 25
    files = {"a.py": b"x", "b.py": b"y"}
    manifest = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    assert p.verify_artifact_manifest(files, manifest)["pass"] is True
    assert p.verify_artifact_manifest({"a.py": b"tampered", "b.py": b"y"},
                                      manifest)["pass"] is False
    assert p.verify_artifact_manifest({**files, "c.py": b"z"},
                                      manifest)["pass"] is False


def test_model_governance_gate():
    ok = p.model_governance_gate(oos_passed=True, leakage_checked=True,
                                 drift_psi=0.1, independent_approval=True)
    assert ok["approved"] is True and ok["safe_disable"] is False
    bad = p.model_governance_gate(oos_passed=True, leakage_checked=True,
                                  drift_psi=0.1, independent_approval=False)
    assert bad["approved"] is False
    assert bad["blockers"] == ["independent_approval_missing"]
    assert bad["live_trading_authorized"] is False
