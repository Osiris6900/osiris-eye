"""Slice-C partial deepening: systems 2 / 19 / 24 / 67 (paper-only).

Each module is a pure research_lab primitive; none promotes its system
in the 70-system registry and none authorises live trading or external
delivery.
"""
import pytest

from osiris_api.research_lab import (
    alert_policy,
    alt_data_evaluation,
    discovery_multiple_testing,
    signal_calibration,
)


# --- System 2: signal calibration -------------------------------------

def test_calibration_perfect_and_climatology_skill():
    out = signal_calibration.evaluate_calibration(
        [0.0, 1.0] * 20, [0, 1] * 20)
    assert out["brier_score"] == 0.0
    assert out["brier_skill_score"] == 1.0
    assert out["expected_calibration_error"] == 0.0
    assert out["verdict"] == "calibrated_within_tolerance"
    assert out["validated_edge"] is False
    assert out["live_trading_authorized"] is False


def test_calibration_overconfident_is_miscalibrated():
    out = signal_calibration.evaluate_calibration(
        [0.99] * 40, [1] * 20 + [0] * 20)
    assert out["verdict"] == "miscalibrated"
    assert out["brier_skill_score"] < 0  # worse than base rate
    assert out["maximum_calibration_error"] == pytest.approx(0.49)


def test_calibration_small_sample_and_degenerate_outcome():
    out = signal_calibration.evaluate_calibration([0.5] * 5, [1] * 5)
    assert out["verdict"] == "insufficient_data"
    assert out["brier_skill_score"] is None  # outcome never varies


@pytest.mark.parametrize("probs,outs", [
    ([0.5], [1, 0]), ([1.5], [1]), ([True], [1]),
    ([10 ** 400], [1]), ([0.5], [2]), ([], []),
])
def test_calibration_rejects_malformed(probs, outs):
    with pytest.raises(ValueError):
        signal_calibration.evaluate_calibration(probs, outs)


# --- System 19: multiple-testing control ------------------------------

def test_multiple_testing_known_adjustments():
    out = discovery_multiple_testing.adjust_pvalues([
        {"name": "a", "p_value": 0.01},
        {"name": "b", "p_value": 0.04},
        {"name": "c", "p_value": 0.5},
    ], alpha=0.05)
    rows = {r["name"]: r for r in out["candidates"]}
    assert rows["a"]["bonferroni_adjusted"] == pytest.approx(0.03)
    assert rows["a"]["holm_adjusted"] == pytest.approx(0.03)
    assert rows["b"]["holm_adjusted"] == pytest.approx(0.08)
    assert rows["a"]["bh_adjusted"] == pytest.approx(0.03)
    assert rows["b"]["bh_adjusted"] == pytest.approx(0.06)
    assert out["survivors_holm"] == ["a"]
    assert out["validated_alpha"] is False


def test_multiple_testing_hidden_trials_penalised():
    reported = [{"name": "winner", "p_value": 0.001}]
    honest = discovery_multiple_testing.adjust_pvalues(
        reported, total_trials=1000)
    assert honest["hidden_trials_penalised"] == 999
    assert honest["candidates"][0]["holm_adjusted"] == pytest.approx(1.0)
    assert honest["survivors_holm"] == []
    assert honest["expected_false_positives_at_alpha"] == \
        pytest.approx(50.0)


@pytest.mark.parametrize("cands,kw", [
    ([], {}),
    ([{"name": "a", "p_value": 0.1}, {"name": "a", "p_value": 0.2}], {}),
    ([{"name": "a", "p_value": 1.5}], {}),
    ([{"name": "a", "p_value": 10 ** 400}], {}),
    ([{"name": "a", "p_value": 0.1}], {"total_trials": 0}),
    ([{"name": "a", "p_value": 0.1}], {"alpha": 1.0}),
])
def test_multiple_testing_rejects_malformed(cands, kw):
    with pytest.raises(ValueError):
        discovery_multiple_testing.adjust_pvalues(cands, **kw)


# --- System 24: alternative-data evaluation ---------------------------

