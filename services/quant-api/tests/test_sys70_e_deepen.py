"""Sys70 Team E deepen (50/51/57/58): audit-found fail-open / overflow /
vacuity gaps, with hand-computed expectations. Paper-only throughout."""
from datetime import datetime, timezone

import pytest

from osiris_api import admin_centre
from osiris_api.admin_centre import AlertsRegistry, AuditLog
from osiris_api.causal_adversarial_engine import evaluate_causal_adversarial
from osiris_api.command_centre_ops import evaluate_command_centre_ops
from osiris_api.delivery_metrics import SCHEMA, evaluate_operational_alerts
from osiris_api.formal_verification import model_check_risk_machine
from osiris_api.invariant_spec_engine import evaluate_invariant_spec
from osiris_api.operator_health_gate import project_health
from osiris_api.research_lab import adversarial as adv
from osiris_api.research_lab import causal, invariants
from osiris_api.sre_slo_engine import evaluate_sre_slo

NOW = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
HUGE = 10 ** 400


# ------------------------------------------------------------------ 50 ---
def test_50_audit_entries_cannot_be_rewritten_by_alias():
    log = AuditLog()
    entry = log.record("viewer", "read_health", "allow", now=NOW)
    entry["decision"] = "deny"
    log.recent(1)[0]["decision"] = "deny"
    assert log.recent(1)[0]["decision"] == "allow"
    with pytest.raises(ValueError):
        AuditLog(maxlen=0)
    with pytest.raises(ValueError):  # naive stamp is not an instant
        log.record("viewer", "read_health", "allow",
                   now=datetime(2026, 12, 26, 12, 0, 0))
    with pytest.raises(ValueError):
        log.record("", "read_health", "allow", now=NOW)


def test_50_alert_escalation_not_suppressed_and_id_collision_refused():
    registry = AlertsRegistry()
    first = registry.raise_alert("feed", "k1", "warning", "slow", now=NOW)
    again = registry.raise_alert("feed", "k1", "critical", "dead", now=NOW)
    assert again is first
    assert again["severity"] == "critical"
    assert again["message"] == "dead"
    assert again["escalation_count"] == 1
    # A lower-severity re-raise does not downgrade.
    registry.raise_alert("feed", "k1", "info", "fine", now=NOW)
    assert registry.active()[0]["severity"] == "critical"
    # ("a:b","c") and ("a","b:c") mint one id: second must not alias.
    registry.raise_alert("a:b", "c", "info", "one", now=NOW)
    with pytest.raises(ValueError, match="alert_id_collision"):
        registry.raise_alert("a", "b:c", "critical", "two", now=NOW)
    # Returned copies cannot ack/mutate the stored alert.
    registry.active()[0]["status"] = "acknowledged"
    assert len(registry.active()) == 2


def test_50_alert_registry_bounded_fail_closed():
    registry = AlertsRegistry(max_alerts=1)
    registry.raise_alert("feed", "a", "warning", "x", now=NOW)
    with pytest.raises(ValueError, match="alert_registry_full"):
        registry.raise_alert("feed", "b", "critical", "y", now=NOW)
    registry.ack("feed:a", "operator", now=NOW)
    # Acknowledged slot is evictable; the new alert is admitted.
    registry.raise_alert("feed", "b", "critical", "y", now=NOW)
    assert [a["alert_id"] for a in registry.active()] == ["feed:b"]


def test_50_scan_payload_deep_bytes_and_secret_key_fail_closed():
    deep = cursor = {}
    for _ in range(300):
        cursor["x"] = {}
        cursor = cursor["x"]
    assert admin_centre.scan_payload(deep, ("tok-abcdefgh",))
    assert admin_centre.scan_payload(
        {"blob": b"prefix tok-abcdefgh"}, ("tok-abcdefgh",)) == ["$.blob"]
    assert admin_centre.scan_payload(
        {"tok-abcdefgh": "v"}, ("tok-abcdefgh",)) == ["$.tok-abcdefgh"]
    assert admin_centre.scan_payload({"ok": {"nested": [1, 2]}}, ()) == []


