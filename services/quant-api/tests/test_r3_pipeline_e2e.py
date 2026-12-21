"""Round-3 pipeline E2E: signal -> risk gate -> paper journal -> TCA /
attribution -> dashboard/API read path.

Only the external market-data boundary is replaced (closed-candle bars);
every stage after it is the production module. Paper-only throughout:
``live_trading_authorized`` is False on every stage's output.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from osiris_api import paper_execution as ledger
from osiris_api.main import app
from osiris_api.paper_attribution import paper_book_attribution
from osiris_api.paper_pipeline import run_paper_pipeline
from osiris_api.paper_pipeline_status import get_paper_pipeline_status
from osiris_api.paper_routes import paper_route_records
from osiris_api.paper_strategy_pnl import paper_strategy_pnl
from osiris_api.public_market_data import CoinbasePublicMarketDataAdapter
from osiris_api.risk import RiskLimits

NOW = datetime(2026, 11, 11, 1, 5, 10, tzinfo=UTC)
SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "execution.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION", raising=False)
    ledger.initialize_paper_account("100000")
    return tmp_path


def bars(closes=(100, 101, 102, 110), now=NOW):
    start = now.replace(second=0, microsecond=0) - timedelta(minutes=len(closes))
    return [
        {"symbol": "BTC-USD", "event_time": (start + timedelta(minutes=i)).isoformat(),
         "available_at": now.isoformat(), "open": float(px), "high": float(px),
         "low": float(px), "close": float(px), "volume": 10.0}
        for i, px in enumerate(closes)
    ]


def run(closes=(100, 101, 102, 110), now=NOW, **kwargs):
    with patch.object(CoinbasePublicMarketDataAdapter, "fetch_bars",
                      return_value=bars(closes, now)):
        return run_paper_pipeline(**{"quantity": "2", "fee": "1", "now": now, **kwargs})


def test_happy_path_signal_risk_journal_tca_attribution_status(account):
    result = run(slippage_bps="100", strategy_id="momentum-v1")
    # Signal + risk gate.
    assert result["strategy"]["side"] == "BUY"
    assert result["workflow"]["risk"]["approved_for_paper"] is True
    assert result["workflow"]["risk"]["limits_evaluated"] is True
    assert result["live_trading_authorized"] is False
    assert result["broker_order_submitted"] is False
    # Journal: fill at slipped price, strategy + arrival reference journaled.
    order = result["order"]
    assert order["status"] == "filled" and order["price"] == "111.1"
    assert order["strategy_id"] == "momentum-v1"
    assert order["reference_price"] == "110"
    stored = ledger.get_paper_order(result["pipeline_run_id"])
    assert stored["strategy_id"] == "momentum-v1"
    assert stored["reference_price"] == "110"
    assert result["reconciliation"]["passed"] is True
    # TCA: shortfall is the 100 bps adverse slippage versus the arrival
    # (closed-candle) close, not a fabricated zero versus the slipped limit.
    routes = paper_route_records()
    assert routes["state"] == "ready" and routes["live_trading_authorized"] is False
    (route,) = routes["routes"]
    assert route["strategy_id"] == "momentum-v1"
    assert route["reference_price"] == "110" and route["limit_price"] == "111.1"
    assert route["shortfall_basis"] == "reference_price"
    assert route["shortfall_bps"] == "100"
    assert route["live_trading_authorized"] is False
    # Attribution reconciles to the account; strategy P&L is tagged, not null.
    attribution = paper_book_attribution(NOW.isoformat())
    assert attribution["state"] == "ready"
    assert attribution["reconciled_to_account"] is True
    assert attribution["live_trading_authorized"] is False
    assert attribution["symbols"][0]["unrealized_pnl"] == "-3.2"
    strategy = paper_strategy_pnl()
    assert strategy["live_trading_authorized"] is False
    assert strategy["strategies"] == [
        {"strategy_id": "momentum-v1", "realized_pnl": "0", "fees": "1", "fills": 1}
    ]
    # Dashboard/API read path reflects the same canonical book.
    status = get_paper_pipeline_status()
    assert status["live_trading_authorized"] is False
    assert status["risk"] == "pass" and status["order"] == "filled"
    assert status["cash"] == result["account"]["cash"] == "99776.8"
    assert status["reconciliation"]["passed"] is True


def test_replay_same_candle_is_idempotent_and_conflict_fails_closed(account):
    first = run(slippage_bps="100")
    replay = run(slippage_bps="100")
    assert replay["replayed"] is True
    assert replay["order"]["status"] == "idempotent_replay"
    assert ledger.snapshot()["fill_count"] == 1
    with pytest.raises(ValueError, match="pipeline_decision_conflict"):
        run(quantity="3", slippage_bps="100")
    assert ledger.snapshot()["fill_count"] == 1
    assert first["account"]["cash"] == ledger.snapshot()["cash"]


@pytest.mark.parametrize("kind", ["kill", "limit", "hold", "short"])
def test_reject_paths_leave_book_unchanged_and_status_blocked(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "execution.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    ledger.initialize_paper_account(
        "100000", RiskLimits(max_order_notional=100) if kind == "limit" else None)
    if kind == "kill":
        ledger.set_kill_switch(True)
    closes = ((100, 100, 100, 100) if kind == "hold"
              else (110, 109, 105, 100) if kind == "short" else (100, 101, 102, 110))
    result = run(closes=closes)
    assert result["order"]["status"] in {"not_submitted", "execution_rejected",
                                          "risk_rejected"}
    assert result["live_trading_authorized"] is False
    snapshot = ledger.snapshot()
    assert snapshot["fill_count"] == 0 and snapshot["cash"] == "100000"
    assert snapshot["positions"] == []
    # No routed order reaches TCA; attribution stays reconciled at zero.
    assert paper_route_records()["routes"] == []
    attribution = paper_book_attribution(NOW.isoformat())
    assert attribution["state"] == "ready" and attribution["realized_pnl"] == "0"
    status = get_paper_pipeline_status()
    assert status["risk"] in {"blocked", "halted"} and status["order"] == "none"
    assert status["live_trading_authorized"] is False


def test_halt_survives_restart_and_blocks_submit_and_fill(account):
    working = ledger.submit_paper_order(
        client_order_id="work1", symbol="BTC", side="BUY", quantity="1", price="100",
        fee="0", observed_at="2026-11-23T14:59:30+00:00",
        now="2026-11-23T15:00:00+00:00", risk_service_available=True,
        kill_switch_active=False, working=True)
    assert working["state"] == "accepted"
    filled = ledger.apply_paper_fill(
        client_order_id="work1", client_fill_id="f1", quantity="0.4", price="99",
        fee="0", observed_at="2026-11-23T15:00:30+00:00",
        now="2026-11-23T15:01:00+00:00")
    assert filled["state"] == "partially_filled"
    ledger.set_kill_switch(True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        ledger.apply_paper_fill(
            client_order_id="work1", client_fill_id="f2", quantity="0.6", price="99",
            fee="0", observed_at="2026-11-23T15:01:30+00:00",
            now="2026-11-23T15:02:00+00:00")
    # Restart: a fresh process replays the journal; the halt is still on,
    # a new order is risk-rejected, and replaying the working order does
    # not duplicate its fill.
    code = (
        "import json\n"
        "from osiris_api import paper_execution as L\n"
        "rec = L.recover()\n"
        "new = L.submit_paper_order(client_order_id='after-restart', symbol='BTC',"
        " side='BUY', quantity='1', price='100', fee='0',"
        " observed_at='2026-11-23T15:03:30+00:00', now='2026-11-23T15:04:00+00:00',"
        " risk_service_available=True, kill_switch_active=False)\n"
        "replay = L.submit_paper_order(client_order_id='work1', symbol='BTC',"
        " side='BUY', quantity='1', price='100', fee='0',"
        " observed_at='2026-11-23T15:03:30+00:00', now='2026-11-23T15:04:00+00:00',"
        " risk_service_available=True, kill_switch_active=False, working=True)\n"
        "print(json.dumps({'passed': rec['passed'],"
        " 'kill': rec['snapshot']['kill_switch_active'],"
        " 'fills': rec['snapshot']['fill_count'],"
        " 'new': [new['status'], new['reason']],"
        " 'replay': [replay['status'], replay['state']]}))\n"
    )
    env = {**os.environ, "PYTHONPATH": SRC}
    out = json.loads(subprocess.check_output(
        [sys.executable, "-c", code], env=env, text=True))
    assert out == {"passed": True, "kill": True, "fills": 1,
                   "new": ["risk_rejected", "kill_switch_active"],
                   "replay": ["idempotent_replay", "partially_filled"]}
    # After the halt lifts and the day order expires, its partial fill must
    # remain visible to TCA instead of being silently dropped.
    ledger.set_kill_switch(False)
    assert ledger.expire_paper_orders(now="2026-11-25T15:00:00+00:00")["expired"] == ["work1"]
    (route,) = paper_route_records()["routes"]
    assert route["client_order_id"] == "work1" and route["state"] == "expired"
    assert route["filled_quantity"] == "0.4"
    assert route["average_fill_price"] == "99"
    assert route["shortfall_basis"] == "limit_price"
    assert route["shortfall_bps"] == "-100"


def test_reference_price_replay_mismatch_is_a_conflict(account):
    kwargs = {"client_order_id": "ref1", "symbol": "BTC", "side": "BUY",
              "quantity": "1", "price": "101", "fee": "0",
              "observed_at": "2026-11-23T14:59:30+00:00",
              "now": "2026-11-23T15:00:00+00:00", "risk_service_available": True,
              "kill_switch_active": False}
    assert ledger.submit_paper_order(reference_price="100", **kwargs)["status"] == "filled"
    with pytest.raises(ValueError, match="idempotency_key_conflict"):
        ledger.submit_paper_order(reference_price="99", **kwargs)
    with pytest.raises(ValueError):
        ledger.submit_paper_order(reference_price="0", **{**kwargs, "client_order_id": "ref2"})
    assert ledger.snapshot()["fill_count"] == 1


def test_workflow_evaluate_endpoint_audits_and_fails_closed(account):
    client = TestClient(app)
    response = client.post("/paper/workflow/evaluate", json={
        "symbol": "BTC-USD", "signals": [0, 1], "asset_returns": [0, 0.01],
        "quantity": 1, "price": 100, "current_position_notional": 0,
        "current_gross_exposure": 0, "daily_pnl": 0,
        # Caller-asserted controls must not fabricate an approval.
        "kill_switch_active": False, "market_data_fresh": True,
        "risk_service_available": True,
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["risk"]["approved_for_paper"] is False
    assert body["paper_order_intent"]["status"] == "BLOCKED_BY_RISK"
    assert body["routed"] is False and body["live_trading_authorized"] is False
    assert body["execution_controls"]["caller_controls_accepted"] is False
    assert body["audit"]["status"] == "appended" and body["audit"]["event_id"]
    assert ledger.snapshot()["fill_count"] == 0


def test_signal_and_shadow_routed_flags_stay_false(account):
    client = TestClient(app)
    signal = client.post("/prod-services/signals/route", json={
        "signals": [{"direction": 1, "confidence": 0.9}], "strategy_id": "s1"})
    assert signal.status_code == 200
    assert signal.json()["action"] == "buy"
    assert signal.json()["routed"] is False
    assert signal.json()["live_trading_authorized"] is False
    shadow = client.post("/prod-services/shadow/fill/book", json={
        "side": "buy", "qty": 1, "book": {"asks": [101], "bids": [99]}})
    assert shadow.status_code == 200
    assert shadow.json()["routed"] is False
    assert shadow.json()["live_trading_authorized"] is False
    assert ledger.snapshot()["fill_count"] == 0


def test_viewer_read_path_never_sees_canonical_balances(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_EXECUTION_DB", str(tmp_path / "execution.sqlite3"))
    monkeypatch.setenv("OSIRIS_INSTRUMENT_DB_PATH", str(tmp_path / "instruments.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps(
        {"viewer": "viewer-token-123", "analyst": "analyst-token-123"}))
    ledger.initialize_paper_account("987654.321")
    client = TestClient(app)
    viewer = {"Authorization": "Bearer viewer-token-123"}
    for path in ("/admin/overview", "/admin/monitoring", "/admin/operations",
                 "/admin/alerts", "/control-plane/dashboard"):
        response = client.get(path, headers=viewer)
        assert response.status_code == 200, (path, response.text)
        assert "987654" not in response.text, path
    dashboard = client.get("/control-plane/dashboard", headers=viewer).json()
    assert dashboard["role"] == "viewer"
    assert dashboard["research_access"] == "denied"
    assert dashboard["paper"] is None and dashboard["risk"] is None
    assert dashboard["pipeline"] is None and dashboard["portfolio"] is None
    assert dashboard["live_trading_authorized"] is False
    for path in ("/admin/paper/status", "/admin/paper", "/admin/risk/status"):
        assert client.get(path, headers=viewer).status_code == 403, path
    # Contrast: a research role does see the canonical balance, proving the
    # viewer assertions above are not vacuous.
    analyst = client.get("/control-plane/dashboard",
                         headers={"Authorization": "Bearer analyst-token-123"})
    assert analyst.status_code == 200 and "987654.321" in analyst.text
