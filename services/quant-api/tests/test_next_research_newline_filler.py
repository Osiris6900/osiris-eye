"""Next-gaps slice B regressions (paper-only).

Trailing-newline regex laundering: anchored patterns used with
``Pattern.match`` accept ``"v1\\n"`` because ``$`` matches before a final
newline, so a newline-bearing version/identifier/tenant/digest passed
validators whose contract is whitespace/control-free. Filler digests
carried epic412 to ``close_ready``, and a huge int crashed its evidence
fingerprint instead of returning a blocked verdict.
"""
import hashlib

import pytest

from osiris_api.research_lab import epic412, lifecycle, tenancy
from osiris_api.research_lab.strategy_registry import _is_digest


def _d(label):
    return hashlib.sha256(label.encode()).hexdigest()


def test_pinned_version_and_identifier_reject_trailing_newline():
    assert lifecycle.is_pinned_version("v1.2.3")
    assert not lifecycle.is_pinned_version("v1\n")
    assert not lifecycle.is_pinned_version("v1.2.3\n")
    assert lifecycle.is_valid_identifier("alice")
    assert not lifecycle.is_valid_identifier("alice\n")


def test_tenant_and_scoped_key_reject_trailing_newline():
    guard = tenancy.TenantGuard()
    assert guard.register("tenant1\n", {"cpu": 1})["pass"] is False
    assert guard.register("tenant1", {"cpu": 1})["pass"] is True
    with pytest.raises(ValueError):
        guard.scoped_key("tenant1", "a/b\n")
    assert guard.parse_scoped_key("tenant1", "tenant1:a/b\n")["allowed"] \
        is False


def test_strategy_digest_rejects_trailing_newline():
    assert _is_digest(_d("artifact"))
    assert not _is_digest(_d("artifact") + "\n")
    assert not _is_digest("0" * 64)


_CHECKS = {
    "ai_signal": {"feature_ts": 1, "decision_ts": 2,
                  "oos_evaluated": True},
    "independent_risk": {k: True for k in (
        "position_limits_enforced", "stale_feed_rejected",
        "kill_switch_tested", "idempotency_tested",
        "audit_trail_present")},
    "paper_e2e": {"filled_qty": 1, "ordered_qty": 1, "ledger_pnl": 1,
                  "dashboard_pnl": 1, "failure_injection_tested": True},
    "licensed_feeds": {"entitlement_verified": True,
                       "deny_on_missing_rights_tested": True},
    "p2p_network": {"independent_hosts": 2, "nat_relay_tested": True,
                    "outage_recovery_tested": True,
                    "authenticated_telemetry": True},
    "operator_dashboard": {"api_backed": True,
                           "unknown_state_explicit": True,
                           "synthetic_presented_as_live": False},
}


def _evidence():
    return {track: {"live_trading_authorized": False, "age_seconds": 10,
                    "source": "external_attestation",
                    "artifact_sha256": _d(track),
                    "checks": dict(_CHECKS[track])}
            for track in epic412.TRACKS}


def test_epic412_valid_evidence_still_close_ready():
    result = epic412.evaluate_epic_412(_evidence())
    assert result["close_ready"] is True
    assert result["live_trading_authorized"] is False


def test_epic412_filler_digests_never_close_ready():
    evidence = _evidence()
    for i, track in enumerate(epic412.TRACKS):
        evidence[track]["artifact_sha256"] = chr(97 + i) * 64
    result = epic412.evaluate_epic_412(evidence)
    assert result["close_ready"] is False
    assert result["evidenced_tracks"] == 0
    evidence = _evidence()
    evidence["ai_signal"]["artifact_sha256"] = "ab" * 32
    assert epic412.evaluate_epic_412(evidence)["close_ready"] is False


def test_epic412_newline_digest_cannot_bypass_reuse_check():
    evidence = _evidence()
    evidence["ai_signal"]["artifact_sha256"] = _d("shared")
    evidence["paper_e2e"]["artifact_sha256"] = _d("shared") + "\n"
    result = epic412.evaluate_epic_412(evidence)
    assert result["close_ready"] is False
    assert any("artifact_digest" in blocker
               for blocker in result["blockers"])


def test_epic412_huge_int_returns_blocked_verdict_not_crash():
    evidence = _evidence()
    evidence["ai_signal"]["checks"]["feature_ts"] = 10 ** 5000
    result = epic412.evaluate_epic_412(evidence)
    assert result["close_ready"] is False
    assert result["evidence_fingerprint_sha256"]
