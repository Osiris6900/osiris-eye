"""Sys70 team-A deepening: systems 2 / 19 / 24 / 67 (paper-only).

Regression tests for real gaps found auditing the slice-C primitives:
calibration without discrimination, BH under arbitrary dependence,
coverage hiding missingness / IC without significance, and alert
dedup swallowing a recurrence after acknowledgement.  No system is
promoted; all four remain partial in the 70-system registry.
"""
import math

import pytest

from osiris_api.research_lab import (
    alert_policy,
    alt_data_evaluation,
    discovery_multiple_testing,
    signal_calibration,
)


# --- System 2: discrimination + Murphy decomposition ------------------

def test_constant_base_rate_forecast_is_calibrated_but_no_skill():
    # ECE is 0 (forecast == observed frequency) yet the signal
    # resolves nothing: the old verdict called this calibrated.
    out = signal_calibration.evaluate_calibration(
        [0.5] * 40, [1] * 20 + [0] * 20)
    assert out["expected_calibration_error"] == 0.0
    assert out["brier_skill_score"] == pytest.approx(0.0)
    assert out["discrimination_auc"] == pytest.approx(0.5)
    assert out["brier_resolution"] == pytest.approx(0.0)
    assert out["verdict"] == "calibrated_but_no_skill"
    assert out["validated_edge"] is False
    assert out["live_trading_authorized"] is False


def test_single_outcome_class_is_not_calibrated_evidence():
    out = signal_calibration.evaluate_calibration([0.99] * 40, [1] * 40)
    assert out["brier_skill_score"] is None
    assert out["discrimination_auc"] is None
    assert out["verdict"] == "calibrated_single_outcome_class"


def test_auc_and_murphy_identity_known_values():
    # Two calibrated groups: p=0.2 with 4/20 positive, p=0.8 with
    # 16/20 positive.  AUC by hand: 320/400 winning/tied pairs.
    probs = [0.2] * 20 + [0.8] * 20
    outs = [1] * 4 + [0] * 16 + [1] * 16 + [0] * 4
    out = signal_calibration.evaluate_calibration(probs, outs)
    assert out["discrimination_auc"] == pytest.approx(0.8)
    assert out["expected_calibration_error"] == pytest.approx(0.0)
    # Murphy identity: brier == reliability - resolution + uncertainty.
    assert out["brier_score"] == pytest.approx(
        out["brier_reliability"] - out["brier_resolution"]
        + out["brier_uncertainty"])
    assert out["brier_uncertainty"] == pytest.approx(0.25)
    assert out["brier_resolution"] > 0
    assert out["verdict"] == "calibrated_within_tolerance"


def test_auc_ties_and_reversed_signal():
    tied = signal_calibration.evaluate_calibration(
        [0.5, 0.5, 0.5, 0.5], [0, 1, 0, 1])
    assert tied["discrimination_auc"] == pytest.approx(0.5)
    reversed_out = signal_calibration.evaluate_calibration(
        [0.9, 0.1] * 20, [0, 1] * 20)
    assert reversed_out["discrimination_auc"] == pytest.approx(0.0)


# --- System 19: Benjamini-Yekutieli under arbitrary dependence --------

def test_by_adjustment_known_values_and_stricter_than_bh():
    out = discovery_multiple_testing.adjust_pvalues([
        {"name": "a", "p_value": 0.01},
        {"name": "b", "p_value": 0.04},
        {"name": "c", "p_value": 0.5},
    ], alpha=0.05)
    rows = {r["name"]: r for r in out["candidates"]}
    harmonic = 1.0 + 1.0 / 2 + 1.0 / 3
    assert out["by_harmonic_factor"] == pytest.approx(harmonic)
    assert rows["a"]["by_adjusted"] == pytest.approx(0.03 * harmonic)
    assert rows["b"]["by_adjusted"] == pytest.approx(0.06 * harmonic)
    assert rows["c"]["by_adjusted"] == pytest.approx(0.5 * harmonic)
    # BH lets "a" through; BY (arbitrary dependence) does not.
    assert out["survivors_bh_fdr"] == ["a"]
    assert out["survivors_by_fdr"] == []
    for row in rows.values():
        assert row["by_adjusted"] >= row["bh_adjusted"]
    assert out["validated_alpha"] is False
    assert out["live_trading_authorized"] is False


def test_by_penalises_hidden_trials_too():
    out = discovery_multiple_testing.adjust_pvalues(
        [{"name": "winner", "p_value": 0.001}], total_trials=100)
    row = out["candidates"][0]
    assert row["by_adjusted"] >= row["bh_adjusted"]
    assert out["survivors_by_fdr"] == []


# --- System 24: missingness honesty + IC significance -----------------