def test_50_triage_ack_late_and_resolution_sla_accounting():
    out = evaluate_command_centre_ops({
        "now_epoch_s": 100_000,
        "incidents": [
            # high: ack SLA 900, acked after 1800 -> acked but late
            {"id": "i1", "component": "api", "severity": "high",
             "status": "acknowledged", "opened_at_epoch_s": 90_000,
             "acknowledged_at_epoch_s": 91_800},
            # critical SLA 900, resolved after 1800 -> resolution breach
            {"id": "i2", "component": "api", "severity": "critical",
             "status": "resolved", "opened_at_epoch_s": 0,
             "resolved_at_epoch_s": 1_800},
            # resolved with no timestamp: SLA unknown, counted as such
            {"id": "i3", "component": "api", "severity": "low",
             "status": "resolved", "opened_at_epoch_s": 0},
        ]})
    assert out["ack_breach_count"] == 0       # nobody still unacked-late
    assert out["ack_late_count"] == 1
    assert out["resolved_sla_breach_count"] == 1
    assert out["resolved_without_timestamp_count"] == 1
    assert out["live_trading_authorized"] is False
    with pytest.raises(ValueError):  # resolution before opening
        evaluate_command_centre_ops({
            "now_epoch_s": 100, "incidents": [
                {"id": "x", "component": "api", "severity": "low",
                 "status": "resolved", "opened_at_epoch_s": 50,
                 "resolved_at_epoch_s": 40}]})
    with pytest.raises(ValueError):  # open incident, resolution time
        evaluate_command_centre_ops({
            "now_epoch_s": 100, "incidents": [
                {"id": "x", "component": "api", "severity": "low",
                 "status": "open", "opened_at_epoch_s": 50,
                 "resolved_at_epoch_s": 60}]})


# ------------------------------------------------------------------ 51 ---
def test_51_health_gate_invalid_allowance_never_healthy():
    base = dict(authenticated=True, authorized_role=True,
                feed_age_seconds=99_999, peer_count=2, kill_switch=False)
    for allowance in (float("nan"), float("inf"), -1, 0, True, 10 ** 9):
        result = project_health(**base, max_feed_age_seconds=allowance)
        assert result.status == "degraded", allowance
        assert "feed_stale_or_invalid" in result.alerts
    assert project_health(**{**base, "feed_age_seconds": 5},
                          max_feed_age_seconds=30).status == "healthy"


def test_51_slo_longest_tie_order_independent_and_wilson():
    windows = [
        {"name": "a", "duration_hours": 720, "good_events": 1000,
         "total_events": 1000},
        {"name": "b", "duration_hours": 720, "good_events": 0,
         "total_events": 0}]
    for ordered in (windows, list(reversed(windows))):
        out = evaluate_sre_slo({"slo_target": 0.99, "windows": ordered})
        assert out["slo_met"] is None
        assert out["verdict"] == "unknown_no_data_in_longest_window"
        assert sorted(out["longest_window_names"]) == ["a", "b"]
    out = evaluate_sre_slo({"slo_target": 0.99, "windows": [
        {"name": "30d", "duration_hours": 720, "good_events": 990,
         "total_events": 1000},
        {"name": "tiny", "duration_hours": 1, "good_events": 10,
         "total_events": 10}]})
    long_w, tiny = out["windows"]
    # Wilson 95% for 990/1000 is about [0.982, 0.994]: straddles 0.99.
    assert long_w["availability_ci95"][0] == pytest.approx(0.982, abs=0.002)
    assert long_w["availability_ci95"][1] == pytest.approx(0.994, abs=0.002)
    assert long_w["allowed_bad_events"] == pytest.approx(10.0)
    assert long_w["remaining_bad_events"] == pytest.approx(0.0, abs=1e-6)
    assert long_w["sample_adequacy"] == "adequate"
    # 10/10 is not proven 100%: Wilson lower bound is about 0.72.
    assert tiny["availability"] == 1.0
    assert tiny["availability_ci95"][0] < 0.75
    assert tiny["sample_adequacy"] == "low_sample"


def test_51_slo_overflow_and_huge_int_fail_closed_not_inf():
    base = {"slo_target": 0.99, "windows": [
        {"name": "w", "duration_hours": 1, "good_events": 1,
         "total_events": 1}]}
    out = evaluate_sre_slo({**base, "latency_ms_samples": [1e308, 1e308]})
    assert out["latency"]["mean_ms"] == 1e308  # scaled mean, not inf
    with pytest.raises(ValueError):
        evaluate_sre_slo({**base, "incident_durations_minutes":
                          [1e308, 1e308]})
    with pytest.raises(ValueError):
        evaluate_sre_slo({**base, "latency_ms_samples": [HUGE]})
    with pytest.raises(ValueError):  # duplicate window, case-insensitive
        evaluate_sre_slo({"slo_target": 0.99, "windows": [
            {"name": "30D", "duration_hours": 720, "good_events": 1,
             "total_events": 1},
            {"name": "30d", "duration_hours": 720, "good_events": 1,
             "total_events": 1}]})


