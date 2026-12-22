"""Keyless live continuous: loop backoff, freshness, stale fail-closed."""
import base64
import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from osiris_api.keyless_connection import KEYLESS_PROVIDERS
from osiris_api.keyless_pipeline import (
    archive_summary,
    freshness_status,
    ingest_keyless,
    require_fresh_keyless,
    run_ingest_loop,
)
from osiris_api.market_gateway import MarketDataGateway

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)


class FakeAdapter:
    mode = "public"

    def __init__(self, age_minutes=1, fail=False):
        self.age_minutes, self.fail = age_minutes, fail

    def fetch_bars(self, symbol, start, end):
        if self.fail:
            raise RuntimeError("upstream down")
        return [{"symbol": symbol,
                 "event_time": (NOW - timedelta(
                     minutes=self.age_minutes)).isoformat(),
                 "available_at": NOW.isoformat(),
                 "open": 100.0, "high": 101.0, "low": 99.0,
                 "close": 100.5, "volume": 1.0}]


def gateway(adapters):
    gw = MarketDataGateway()
    for provider, adapter in adapters.items():
        _, _, asset, reference = KEYLESS_PROVIDERS[provider]
        gw.register_adapter(provider, adapter, supported_asset_classes=[asset],
                            entitlement_reference=reference)
    return gw


def ingest(path, coinbase=None, kraken=None):
    return ingest_keyless(
        path=path, clock=lambda: NOW,
        gateway=gateway({
            "coinbase-public": coinbase or FakeAdapter(),
            "kraken-public": kraken or FakeAdapter()}))


def test_fresh_archive_allows_signals_but_stays_unlicensed(tmp_path):
    path = tmp_path / "a.jsonl"
    ingest(path)
    status = freshness_status(path=path, clock=lambda: NOW)
    assert status["status"] == "fresh" and status["signals_allowed"] is True
    assert status["stale_series"] == [] and status["licensed"] is False
    assert status["relay_to_peers_authorized"] is False
    assert all(s["fresh"] and s["usable_close"] == 100.5
               for s in status["series"])
    assert require_fresh_keyless(path=path, clock=lambda: NOW)["fresh"]
    summary = archive_summary(path=path, clock=lambda: NOW)
    assert summary["freshness_status"] == "fresh"
    assert summary["signals_allowed"] is True


def test_stale_series_fails_closed_in_summary_and_signal_gate(tmp_path):
    path = tmp_path / "a.jsonl"
    ingest(path, kraken=FakeAdapter(age_minutes=30))
    later = NOW  # kraken latest bar is 30 min old, threshold 300s
    status = freshness_status(path=path, clock=lambda: later)
    assert status["status"] == "stale" and status["signals_allowed"] is False
    assert status["stale_series"] == [
        "kraken-public:BTC-USD", "kraken-public:ETH-USD"]
    stale = [s for s in status["series"] if s["stale"]]
    assert all(s["reason"] == "stale_bar" and s["usable_close"] is None
               and s["latest_close"] == 100.5 for s in stale)
    with pytest.raises(ValueError, match="keyless_data_stale"):
        require_fresh_keyless(path=path, clock=lambda: later)
    summary = archive_summary(path=path, clock=lambda: later)
    assert summary["signals_allowed"] is False
    assert summary["freshness_status"] == "stale"
    assert all(s["usable_close"] is None for s in summary["series"]
               if s["provider"] == "kraken-public")


def test_missing_and_future_data_fail_closed(tmp_path):
    missing = freshness_status(path=tmp_path / "none.jsonl",
                               clock=lambda: NOW)
    assert missing["status"] == "unavailable"
    assert missing["signals_allowed"] is False
    assert len(missing["stale_series"]) == 4
    assert all(s["reason"] == "missing_series" for s in missing["series"])
    with pytest.raises(ValueError, match="keyless_data_unavailable"):
        require_fresh_keyless(path=tmp_path / "none.jsonl",
                              clock=lambda: NOW)
    path = tmp_path / "future.jsonl"
    ingest(path)
    # Clock behind the archived bars (skew): future-dated, fail closed.
    future = freshness_status(path=path,
                              clock=lambda: NOW - timedelta(minutes=10))
    assert future["signals_allowed"] is False
    assert all(s["reason"] == "future_dated_bar" for s in future["series"])


