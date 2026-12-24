"""#412 six-track acceptance evaluator: never over-claims close-ready."""
import copy
import hashlib

import pytest

from osiris_api.research_lab.epic412 import TRACKS, evaluate_epic_412

D = lambda c: hashlib.sha256(str(c).encode()).hexdigest()  # noqa: E731


def full_evidence():
    base = {"live_trading_authorized": False, "age_seconds": 60,
            "source": "external_attestation"}
    checks = {
        "ai_signal": {"feature_ts": 100, "decision_ts": 100,
                      "oos_evaluated": True},
        "independent_risk": {"position_limits_enforced": True,
                             "stale_feed_rejected": True,
                             "kill_switch_tested": True,
                             "idempotency_tested": True,
                             "audit_trail_present": True},
        "paper_e2e": {"ordered_qty": 10, "filled_qty": 4,
                      "ledger_pnl": -1.5, "dashboard_pnl": -1.5,
                      "failure_injection_tested": True},
        "licensed_feeds": {"entitlement_verified": True,
                           "deny_on_missing_rights_tested": True},
        "p2p_network": {"independent_hosts": 2, "nat_relay_tested": True,
                        "outage_recovery_tested": True,
                        "authenticated_telemetry": True},
        "operator_dashboard": {"api_backed": True,
                               "unknown_state_explicit": True,
                               "synthetic_presented_as_live": False},
    }
    return {t: {**base, "artifact_sha256": D(str(i + 1)),
                "checks": checks[t]} for i, t in enumerate(TRACKS)}


def test_complete_external_evidence_is_close_ready():
    r = evaluate_epic_412(full_evidence())
    assert r["close_ready"] is True and r["blockers"] == []
    assert r["evidenced_tracks"] == 6 and r["live_trading_authorized"] is False


def test_empty_evidence_blocks_every_track():
    r = evaluate_epic_412({})
    assert r["close_ready"] is False and r["evidenced_tracks"] == 0
    assert all(v["status"] == "blocked" for v in r["tracks"].values())


def test_local_evidence_cannot_satisfy_external_gates():
    ev = full_evidence()
    for t in TRACKS:
        ev[t]["source"] = "local"
    r = evaluate_epic_412(ev)
    assert r["close_ready"] is False
    assert all("external_acceptance_not_attested" in v["blockers"]
               for v in r["tracks"].values())


def test_reused_digest_across_tracks_rejected():
    ev = full_evidence()
    ev["p2p_network"]["artifact_sha256"] = ev["ai_signal"]["artifact_sha256"]
    r = evaluate_epic_412(ev)
    assert r["close_ready"] is False
    assert "artifact_digest_reused_across_tracks" in \
        r["tracks"]["ai_signal"]["blockers"]


def test_lookahead_and_unreconciled_pnl_block():
    ev = full_evidence()
    ev["ai_signal"]["checks"]["feature_ts"] = 101
    ev["paper_e2e"]["checks"]["dashboard_pnl"] = 0.0
    r = evaluate_epic_412(ev)
    assert "point_in_time_violation_or_undated" in \
        r["tracks"]["ai_signal"]["blockers"]
    assert "ledger_dashboard_pnl_not_reconciled" in \
        r["tracks"]["paper_e2e"]["blockers"]


def test_single_host_p2p_and_synthetic_dashboard_block():
    ev = full_evidence()
    ev["p2p_network"]["checks"]["independent_hosts"] = 1
    ev["operator_dashboard"]["checks"]["synthetic_presented_as_live"] = True
    r = evaluate_epic_412(ev)
    assert r["close_ready"] is False
    assert "fewer_than_two_independent_hosts" in \
        r["tracks"]["p2p_network"]["blockers"]


def test_live_claim_stale_and_extra_track_poison():
    ev = full_evidence()
    ev["independent_risk"]["live_trading_authorized"] = True
    ev["licensed_feeds"]["age_seconds"] = 10 ** 9
    ev["bogus"] = {}
    r = evaluate_epic_412(ev)
    assert r["close_ready"] is False
    assert any(b.startswith("unrecognised_tracks") for b in r["blockers"])


def test_fingerprint_binds_evidence_and_bad_max_age_raises():
    a, b = full_evidence(), copy.deepcopy(full_evidence())
    b["ai_signal"]["age_seconds"] = 61
    assert evaluate_epic_412(a)["evidence_fingerprint_sha256"] != \
        evaluate_epic_412(b)["evidence_fingerprint_sha256"]
    with pytest.raises(ValueError):
        evaluate_epic_412(a, max_age_seconds=0)
