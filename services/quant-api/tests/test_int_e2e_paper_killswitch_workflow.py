"""Integration E2E gaps: operator kill switch vs paper approval helpers.

Root cause: ``OSIRIS_PAPER_KILL_SWITCH`` explicit-engage was unified into
the paths that move the paper book (orders/fills, pipeline context,
durable-ledger synthetic fills) and the approval reading into the
paper-signal/integration endpoints, but two approval helpers still
trusted a caller-supplied ``kill_switch_active=False``:
``evaluate_paper_workflow`` and ``authorize_paper_order`` (hence the
ghost router's ``paper_authorized``). An operator who explicitly
engaged the switch could still get paper approvals from both.

Second gap: ``evaluate_paper_workflow`` had no ``as_of`` passthrough to
``check_execution``, so exchange-hours symbols (e.g. NSE equity) always
failed closed ``trading_hours_unspecified`` through the workflow even
with every gate clear and a server clock available, while the direct
risk gate approved the same order in-hours. Server-side callers
(pipeline, receipt execution) now pass their own decision instant;
omitting it stays fail-closed. Paper-only throughout.
"""
from __future__ import annotations

import pytest

from osiris_api.ghost_trade_router import GhostTradeRequest, route_ghost_trade
from osiris_api.paper_execution_gate import PaperOrderContext, authorize_paper_order
from osiris_api.paper_workflow import evaluate_paper_workflow

# Monday 2026-12-21 10:00 Asia/Kolkata (NSE session), and 17:30 IST.
NSE_IN_HOURS = "2026-12-21T04:30:00+00:00"
NSE_AFTER_CLOSE = "2026-12-21T12:00:00+00:00"
NSE_SATURDAY = "2026-12-19T04:30:00+00:00"


def _workflow(**overrides):
    inputs = {
        "symbol": "BTC-USD",
        "signals": [0.0, 0.5],
        "asset_returns": [0.0, 0.01],
        "quantity": 1,
        "price": 100,
        "kill_switch_active": False,
        "market_data_fresh": True,
        "risk_service_available": True,
        "current_gross_exposure": 0.0,
    }
    inputs.update(overrides)
    return evaluate_paper_workflow(**inputs)


def _context(**overrides):
    fields = {
        "quantity": 1.0,
        "price": 100.0,
        "current_position_notional": 0.0,
        "daily_pnl": 0.0,
        "observation_time_ms": 1_000,
        "decision_time_ms": 1_200,
        "model_approved": True,
        "feed_authenticated": True,
        "feed_entitled": True,
        "kill_switch_active": False,
        "symbol": "BTC-USD",
        "current_gross_exposure": 0.0,
    }
    fields.update(overrides)
    return PaperOrderContext(**fields)


@pytest.mark.parametrize("value", ["engaged", "on", "true", "1", "garbage-value"])
def test_explicit_env_kill_switch_blocks_workflow_approval(monkeypatch, value):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", value)
    result = _workflow()
    assert result["risk"]["approved_for_paper"] is False
    assert result["risk"]["reason"] == "kill_switch_active"
    assert result["paper_order_intent"]["status"] == "BLOCKED_BY_RISK"
    assert result["execution"]["live_execution"] is False


@pytest.mark.parametrize("value", ["engaged", "garbage-value"])
def test_explicit_env_kill_switch_blocks_gate_and_ghost(monkeypatch, value):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", value)
    assert authorize_paper_order(_context()) == (False, "kill_switch_active")
    ghost = route_ghost_trade(
        GhostTradeRequest("paper", _context(), True, True, True))
    assert ghost["status"] == "rejected"
    assert ghost["reason"] == "kill_switch_active"
    assert ghost["live_execution_authorized"] is False


@pytest.mark.parametrize("value", [None, "", "disengaged", "off", "false", "0"])
def test_unset_or_disengaged_env_preserves_legacy_approval(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    else:
        monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", value)
    assert _workflow()["risk"]["approved_for_paper"] is True
    assert authorize_paper_order(_context()) == (
        True, "approved_for_simulation_only")


def test_caller_kill_switch_still_blocks_when_env_disengaged(monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "disengaged")
    result = _workflow(kill_switch_active=True)
    assert result["risk"]["approved_for_paper"] is False
    assert result["risk"]["reason"] == "kill_switch_active"
    assert authorize_paper_order(_context(kill_switch_active=True)) == (
        False, "kill_switch_active")


def test_equity_workflow_approves_in_hours_with_server_as_of(monkeypatch):
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    result = _workflow(symbol="RELIANCE", as_of=NSE_IN_HOURS)
    assert result["risk"]["approved_for_paper"] is True
    assert result["paper_order_intent"]["status"] == "PAPER_INTENT_APPROVED"
    assert result["execution"]["broker_order_submitted"] is False
    assert result["execution"]["live_execution"] is False


@pytest.mark.parametrize(
    "as_of,reason",
    [
        (None, "trading_hours_unspecified"),
        (12345, "trading_hours_unspecified"),
        # An unparseable decision instant cannot resolve the catalog
        # version either; still fail-closed, never an approval.
        ("not-a-timestamp", "unknown_instrument"),
        (NSE_AFTER_CLOSE, "outside_trading_hours"),
        (NSE_SATURDAY, "exchange_closed"),
    ],
)
def test_equity_workflow_fails_closed_without_valid_in_hours_as_of(
        monkeypatch, as_of, reason):
    monkeypatch.delenv("OSIRIS_PAPER_KILL_SWITCH", raising=False)
    result = _workflow(symbol="RELIANCE", as_of=as_of)
    assert result["risk"]["approved_for_paper"] is False
    assert result["risk"]["reason"] == reason
    assert result["paper_order_intent"]["status"] == "BLOCKED_BY_RISK"
