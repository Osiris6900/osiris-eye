"""Next-gaps slice A: quant/paper inputs fail closed at bounded sizes.

Every case here is paper-only: ``live_trading_authorized`` stays False and
no case fabricates evidence, a signoff, or a clear review.
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest

from osiris_api import _systems_a_common as common
from osiris_api import paper_surveillance
from osiris_api._systems_a_common import aligned_series, mapping, series
from osiris_api.monte_carlo_engine import evaluate_monte_carlo
from osiris_api.paper_execution import initialize_paper_account
from osiris_api.paper_stress import stress_paper_book
from osiris_api.paper_surveillance import review_paper_journal
from osiris_api.ridge_oos_costs import cost_diagnostic
from osiris_api.risk import RiskLimits
from osiris_api.signal_conflict_resolver import (
    _bounded_json,
    _decimal_text_ok,
    resolve_signal_conflicts,
    verify_audit_chain,
)

NOW = "2026-11-23T15:00:00+00:00"
LIMITS = RiskLimits(
    max_order_notional=100_000, max_position_notional=100_000,
    max_daily_loss=100_000, max_gross_exposure=100_000,
)


@pytest.fixture
def book(tmp_path, monkeypatch):
    path = tmp_path / "paper.sqlite3"
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(path))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH",
                       str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    monkeypatch.delenv("OSIRIS_INSTRUMENT_FIXTURE", raising=False)
    initialize_paper_account("100000", LIMITS)
    return path


# --- paper_stress: unbounded Decimal exponent / scope ---------------------

@pytest.mark.parametrize("shock", ["1e-100000", "-0." + "0" * 5000 + "1"])
def test_stress_shock_exponent_is_bounded_before_fraction(shock):
    with pytest.raises(ValueError, match="invalid_stress_shock"):
        stress_paper_book(NOW, {"BTC": shock})


def test_stress_loss_limit_exponent_is_bounded():
    with pytest.raises(ValueError, match="invalid_stress_loss_limit"):
        stress_paper_book(NOW, {"BTC": "-0.1"}, loss_limit="1e100000")


def test_stress_shock_scope_and_symbol_are_bounded():
    with pytest.raises(ValueError, match="invalid_stress_shocks"):
        stress_paper_book(NOW, {f"S{i}": "0.1" for i in range(10_001)})
    with pytest.raises(ValueError, match="invalid_stress_shocks"):
        stress_paper_book(NOW, {"X" * 129: "0.1"})


# --- monte_carlo_engine: non-string keys, degrees_of_freedom --------------

def test_monte_carlo_mixed_type_keys_refuse_not_crash():
    with pytest.raises(ValueError, match="unknown fields"):
        evaluate_monte_carlo({1: "x", "bogus": 1, "mode": "gaussian"})


@pytest.mark.parametrize("df", [10_001, 1e308])
def test_monte_carlo_degrees_of_freedom_is_bounded(df):
    with pytest.raises(ValueError, match="degrees_of_freedom"):
        evaluate_monte_carlo({
            "mode": "student_t", "sigma": 0.1, "degrees_of_freedom": df,
            "paths": 100, "periods": 1,
        })


def test_monte_carlo_degrees_of_freedom_at_bound_still_runs():
    result = evaluate_monte_carlo({
        "mode": "student_t", "sigma": 0.1, "degrees_of_freedom": 10_000,
        "paths": 100, "periods": 1,
    })
    assert result["mode"] == "student_t"
    assert result["live_trading_authorized"] is False


# --- signal_conflict_resolver: audit chain + canonical expansion ----------

def test_audit_chain_length_is_bounded():
    verdict = verify_audit_chain([{}] * 100_001)
    assert verdict["valid"] is False
    assert verdict["records_checked"] == 0
    assert verdict["reasons"] == ["audit_chain_too_large"]


def test_canonical_decimal_projection_does_not_expand_huge_exponent():
    projected = _bounded_json(Decimal("1e100000"))
    assert len(json.dumps(projected)) < 100
    assert _decimal_text_ok("1e100000", allow_none=False) is False
    assert _decimal_text_ok("1.5", allow_none=False) is True


def _signal(strategy_id="alpha", **extra):
    body = {
        "strategy_id": strategy_id, "model_id": "ridge-v1",
        "provenance": f"research:{strategy_id}", "direction": "buy",
        "confidence": "1", "weight": "1", "issued_ms": 1_000,
        "horizon_ms": 5_000, "expires_ms": 6_000,
    }
    body.update(extra)
    return body


def test_huge_decimal_weight_refuses_with_bounded_record():
    decision = resolve_signal_conflicts({
        "instrument": "AAPL", "as_of_ms": 2_000,
        "signals": [_signal(weight=Decimal("1e100000")), _signal("beta")],
    })
    assert decision["resolution_outcome"] == "refused"
    assert decision["live_execution_authorized"] is False
    assert len(json.dumps(decision)) < 100_000


def test_non_string_signal_keys_refuse_with_reasons_not_catastrophe():
    decision = resolve_signal_conflicts({
        "instrument": "AAPL", "as_of_ms": 2_000,
        "signals": [{1: "x", "bogus": 1}, _signal("beta")],
    })
    codes = [reason["code"] for reason in decision["refusal_reasons"]]
    assert "resolution_failed" not in codes
    assert "unexpected_field" in codes


# --- paper_surveillance: corrupt rows + unbounded fetch -------------------

def _insert_order(conn, key, symbol, state="cancelled"):
    conn.execute(
        "INSERT INTO paper_exec_orders (client_order_id, symbol, side,"
        " quantity, price, fee, status, reason, limits_evaluated,"
        " risk_decision_id, created_at, state, filled_quantity,"
        " leaves_quantity, execution_mode)"
        " VALUES (?, ?, 'BUY', '1', '100', '0', 'cancelled', '', 1, 'r',"
        " ?, ?, '0', '0', 'working')",
        (key, symbol, NOW, state),
    )


def _trust_book(monkeypatch):
    # Isolate the surveillance layer: audit/reconcile are covered by their
    # own suites; here the corrupt journal rows are the subject.
    monkeypatch.setattr(paper_surveillance.ledger, "_verify_audit",
                        lambda conn: None)
    monkeypatch.setattr(paper_surveillance.ledger, "_reconcile_breaks",
                        lambda conn: [])


def test_surveillance_corrupt_order_symbol_is_unavailable_not_crash(
        book, monkeypatch):
    _trust_book(monkeypatch)
    with sqlite3.connect(book) as conn:
        for i in range(3):
            _insert_order(conn, f"btc-{i}", "BTC")
            _insert_order(conn, f"blob-{i}", sqlite3.Binary(b"\x00\xff"))
    report = review_paper_journal()
    assert report["state"] == "unavailable"
    assert report["reason"] == "invalid_order_record"
    assert report["live_trading_authorized"] is False


def test_surveillance_huge_exponent_fill_is_invalid_record(book, monkeypatch):
    _trust_book(monkeypatch)
    with sqlite3.connect(book) as conn:
        conn.execute(
            "INSERT INTO paper_exec_fills (seq, client_order_id,"
            " client_fill_id, symbol, side, quantity, price, fee,"
            " realized_pnl) VALUES (1, 'o1', 'f1', 'BTC', 'BUY',"
            " '1e100000', '100', '0', '0')")
    report = review_paper_journal()
    assert report["state"] == "unavailable"
    assert report["reason"] == "invalid_fill_record"


def test_surveillance_journal_size_is_bounded_before_fetch(book):
    with sqlite3.connect(book) as conn:
        conn.executemany(
            "INSERT INTO paper_exec_orders (client_order_id, symbol, side,"
            " quantity, price, fee, status, reason, limits_evaluated,"
            " risk_decision_id, created_at, state, filled_quantity,"
            " leaves_quantity, execution_mode)"
            " VALUES (?, 'BTC', 'BUY', '1', '100', '0', 'cancelled', '',"
            " 1, 'r', ?, 'cancelled', '0', '0', 'working')",
            [(f"o-{i}", NOW) for i in range(200_001)],
        )
    report = review_paper_journal()
    assert report["state"] == "unavailable"
    assert report["reason"] == "journal_too_large"
    assert report["alerts"] == []


# --- _systems_a_common: unbounded series / mapping -------------------------

def test_series_default_length_is_bounded():
    assert common.MAX_SERIES_LEN == 100_000
    with pytest.raises(ValueError, match="at most"):
        series([0.0] * 100_001, "values")
    assert len(series([0.0] * 100_000, "values")) == 100_000


def test_mapping_entry_count_is_bounded():
    with pytest.raises(ValueError, match="at most"):
        mapping({f"k{i}": 1 for i in range(10_001)}, "exposures")


def test_aligned_series_total_elements_are_bounded(monkeypatch):
    assert common.MAX_ALIGNED_TOTAL == 2_000_000
    monkeypatch.setattr(common, "MAX_ALIGNED_TOTAL", 10)
    with pytest.raises(ValueError, match="at most"):
        aligned_series({"a": [0.0] * 6, "b": [0.0] * 6}, "returns")


# --- ridge_oos_costs: unbounded decisions + extra fields -------------------

def _decision(**extra):
    body = {"prediction": 1, "target": 0.01, "entry_spread_bps": 1,
            "exit_spread_bps": 1}
    body.update(extra)
    return body


def test_ridge_decision_count_is_bounded():
    flat = _decision(prediction=0, target=0.0, entry_spread_bps=0,
                     exit_spread_bps=0)
    with pytest.raises(ValueError, match="ridge_cost_decisions"):
        cost_diagnostic([flat] * 100_001, 0, observed_spread=False)


@pytest.mark.parametrize("extra", [{"surprise": 1}, {1: "x"},
                                   {"features": [0.0] * 65},
                                   {"event_ms": "soon"}])
def test_ridge_extra_or_malformed_fields_are_not_ignored(extra):
    decision = _decision()
    decision.update(extra)
    with pytest.raises(ValueError, match="invalid_ridge_cost_decision"):
        cost_diagnostic([decision], 0, observed_spread=False)


def test_ridge_internal_row_fields_still_accepted():
    row = _decision(event_ms=1, available_ms=1, label_available_ms=2,
                    features=[0.01, 0.02, 0.03], tick_index=3)
    result = cost_diagnostic([row], 0, observed_spread=False)
    assert result["intervals"] == 1
    assert result["venue_calibrated"] is False