def _records(n_clean, n_missing=0):
    records = [{
        "available_at": "2026-12-01T00:00:00+00:00",
        "decision_at": "2026-12-02T00:00:00+00:00",
        "value": float(i),
        "forward_return": float(i) / 100.0,
    } for i in range(n_clean)]
    records += [{
        "available_at": "2026-12-01T00:00:00+00:00",
        "decision_at": "2026-12-02T00:00:00+00:00",
        "value": None,
        "forward_return": 0.0,
    } for _ in range(n_missing)]
    return records


def test_coverage_no_longer_hides_missing_values():
    out = alt_data_evaluation.evaluate_alt_series(
        _records(30, n_missing=30), expected_observations=60)
    assert out["coverage"] == pytest.approx(1.0)  # records present
    assert out["clean_coverage"] == pytest.approx(0.5)
    assert out["missing_rate"] == pytest.approx(0.5)
    assert out["clean_fraction_of_records"] == pytest.approx(0.5)


def test_mostly_missing_series_cannot_earn_evaluated_verdict():
    out = alt_data_evaluation.evaluate_alt_series(
        _records(25, n_missing=40))
    assert out["clean_observations"] == 25
    assert out["missing_rate"] > 0.5
    assert out["verdict"] == "excessive_missingness"
    assert out["predictive_value_proven"] is False
    assert out["live_trading_authorized"] is False


def test_ic_significance_and_quintile_spread():
    strong = alt_data_evaluation.evaluate_alt_series(_records(30))
    assert strong["information_coefficient_spearman"] == \
        pytest.approx(1.0)
    assert strong["ic_z_approx"] == pytest.approx(math.sqrt(29))
    assert strong["ic_p_value_approx"] < 0.05
    assert strong["ic_significant_5pct_approx"] is True
    # Bottom quintile values 0..5, top 24..29 (returns = value/100).
    assert strong["quintile_spread_forward_return"] == \
        pytest.approx(0.24)
    assert strong["verdict"] == "evaluated_in_sample_only"


def test_weak_ic_is_not_significant():
    records = _records(30)
    # Deterministic near-zero rank correlation: alternate returns.
    for i, record in enumerate(records):
        record["forward_return"] = 0.01 if i % 2 else -0.01
    out = alt_data_evaluation.evaluate_alt_series(records)
    assert abs(out["information_coefficient_spearman"]) < 0.2
    assert out["ic_significant_5pct_approx"] is False
    assert out["ic_p_value_approx"] > 0.05


# --- System 67: recurrence after ack is not a duplicate ---------------

NOW = "2026-12-23T12:00:00+00:00"


def _event(key, severity, raised, acked=None):
    return {"key": key, "severity": severity, "raised_at": raised,
            "acknowledged_at": acked}


def test_recurrence_after_ack_emits_instead_of_dedup_suppress():
    out = alert_policy.decide_alerts([
        _event("feed-down", "critical", "2026-12-23T11:50:00+00:00",
               acked="2026-12-23T11:52:00+00:00"),
        _event("feed-down", "critical", "2026-12-23T11:55:00+00:00"),
    ], now=NOW)
    assert [d["action"] for d in out["decisions"]] == ["emit", "emit"]
    assert out["suppressed_duplicates"] == 0
    assert out["delivery_authorized"] is False
    assert out["live_trading_authorized"] is False


def test_recurrence_after_ack_can_escalate():
    out = alert_policy.decide_alerts([
        _event("feed-down", "critical", "2026-12-23T10:00:00+00:00",
               acked="2026-12-23T10:05:00+00:00"),
        _event("feed-down", "critical", "2026-12-23T10:10:00+00:00"),
    ], now=NOW, ack_timeout_seconds=1800)
    assert [d["action"] for d in out["decisions"]] == \
        ["emit", "escalate"]


def test_unacked_repeat_still_dedup_suppressed():
    out = alert_policy.decide_alerts([
        _event("feed-down", "critical", "2026-12-23T11:50:00+00:00"),
        _event("feed-down", "critical", "2026-12-23T11:55:00+00:00"),
    ], now=NOW)
    assert [d["action"] for d in out["decisions"]] == \
        ["emit", "suppress"]
    assert out["suppressed_duplicates"] == 1
    assert out["suppressed_flapping"] == 0


def test_flap_window_pruning_still_detects_flapping():
    # Raises spread over 3 hours: only the recent burst is flapping;
    # the pruned deque must not count the stale early raises.
    events = [
        _event("k", "medium", "2026-12-23T08:00:00+00:00"),
        _event("k", "medium", "2026-12-23T08:10:00+00:00"),
        _event("k", "medium", "2026-12-23T11:30:00+00:00"),
        _event("k", "medium", "2026-12-23T11:35:00+00:00"),
        _event("k", "medium", "2026-12-23T11:40:00+00:00"),
    ]
    out = alert_policy.decide_alerts(
        events, now=NOW, dedup_window_seconds=60, flap_threshold=3,
        flap_window_seconds=3600)
    reasons = [d["reason"] for d in out["decisions"]]
    assert reasons[:2] == ["new_alert", "new_alert"]
    assert reasons[-1] == "flapping"
    assert out["suppressed_flapping"] >= 1