def _alt_records(n=30, *, lookahead=False):
    records = []
    for i in range(n):
        records.append({
            "available_at": "2026-12-01T00:00:00+00:00",
            "decision_at": "2026-12-02T00:00:00+00:00",
            "value": float(i - n // 2),
            "forward_return": float(i - n // 2) / 100.0,
        })
    if lookahead:
        records[0]["available_at"] = "2026-12-03T00:00:00+00:00"
    return records


def test_alt_data_perfect_rank_ic_but_unproven():
    out = alt_data_evaluation.evaluate_alt_series(
        _alt_records(), expected_observations=60)
    assert out["information_coefficient_spearman"] == pytest.approx(1.0)
    assert out["sign_hit_rate"] == 1.0
    assert out["coverage"] == pytest.approx(0.5)
    assert out["median_age_hours"] == pytest.approx(24.0)
    assert out["verdict"] == "evaluated_in_sample_only"
    assert out["predictive_value_proven"] is False


def test_alt_data_lookahead_rejects_whole_evaluation():
    out = alt_data_evaluation.evaluate_alt_series(
        _alt_records(lookahead=True))
    assert out["verdict"] == "rejected_violations"
    assert any("lookahead" in v for v in out["violations"])


def test_alt_data_missing_and_insufficient():
    records = _alt_records(10)
    records[0]["value"] = None
    out = alt_data_evaluation.evaluate_alt_series(records)
    assert out["missing_values"] == 1
    assert out["verdict"] == "insufficient_clean_data"
    assert out["information_coefficient_spearman"] is None
    with pytest.raises(ValueError):
        alt_data_evaluation.evaluate_alt_series([])
    with pytest.raises(ValueError):
        alt_data_evaluation.evaluate_alt_series(
            _alt_records(), expected_observations=5)


# --- System 67: alert policy ------------------------------------------

NOW = "2026-12-23T12:00:00+00:00"


def _event(key, severity, raised, acked=None):
    return {"key": key, "severity": severity, "raised_at": raised,
            "acknowledged_at": acked}


def test_alert_policy_dedup_and_routing():
    out = alert_policy.decide_alerts([
        _event("feed-down", "critical", "2026-12-23T11:50:00+00:00"),
        _event("feed-down", "critical", "2026-12-23T11:55:00+00:00"),
        _event("disk", "low", "2026-12-23T11:55:00+00:00"),
    ], now=NOW)
    actions = [d["action"] for d in out["decisions"]]
    assert actions == ["emit", "suppress", "emit"]
    assert out["suppressed_duplicates"] == 1
    assert out["decisions"][0]["route"] == "page"
    assert out["decisions"][2]["route"] == "log"
    assert out["delivery_authorized"] is False
    assert out["external_delivery"] is False


def test_alert_policy_escalates_only_unacked_high_severity():
    out = alert_policy.decide_alerts([
        _event("old-critical", "critical", "2026-12-23T10:00:00+00:00"),
        _event("old-acked", "critical", "2026-12-23T10:00:00+00:00",
               acked="2026-12-23T10:05:00+00:00"),
        _event("old-low", "low", "2026-12-23T10:00:00+00:00"),
    ], now=NOW, ack_timeout_seconds=1800)
    actions = {d["key"]: d["action"] for d in out["decisions"]}
    assert actions == {"old-critical": "escalate",
                       "old-acked": "emit", "old-low": "emit"}


def test_alert_policy_flap_suppression():
    events = [_event("flap", "high",
                     f"2026-12-23T11:{10 + i:02d}:00+00:00")
              for i in range(6)]
    out = alert_policy.decide_alerts(
        events, now=NOW, dedup_window_seconds=60, flap_threshold=5)
    assert out["flapping_keys"] == ["flap"]
    assert out["decisions"][-1]["reason"] == "flapping"
    assert out["counts"]["suppress"] >= 2


@pytest.mark.parametrize("events,kw", [
    ([_event("x", "urgent", "2026-12-23T11:00:00+00:00")], {}),
    ([_event("x", "low", "2026-12-23T13:00:00+00:00")], {}),
    ([_event("x", "low", "2026-12-23T11:00:00")], {}),  # naive ts
    ([], {"dedup_window_seconds": 0}),
])
def test_alert_policy_rejects_malformed(events, kw):
    with pytest.raises(ValueError):
        alert_policy.decide_alerts(events, now=NOW, **kw)


def test_calibration_complex_outcome_is_value_error_not_type_error():
    from decimal import Decimal
    for bad in (complex(1, 0), complex(0, 0), Decimal(1), "1", None):
        with pytest.raises(ValueError):
            signal_calibration.evaluate_calibration([0.5], [bad])