def test_partial_provider_archive_is_not_fresh(tmp_path):
    path = tmp_path / "a.jsonl"
    ingest(path, kraken=FakeAdapter(fail=True))  # degraded, coinbase only
    status = freshness_status(path=path, clock=lambda: NOW)
    assert status["signals_allowed"] is False
    assert status["stale_series"] == [
        "kraken-public:BTC-USD", "kraken-public:ETH-USD"]


def test_loop_backoff_doubles_caps_and_resets():
    outcomes = iter([
        ValueError("keyless_pipeline_unavailable"),
        ValueError("keyless_pipeline_unavailable"),
        {"status": "degraded", "bars_appended": 2},
        {"status": "ok", "bars_appended": 4},
        {"status": "ok", "bars_appended": 0},
    ])

    def fake_ingest():
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    sleeps = []
    result = run_ingest_loop(interval_seconds=10, max_backoff_seconds=50,
                             max_iterations=5, ingest_fn=fake_ingest,
                             sleep_fn=sleeps.append)
    # fail->20, fail->40, degraded->80 capped 50, ok->10, last: no sleep
    assert sleeps == [20, 40, 50, 10]
    assert result["attempts"] == 5 and result["failures"] == 2
    assert result["degraded"] == 1 and result["successes"] == 2
    assert result["bars_appended"] == 6 and result["status"] == "ok"
    assert result["licensed"] is False
    assert result["relay_to_peers_authorized"] is False
    assert result["live_trading_authorized"] is False


def test_loop_with_real_ingest_and_should_stop(tmp_path):
    path = tmp_path / "a.jsonl"
    calls = {"n": 0}

    def fake_ingest():
        calls["n"] += 1
        return ingest(path)

    result = run_ingest_loop(
        interval_seconds=5, max_backoff_seconds=60, max_iterations=None,
        ingest_fn=fake_ingest, sleep_fn=lambda _s: None,
        should_stop=lambda: calls["n"] >= 2)
    assert result["attempts"] == 2 and result["successes"] == 2
    assert result["bars_appended"] == 4  # second pass dedupes


def test_loop_and_freshness_validation():
    for kwargs in ({"interval_seconds": 0},
                   {"interval_seconds": 10, "max_backoff_seconds": 5},
                   {"max_iterations": 0}):
        with pytest.raises(ValueError, match="invalid_keyless_loop_request"):
            run_ingest_loop(ingest_fn=lambda: {"status": "ok"},
                            sleep_fn=lambda _s: None, **kwargs)
    with pytest.raises(ValueError, match="invalid_keyless_freshness_request"):
        freshness_status(max_stale_seconds=0)
    with pytest.raises(ValueError, match="invalid_keyless_freshness_request"):
        freshness_status(providers=("nope",))


def test_freshness_endpoint_fails_closed_and_requires_research_read(
        tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from osiris_api.control_plane.api import router

    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY",
                       base64.b64encode(os.urandom(32)).decode())
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_ID", "identity-master-1")
    monkeypatch.setenv("OSIRIS_CONTROL_MASTER_KEY_VERSION", "1")
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "analyst": "fixture-analyst-token",
        "viewer": "fixture-viewer-token"}))
    monkeypatch.setenv("OSIRIS_KEYLESS_ARCHIVE_PATH",
                       str(tmp_path / "missing.jsonl"))
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = "/control-plane/connections/keyless-freshness"
    assert client.get(url).status_code == 401
    viewer = client.get(
        url, headers={"Authorization": "Bearer fixture-viewer-token"})
    assert viewer.status_code == 403
    response = client.get(
        url, headers={"Authorization": "Bearer fixture-analyst-token"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "unavailable"
    assert data["signals_allowed"] is False and data["fresh"] is False
    assert data["licensed"] is False
    assert data["relay_to_peers_authorized"] is False
    assert data["live_trading_authorized"] is False
