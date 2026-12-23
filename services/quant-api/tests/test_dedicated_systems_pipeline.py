"""Dedicated Systems 38/49/56/58/61/63 production wiring.

The gate runs over a unified-pipeline run's real bars/signals:
38/58/61 fail closed (no paper orders), 49/56/63 advisory.
Paper-only throughout; venue honestly ineligible on keyless data.
"""
import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from osiris_api.dedicated_systems_pipeline import (
    last_dedicated_stage,
    run_dedicated_systems_stage,
)
from osiris_api.keyless_connection import KEYLESS_PROVIDERS
from osiris_api.market_gateway import MarketDataGateway
from osiris_api.systems_status import clear_runs, systems_status

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "run_unified_pipeline_dedicated",
    ROOT / "scripts/run_unified_pipeline.py")
unified = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(unified)

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)
CLOSES = [100, 99, 98, 97, 96, 97, 99, 102, 105, 107, 108, 109, 110,
          108, 105]


def _bars(closes=CLOSES):
    n = len(closes)
    return [{"symbol": "BTC-USD",
             "event_time": (NOW - timedelta(minutes=n - 1 - i)).isoformat(),
             "available_at": NOW.isoformat(),
             "open": float(c), "high": float(c), "low": float(c),
             "close": float(c), "volume": 10.0}
            for i, c in enumerate(closes)]


def _stage(signals=None, closes=CLOSES):
    return run_dedicated_systems_stage(
        provider="coinbase-public", symbol="BTC-USD", bars=_bars(closes),
        closes=[Decimal(c) for c in closes],
        signals=signals if signals is not None else [
            {"side": "buy", "bar_index": 6, "confidence": 0.8},
            {"side": "sell", "bar_index": 12, "confidence": 0.7}],
        fee_bps=Decimal("10"), quantity=Decimal("0.01"),
        archive_head="testhead", now=NOW)


def test_gate_passes_and_all_six_systems_report():
    stage = _stage()
    assert stage["gate_passed"] is True and stage["gate_reasons"] == []
    assert stage["live_trading_authorized"] is False
    systems = stage["systems"]
    assert set(systems) == {"38", "49", "56", "58", "61", "63"}
    assert systems["38"]["chain_pass"] is True
    assert systems["38"]["lookahead_free"] is True
    assert systems["38"]["vendor_rights_verified"] is False
    assert systems["49"]["integrity"]["orphan_nodes"] == []
    assert systems["49"]["causal_claim"] is False
    assert systems["56"]["training"]["synthetic_data"] is False
    assert systems["56"]["training"]["distributed"] is False
    assert systems["58"]["pass"] is True
    assert systems["58"]["unbounded_proof"] is False
    assert systems["61"]["status"] == "paper_active"
    assert systems["61"]["audit_chain_valid"] is True
    assert systems["61"]["production_deployment_authorized"] is False
    # Keyless bars have no latency/fill-quality: honestly ineligible.
    assert systems["63"]["status"] == "degraded"
    assert systems["63"]["routed"] is False
    assert "latency_unknown" in systems["63"]["venues"][0]["reasons"]
    assert last_dedicated_stage()["gate_passed"] is True


def test_bad_signal_fails_shadow_gate_closed():
    # Candidate always wrong directionally vs a mostly-rising tape:
    # shadow degradation vs buy-and-hold must reject the gate.
    rising = [100 + i for i in range(15)]
    stage = _stage(
        signals=[{"side": "sell", "bar_index": i, "confidence": 0.9}
                 for i in range(10)],
        closes=rising)
    assert stage["gate_passed"] is False
    assert "system61_model_gate_failed" in stage["gate_reasons"]
    assert stage["systems"]["61"]["status"] == "rejected"
    assert stage["systems"]["61"]["active_version"] == \
        "buy-and-hold-incumbent"


def test_unparseable_bar_time_fails_pit_gate_closed():
    bars = _bars()
    bars[3]["event_time"] = "not-a-time"
    stage = run_dedicated_systems_stage(
        provider="coinbase-public", symbol="BTC-USD", bars=bars,
        closes=[Decimal(c) for c in CLOSES], signals=[],
        fee_bps=Decimal("10"), quantity=Decimal("0.01"), now=NOW)
    assert stage["gate_passed"] is False
    assert "system38_pit_provenance_failed" in stage["gate_reasons"]


def test_dashboard_health_recorded_for_mapped_systems():
    clear_runs()
    _stage()
    rows = {row["id"]: row for row in systems_status(at=NOW)["systems"]}
    assert rows["point_in_time_query_engine"]["health"] == "healthy"
    assert rows["point_in_time_query_engine"]["last_run"] is not None
    assert rows["model_deployment_rollback"]["health"] == "healthy"
    # Venue ineligible on keyless data: degraded, never assumed healthy.
    assert rows["execution_intelligence"]["health"] == "degraded"
    clear_runs()


class _Adapter:
    mode = "public"

    def fetch_bars(self, symbol, start, end):
        return _bars()


def test_unified_pipeline_includes_dedicated_gate_stage(tmp_path):
    gateway = MarketDataGateway()
    _, _, asset, reference = KEYLESS_PROVIDERS["coinbase-public"]
    gateway.register_adapter("coinbase-public", _Adapter(),
                             supported_asset_classes=[asset],
                             entitlement_reference=reference)
    report = unified.run_unified_pipeline(
        archive_path=tmp_path / "archive.jsonl", gateway=gateway,
        clock=lambda: NOW, quantity=Decimal("10"),
        max_absolute_position=Decimal("100"))
    assert report["passed"] is True
    assert report["dedicated_systems_gate_passed"] is True
    assert set(report["dedicated_systems"]) == \
        {"38", "49", "56", "58", "61", "63"}
    names = [s["stage"] for s in report["stages"]]
    assert names.index("dedicated_systems_gate") < \
        names.index("independent_risk_governance")
    assert report["live_trading_authorized"] is False
    assert [o["side"] for o in report["orders"]] == ["buy", "sell"]
