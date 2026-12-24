"""Slice-B research_lab fail-closed regressions (paper-only).

Each test pins a gap that reproduced on main d501b11: unknown-schema /
non-digest lineage laundering, order-book ratio overflow, alert severity
upgrade suppressed by dedup (and repeated escalation), PSI range
overflow, and identity laundering in capital/strategy-capacity/IAM/
secrets/clock.
"""

import pytest

from osiris_api.research_lab import (
    alert_policy,
    capital,
    clock,
    drift,
    iam,
    order_book_analytics,
    paper_lineage,
    secrets,
    strategy_capacity,
)


def _paper_result():
    return {
        "pipeline_run_id": "pipeline-abc", "provider": "coinbase",
        "schema": "osiris.paper_pipeline.v1",
        "symbol": "BTC-USD", "decision_time": "2026-12-22T00:01:00+00:00",
        "market": {"observed_at": "2026-12-22T00:00:00+00:00",
                   "bars_sha256": "c" * 64, "source_mode": "public",
                   "execution_price": "100",
                   "fill_assumption": "closed_candle_close_no_slippage"},
        "strategy": {"id": "momentum-v1", "type": "momentum", "lookback": 3,
                     "side": "BUY", "momentum_bps": "12.5"},
        "workflow": {"risk": {"approved_for_paper": True,
                              "reason": "approved_for_simulation_only"},
                     "paper_order_intent": {"quantity": 0.001,
                                            "reference_price": 100.0}},
        "order": {"client_order_id": "pipeline-abc", "status": "filled"},
        "live_trading_authorized": False,
    }


def test_paper_lineage_valid_and_legacy_absent_schema():
    assert paper_lineage.attach_lineage(_paper_result())["lineage"]["verified"]
    legacy = _paper_result()
    del legacy["schema"]
    assert paper_lineage.attach_lineage(legacy)["lineage"]["verified"]


@pytest.mark.parametrize("mutate", [
    lambda r: r.update(schema="osiris.evil.v9"),
    lambda r: r["market"].update(bars_sha256="z" * 64),
    lambda r: r["market"].update(bars_sha256="C" * 64),
    lambda r: r["workflow"]["paper_order_intent"].update(quantity=None),
    lambda r: r["workflow"]["paper_order_intent"].update(quantity=True),
    lambda r: r["workflow"]["paper_order_intent"].update(quantity=-1),
    lambda r: r["workflow"]["paper_order_intent"].update(reference_price=0),
    lambda r: r["strategy"].update(side="LONG"),
    lambda r: r["strategy"].update(id="  "),
    lambda r: r.update(symbol=""),
    lambda r: r["market"].update(feed_provenance="licensed"),
    lambda r: r["market"].update(
        feed_provenance={"access": "keyless", "licensed": "yes"}),
])
def test_paper_lineage_laundering_rejected(mutate):
    broken = _paper_result()
    mutate(broken)
    with pytest.raises(ValueError):
        paper_lineage.attach_lineage(broken)


def test_order_book_ratios_overflow_stable():
    out = order_book_analytics.evaluate_order_book(
        [{"price": 1.0, "quantity": 1e308}],
        [{"price": 1.02, "quantity": 1e308}])
    assert out["microprice"] == pytest.approx(out["mid_price"])
    assert out["top_of_book_imbalance"] == pytest.approx(0.0)
    out = order_book_analytics.evaluate_order_book(
        [{"price": 1.0, "quantity": 1.7e308}],
        [{"price": 1.02, "quantity": 1e308}])
    assert out["top_of_book_imbalance"] == pytest.approx(0.7 / 2.7)
    assert out["depth_imbalance"] == pytest.approx(0.7 / 2.7)
    assert out["microprice"] > out["mid_price"]


def test_alert_severity_upgrade_escapes_dedup():
    out = alert_policy.decide_alerts([
        {"key": "k", "severity": "low",
         "raised_at": "2026-01-01T00:00:00+00:00"},
        {"key": "k", "severity": "critical",
         "raised_at": "2026-01-01T00:01:00+00:00"},
        {"key": "k", "severity": "critical",
         "raised_at": "2026-01-01T00:02:00+00:00"},
    ], now="2026-01-01T00:03:00+00:00")
    assert [d["action"] for d in out["decisions"]] == [
        "emit", "emit", "suppress"]


def test_alert_escalation_deduped_within_window():
    events = [{"key": "k", "severity": "critical",
               "raised_at": f"2026-01-01T00:{i:02d}:00+00:00"}
              for i in range(0, 40, 10)]
    out = alert_policy.decide_alerts(
        events, now="2026-01-01T02:00:00+00:00", flap_threshold=10)
    # Dedup window is 900s from the last emit/escalate: t+10m suppresses,
    # t+20m re-escalates, t+30m suppresses again.
    assert [d["action"] for d in out["decisions"]] == [
        "escalate", "suppress", "escalate", "suppress"]


def test_psi_extreme_range_does_not_crash():
    value = drift.psi([-1e308, -1e308], [1e308, 1e308])
    assert value > 0
    assert drift.psi([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) == pytest.approx(0.0)


def test_capital_control_char_ids_rejected():
    with pytest.raises(ValueError):
        capital.risk_budget(
            [{"id": "a\x00b", "risk_share": 0.1}], 1000)
    out = capital.aggregate_exposure({"A\n": 1.0}, 10)
    assert out["within_limit"] is False and out["fail_closed"] is True


def test_strategy_capacity_case_variant_duplicate_rejected():
    row = lambda name: {
        "instrument": name, "weight": 0.4, "adv_notional": 1e6,
        "volatility_bps": 100, "spread_bps": 10,
        "participation_limit": 0.1, "horizon_days": 5}
    with pytest.raises(ValueError):
        strategy_capacity.strategy_capacity(
            [row("AAPL"), row("aapl")], current_aum=0,
            gross_alpha_bps=100, impact_coefficient=0.1,
            min_net_alpha_bps=0)
    with pytest.raises(ValueError):
        strategy_capacity.strategy_capacity(
            [row("AA\x00PL")], current_aum=0, gross_alpha_bps=100,
            impact_coefficient=0.1, min_net_alpha_bps=0)


def test_iam_far_future_and_dirty_role_denied():
    assert iam.session_valid(
        "analyst", issued_at=1e15, now=1e15)["valid"] is False
    assert iam.can(["admin\n"], "admin\n")["granted"] is False
    assert iam.can([" admin"], " admin")["granted"] is False
    assert iam.can(["admin"], "admin")["granted"] is True


def test_secrets_duplicate_required_fails_closed():
    out = secrets.audit({"K": "abcd1234efgh"}, ["K", "K"])
    assert out["present"] == ["K"]
    assert out["invalid"] == ["K"]
    assert out["fail_closed"] is True
    out = secrets.audit({"K": "abcd1234efgh"}, [" K"])
    assert out["fail_closed"] is True and out["present"] == []


def test_clock_whitespace_event_id_rejected():
    out = clock.sequence_check([
        {"event_time": "2026-01-01T00:00:00+00:00", "event_id": " "},
        {"event_time": "2026-01-01T00:00:01+00:00", "event_id": "a"},
    ])
    assert out["ordered"] is False
    assert out["reason"] == "invalid_event_id"
