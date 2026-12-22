"""Keyless pipeline: ingest -> hash-chained archive -> dashboard summary."""
from datetime import UTC, datetime, timedelta

import pytest

from osiris_api.keyless_connection import KEYLESS_PROVIDERS
from osiris_api.keyless_pipeline import (
    archive_summary,
    ingest_keyless,
    read_archive,
)
from osiris_api.market_gateway import MarketDataGateway

NOW = datetime(2026, 12, 22, 17, 0, tzinfo=UTC)


class FakeAdapter:
    mode = "public"

    def __init__(self, fail=False, bars=2):
        self.fail, self.bars = fail, bars

    def fetch_bars(self, symbol, start, end):
        if self.fail:
            raise RuntimeError("upstream down")
        return [{"symbol": symbol,
                 "event_time": (NOW - timedelta(minutes=5 * (i + 1))).isoformat(),
                 "available_at": NOW.isoformat(),
                 "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i,
                 "close": 100.5 + i, "volume": 1.0}
                for i in range(self.bars)]


def gateway(adapters):
    gw = MarketDataGateway()
    for provider, adapter in adapters.items():
        _, _, asset, reference = KEYLESS_PROVIDERS[provider]
        gw.register_adapter(provider, adapter, supported_asset_classes=[asset],
                            entitlement_reference=reference)
    return gw


def both_ok():
    return gateway({"coinbase-public": FakeAdapter(), "kraken-public": FakeAdapter()})


def test_ingest_archives_both_providers_with_honest_labels(tmp_path):
    path = tmp_path / "archive.jsonl"
    result = ingest_keyless(path=path, gateway=both_ok(), clock=lambda: NOW)
    assert result["status"] == "ok" and result["failures"] == {}
    assert result["bars_appended"] == 8  # 2 providers x 2 symbols x 2 bars
    assert result["licensed"] is False
    assert result["redistribution_authorized"] is False
    assert result["relay_to_peers_authorized"] is False
    assert result["live_trading_authorized"] is False
    records = read_archive(path)
    assert len(records) == 8
    assert all(r["licensed"] is False and r["provenance"]["licensed"] is False
               for r in records)
    summary = archive_summary(path=path)
    assert summary["available"] is True and summary["chain_verified"] is True
    assert summary["records"] == 8 and summary["licensed"] is False
    assert {s["provider"] for s in summary["series"]} == {
        "coinbase-public", "kraken-public"}
    assert all(s["bars"] == 2 for s in summary["series"])


def test_reingest_dedupes_and_chain_continues(tmp_path):
    path = tmp_path / "archive.jsonl"
    ingest_keyless(path=path, gateway=both_ok(), clock=lambda: NOW)
    again = ingest_keyless(path=path, gateway=both_ok(), clock=lambda: NOW)
    assert again["bars_appended"] == 0 and again["archive_records"] == 8


def test_one_provider_down_is_degraded_not_faked(tmp_path):
    path = tmp_path / "archive.jsonl"
    gw = gateway({"coinbase-public": FakeAdapter(),
                  "kraken-public": FakeAdapter(fail=True)})
    result = ingest_keyless(path=path, gateway=gw, clock=lambda: NOW)
    assert result["status"] == "degraded"
    assert result["failures"] == {"kraken-public": ["BTC-USD", "ETH-USD"]}
    assert result["bars_appended"] == 4


def test_all_providers_down_fails_closed_and_writes_nothing(tmp_path):
    path = tmp_path / "archive.jsonl"
    gw = gateway({"coinbase-public": FakeAdapter(fail=True),
                  "kraken-public": FakeAdapter(fail=True)})
    with pytest.raises(ValueError, match="keyless_pipeline_unavailable"):
        ingest_keyless(path=path, gateway=gw, clock=lambda: NOW)
    assert not path.exists()


def test_tampered_archive_breaks_verification(tmp_path):
    path = tmp_path / "archive.jsonl"
    ingest_keyless(path=path, gateway=both_ok(), clock=lambda: NOW)
    lines = path.read_text().splitlines()
    assert '"close":' in lines[0]
    lines[0] = lines[0].replace('"close":101.5', '"close":999.5')
    path.write_text("\n".join(lines) + "\n")
    with pytest.raises(ValueError, match="keyless_archive_chain_broken"):
        read_archive(path)
    with pytest.raises(ValueError, match="keyless_archive_chain_broken"):
        archive_summary(path=path)


def test_missing_archive_summary_is_honest_empty(tmp_path):
    summary = archive_summary(path=tmp_path / "none.jsonl", clock=lambda: NOW)
    assert summary["available"] is False and summary["records"] == 0
    # Expected series are named as missing/stale, never invented as data.
    assert len(summary["series"]) == 4
    assert all(s["bars"] == 0 and s["latest_close"] is None
               and s["usable_close"] is None and s["stale"]
               for s in summary["series"])
    assert summary["freshness_status"] == "unavailable"
    assert summary["signals_allowed"] is False
    assert summary["licensed"] is False


def test_invalid_requests_refused(tmp_path):
    with pytest.raises(ValueError, match="unsupported_keyless_provider"):
        ingest_keyless(providers=("nope",), path=tmp_path / "a.jsonl",
                       gateway=both_ok(), clock=lambda: NOW)
    with pytest.raises(ValueError, match="invalid_keyless_pipeline_request"):
        ingest_keyless(hours=999, path=tmp_path / "a.jsonl",
                       gateway=both_ok(), clock=lambda: NOW)
