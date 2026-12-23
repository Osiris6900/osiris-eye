"""Unified pipeline: keyless ghost -> signal -> risk -> paper -> TCA ->
accounting/reconciliation -> dashboard, paper-only and fail-closed.

Offline: a fake public adapter feeds the real keyless ingest/archive/
freshness chain; no network, no broker, licensed=false throughout.
"""
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from osiris_api.keyless_connection import KEYLESS_PROVIDERS
from osiris_api.market_gateway import MarketDataGateway

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "run_unified_pipeline", ROOT / "scripts/run_unified_pipeline.py")
unified = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(unified)

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
# Dip then recovery then fade: SMA(3) crosses up (buy) then down (sell).
CLOSES = [100, 99, 98, 97, 96, 97, 99, 102, 105, 107, 108, 109, 110, 108, 105]


class FakeAdapter:
    mode = "public"

    def __init__(self, closes=CLOSES, latest=NOW, fail=False):
        self.closes, self.latest, self.fail = closes, latest, fail

    def fetch_bars(self, symbol, start, end):
        if self.fail:
            raise RuntimeError("upstream down")
        n = len(self.closes)
        return [{"symbol": symbol,
                 "event_time": (self.latest - timedelta(minutes=n - 1 - i)).isoformat(),
                 "available_at": NOW.isoformat(),
                 "open": float(c), "high": float(c), "low": float(c),
                 "close": float(c), "volume": 10.0}
                for i, c in enumerate(self.closes)]


def gateway(adapter):
    gw = MarketDataGateway()
    _, _, asset, reference = KEYLESS_PROVIDERS["coinbase-public"]
    gw.register_adapter("coinbase-public", adapter,
                        supported_asset_classes=[asset],
                        entitlement_reference=reference)
    return gw


def run(tmp_path, adapter=None, **kwargs):
    kwargs.setdefault("quantity", Decimal("10"))
    kwargs.setdefault("max_absolute_position", Decimal("100"))
    return unified.run_unified_pipeline(
        archive_path=tmp_path / "archive.jsonl",
        gateway=gateway(adapter or FakeAdapter()),
        clock=lambda: NOW, **kwargs)


def test_end_to_end_all_stages_paper_only(tmp_path):
    report = run(tmp_path)
    assert report["passed"] is True and report["status"] == "completed"
    assert report["paper_only"] is True
    assert report["licensed"] is False
    assert report["relay_to_peers_authorized"] is False
    assert report["live_trading_authorized"] is False
    assert report["broker_order_submitted"] is False
    stage_names = [s["stage"] for s in report["stages"]]
    assert stage_names == [
        "keyless_ghost_data", "ai_signal", "dedicated_systems_gate",
        "independent_risk_governance",
        "paper_order_fill", "tca", "portfolio_accounting_reconciliation",
        "dashboard_status"]
    assert [o["side"] for o in report["orders"]] == ["buy", "sell"]
    assert all(o["state"] == "filled" for o in report["orders"])
    # Signal stage is honest: deterministic research signal, not trained AI.
    signal_stage = report["stages"][1]
    assert signal_stage["trained_model"] is False
    assert all(s["actionable"] for s in signal_stage["signals"])
    # TCA present and honestly uncalibrated.
    assert report["tca"]["status"] == "estimated"
    assert report["tca"]["calibrated"] is False
    assert report["tca"]["impact_bps"] > 0
    # Accounting identity + independent reconciliation converged.
    acct = report["accounting"]
    assert Decimal(acct["equity"]) - Decimal(acct["initial_cash"]) == Decimal(acct["pnl"])
    assert Decimal(acct["position"]) == 0
    assert report["reconciliation_converged"] is True
    buy, sell = report["orders"]
    expected_pnl = ((Decimal(sell["price"]) - Decimal(buy["price"]))
                    * Decimal(buy["quantity"])
                    - Decimal(buy["fee"]) - Decimal(sell["fee"]))
    assert Decimal(acct["pnl"]) == expected_pnl
    # Dashboard projection carries the same honest labels.
    dashboard = report["stages"][-1]
    assert dashboard["archive"]["licensed"] is False
    assert dashboard["archive"]["signals_allowed"] is True
    json.dumps(report)  # fully JSON-serialisable


def test_kill_switch_and_live_refuse_before_any_order(tmp_path):
    with pytest.raises(unified.KillSwitchEngaged):
        run(tmp_path, kill_switch=True)
    with pytest.raises(unified.KillSwitchEngaged):
        run(tmp_path, live_requested=True)
    assert not (tmp_path / "archive.jsonl").exists()  # refused pre-ingest
    assert unified.main(["--kill-switch"]) == 2
    assert unified.main(["--live"]) == 2


def test_env_kill_switch_garbage_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "garbage-value")
    with pytest.raises(unified.KillSwitchEngaged):
        run(tmp_path)
    monkeypatch.setenv("OSIRIS_PAPER_KILL_SWITCH", "off")
    monkeypatch.setenv("OSIRIS_LIVE_TRADING_AUTHORIZED", "true")
    with pytest.raises(unified.KillSwitchEngaged):
        run(tmp_path)


def test_stale_keyless_data_refuses_no_fabrication(tmp_path):
    stale = FakeAdapter(latest=NOW - timedelta(hours=2))
    with pytest.raises(ValueError, match="keyless_data_stale"):
        run(tmp_path, adapter=stale)


def test_provider_down_fails_closed(tmp_path):
    with pytest.raises(ValueError, match="keyless_pipeline_unavailable"):
        run(tmp_path, adapter=FakeAdapter(fail=True))
    assert not (tmp_path / "archive.jsonl").exists()


def test_risk_rejection_halts_with_zero_orders(tmp_path):
    report = run(tmp_path, max_order_notional=Decimal("100"))
    assert report["passed"] is False and report["status"] == "risk_rejected"
    assert report["orders"] == []
    decisions = report["stages"][3]["decisions"]
    assert decisions[0]["decision"] == "rejected"
    assert report["tca"]["status"] == "skipped_no_order"
    assert report["reconciliation_converged"] is True


def test_no_signal_is_honest_completion(tmp_path):
    flat = FakeAdapter(closes=[100.0] * 15)
    report = run(tmp_path, adapter=flat)
    assert report["passed"] is True and report["status"] == "no_signal"
    assert report["orders"] == []
    assert Decimal(report["accounting"]["pnl"]) == 0


def test_no_ingest_uses_existing_archive_only(tmp_path):
    first = run(tmp_path)
    assert first["passed"] is True
    second = unified.run_unified_pipeline(
        archive_path=tmp_path / "archive.jsonl", ingest=False,
        quantity=Decimal("10"), max_absolute_position=Decimal("100"),
        clock=lambda: NOW)
    assert second["passed"] is True
    assert second["stages"][0]["ingest"] is None
    # Missing archive + no ingest refuses instead of inventing bars.
    with pytest.raises(ValueError, match="keyless_data_unavailable"):
        unified.run_unified_pipeline(
            archive_path=tmp_path / "missing.jsonl", ingest=False,
            clock=lambda: NOW)