def test_51_delivery_alerts_corrupt_report_fails_closed():
    good = {"schema": SCHEMA, "outbox": {"configured": False},
            "receipt_ledger": {"configured": False},
            "retry_scheduler": {"configured": False}}
    assert evaluate_operational_alerts(good) == []
    corrupt = [
        {"schema": SCHEMA},  # missing sections: was KeyError
        {**good, "outbox": {"configured": True, "pending": float("nan"),
                            "quarantined": 0}},  # NaN compared False
        {**good, "outbox": {"configured": True, "pending": -5,
                            "quarantined": 0}},
        {**good, "receipt_ledger": {
            "configured": True, "unconfirmed": 0,
            "oldest_outstanding_age_seconds": "old"}},
        {**good, "retry_scheduler": {"configured": True,
                                     "enabled": "yes"}},
    ]
    for report in corrupt:
        with pytest.raises(ValueError, match="invalid_metrics_report"):
            evaluate_operational_alerts(report)


# ------------------------------------------------------------------ 57 ---
def test_57_causal_engine_overflow_fails_closed_not_inf_nan():
    payloads = [
        {"strata": [{"name": "a", "population_weight": 1,
                     "treated_outcomes": [1e308, 1e308],
                     "control_outcomes": [-1e308, -1e308]}]},
        {"ipw_observations": [
            {"outcome": 1, "treated": True, "propensity": 1e-320},
            {"outcome": 1, "treated": False, "propensity": 0.5}]},
        {"risk_ratio": 1e308},
        {"risk_ratio": HUGE},
        {"adversarial": {"weights": {"a": 1e308},
                         "features": {"a": 1e308},
                         "threshold": 0, "epsilon": 1}},
    ]
    for payload in payloads:
        with pytest.raises(ValueError):
            evaluate_causal_adversarial(payload)
    # Representable extremes still compute: Hajek mean of huge outcomes.
    out = evaluate_causal_adversarial({"ipw_observations": [
        {"outcome": 1e308, "treated": True, "propensity": 0.5},
        {"outcome": 1e308, "treated": True, "propensity": 0.5},
        {"outcome": 0, "treated": False, "propensity": 0.5},
        {"outcome": 0, "treated": False, "propensity": 0.5}]})
    assert out["ipw"]["mu_treated"] == 1e308
    assert out["ipw"]["ate"] == 1e308
    assert out["causal_claim_validated"] is False


def test_57_causal_spec_name_laundering_refused():
    spec = {
        "treatment": "dose", "outcome": "y", "dataset_ref": "pit-1",
        "falsification_plan": "placebo", "expected_direction": "positive",
        "treatment_at": "2026-01-02T00:00:00Z",
        "confounders": [
            {"name": " Age ", "measured_at": "2026-01-01T00:00:00Z"},
            {"name": "age", "measured_at": "2026-01-01T00:00:00Z"},
            {"name": "Dose", "measured_at": "2026-01-01T00:00:00Z"}]}
    out = causal.validate_spec(spec)
    assert out["pass"] is False
    assert any("duplicate confounder" in p for p in out["problems"])
    assert any("is treatment/outcome" in p for p in out["problems"])
    assert causal.validate_spec(
        {**spec, "outcome": " Dose "})["pass"] is False


def test_57_adversarial_gate_huge_quotes_and_time_replay():
    # Spread (1.7e308-1e308)/mid overflowed to NaN and was accepted;
    # true spread is 20000*(0.7/2.7) ~= 5185 bps, far over 100.
    out = adv.evaluate_gate([{"seq": 0, "t": 0, "arrival_t": 0,
                              "bid": 1e308, "ask": 1.7e308, "last": 1e308}])
    assert out["accepted"] == 0
    assert out["reasons"] == {"spread_too_wide": 1}
    ticks = [
        {"seq": 0, "t": 10, "arrival_t": 10, "bid": 99.9, "ask": 100.1,
         "last": 100},
        {"seq": 1, "t": 5, "arrival_t": 5, "bid": 99.9, "ask": 100.1,
         "last": 100}]  # fresh seq, event time runs backwards
    out = adv.evaluate_gate(ticks)
    assert out["reasons"] == {"out_of_order_time": 1}
    with pytest.raises(ValueError):
        adv.generate("crash", ticks=100_001)
    with pytest.raises(ValueError):  # gate-disabling threshold refused
        adv.evaluate_gate([], max_spread_bps=1e308)
    assert adv.evaluate_gate(adv.generate("crash"))["rejected"] == 0


# ------------------------------------------------------------------ 58 ---
def test_58_invariant_spec_huge_int_and_monotonic_vacuity():
    with pytest.raises(ValueError):
        evaluate_invariant_spec({
            "trace": [{"a": HUGE}],
            "properties": [{"id": "x", "kind": "always", "field": "a",
                            "operator": "le", "value": 1}]})
    out = evaluate_invariant_spec({
        "trace": [{"a": 1}],
        "properties": [{"id": "mono", "kind": "monotonic", "field": "a",
                        "direction": "nondecreasing"}]})
    assert out["verdict"] == "inconclusive_vacuous"
    assert out["pass"] is False
    assert out["vacuous_property_ids"] == ["mono"]
    with pytest.raises(ValueError):  # duplicate id, case-insensitive
        evaluate_invariant_spec({
            "trace": [{"a": 1}, {"a": 2}],
            "properties": [
                {"id": "Cap", "kind": "always", "field": "a",
                 "operator": "le", "value": 2},
                {"id": "cap", "kind": "always", "field": "a",
                 "operator": "le", "value": 2}]})


def test_58_trace_ledger_replay_symbol_bucket_and_cancellation():
    ledger = {"type": "ledger", "txn_id": "t1", "entries": [
        {"account": "cash", "amount": -100.0},
        {"account": "pos", "amount": 100.0}]}
    out = invariants.check_trace([ledger, dict(ledger)], 1000.0)
    assert [v["invariant"] for v in out["violations"]] == ["idempotency"]
    # Balanced under exact cancellation: naive sum overflowed to inf.
    big = {"type": "ledger", "txn_id": "big", "entries": [
        {"account": "a", "amount": 1e308}, {"account": "b", "amount": 1e308},
        {"account": "c", "amount": -1e308},
        {"account": "d", "amount": -1e308}]}
    assert invariants.check_trace([big], 0.0)["pass"] is True
    # "AAA" and " aaa " fills net into one bucket: 600 + 600 > 1000 cap
    # only if the second order is a sell it would net; both buys add.
    trace = [
        {"type": "order", "id": "o1", "mode": "paper", "symbol": "AAA",
         "qty": 6, "price": 100.0},
        {"type": "order", "id": "o2", "mode": "paper", "symbol": " aaa ",
         "qty": 6, "price": 100.0},
        {"type": "fill", "order_id": "o1", "qty": 6, "price": 100.0,
         "side": "buy"},
        {"type": "fill", "order_id": " o2 ", "qty": 6, "price": 100.0,
         "side": "sell"}]
    # Buy 600 then sell 600 in the same bucket nets to 0 exposure.
    assert invariants.check_trace(trace, 1000.0)["pass"] is True
    assert invariants.check_trace([], 0.0)["vacuous"] is True


def test_58_model_checker_bounds_and_vacuity():
    with pytest.raises(ValueError):  # bare string is not an action list
        invariants.verify_transition_system(
            0, "buy", lambda s, a: s + 1, lambda s: True, max_depth=2)
    with pytest.raises(ValueError, match="state_space_budget_exceeded"):
        invariants.verify_transition_system(
            0, ("inc",), lambda s, a: s + 1, lambda s: True,
            max_depth=64, max_states=10)
    with pytest.raises(ValueError):  # non-bool invariant verdict
        invariants.verify_transition_system(
            0, ("inc",), lambda s, a: s + 1, lambda s: 1, max_depth=1)
    out = invariants.verify_transition_system(
        0, ("inc",), lambda s, a: s + 1, lambda s: s <= 3, max_depth=0)
    assert out["pass"] is True and out["vacuous"] is True
    assert model_check_risk_machine(max_depth=0)["vacuous"] is True
    assert model_check_risk_machine(max_depth=3)["vacuous"] is False
    assert model_check_risk_machine(
        max_depth=3)["live_trading_authorized"] is False
