"""Keyless connection wiring: probe, provenance honesty, fail-closed."""
from datetime import UTC, datetime, timedelta

import pytest

from osiris_api.control_plane.connections import Connections, DEFAULT
from osiris_api.control_plane.database import Database
from osiris_api.keyless_connection import KEYLESS_PROVIDERS, probe_keyless, provenance
from osiris_api.market_gateway import MarketDataGateway


class FakeAdapter:
    mode = "public"

    def __init__(self, bars=None, fail=False):
        self.bars = bars
        self.fail = fail

    def fetch_bars(self, symbol, start, end):
        if self.fail:
            raise RuntimeError("upstream down")
        if self.bars is not None:
            return self.bars
        now = datetime.now(UTC)
        return [{"symbol": symbol, "event_time": (now - timedelta(minutes=1)).isoformat(),
                 "available_at": now.isoformat(), "open": 100.0, "high": 101.0,
                 "low": 99.0, "close": 100.5, "volume": 1.0}]


def gateway_with(provider, adapter):
    gateway = MarketDataGateway()
    _, _, asset, reference = KEYLESS_PROVIDERS[provider]
    gateway.register_adapter(provider, adapter, supported_asset_classes=[asset],
                             entitlement_reference=reference)
    return gateway


@pytest.mark.parametrize("provider", sorted(KEYLESS_PROVIDERS))
def test_probe_connected_only_with_real_bars_and_honest_labels(provider):
    result = probe_keyless(provider, gateway=gateway_with(provider, FakeAdapter()))
    assert result["connected"] is True and result["read_only"] is True
    assert result["access"] == "keyless"
    assert result["licensed"] is False
    assert result["vendor_rights_verified"] is False
    assert result["redistribution_authorized"] is False
    assert result["relay_to_peers_authorized"] is False
    assert result["live_trading_authorized"] is False
    assert result["live_execution"] is False
    assert result["bars_returned"] == 1


def test_probe_fail_closed_on_upstream_failure_and_empty_bars():
    with pytest.raises(ValueError, match="keyless_connection_unavailable"):
        probe_keyless("coinbase-public",
                      gateway=gateway_with("coinbase-public", FakeAdapter(fail=True)))
    with pytest.raises(ValueError, match="keyless_connection_unavailable"):
        probe_keyless("coinbase-public",
                      gateway=gateway_with("coinbase-public", FakeAdapter(bars=[])))
    with pytest.raises(ValueError, match="unsupported_keyless_provider"):
        probe_keyless("not-a-provider")
    with pytest.raises(ValueError, match="unsupported_keyless_provider"):
        provenance("not-a-provider")


def test_connections_test_keyless_ghost_only_and_version_checked(tmp_path):
    gateway = gateway_with("coinbase-public", FakeAdapter())
    service = Connections(Database(str(tmp_path / "c.sqlite3")), environ={},
                          keyless_gateway=gateway)
    result = service.test_keyless(expected_version=0)
    assert result["connected"] is True and result["provider"] == "coinbase-public"
    assert result["version"] == 0
    with pytest.raises(ValueError, match="version_conflict"):
        service.test_keyless(expected_version=9)
    service.save({"mode": "broker", "data_provider": "coinbase-public",
                  "broker": "alpaca-paper"}, expected_version=0)
    with pytest.raises(ValueError, match="ghost_mode_not_selected"):
        service.test_keyless(expected_version=1)


def test_status_carries_keyless_provenance_without_claiming_connection(tmp_path):
    service = Connections(Database(str(tmp_path / "c.sqlite3")), environ={})
    status = service.status()
    assert status["connection_verified"] is False
    assert status["keyless_provenance"]["provider"] == DEFAULT["data_provider"]
    assert status["keyless_provenance"]["licensed"] is False
    assert status["keyless_provenance"]["relay_to_peers_authorized"] is False


def test_gateway_public_fetch_labels_provenance_not_licensed():
    gateway = gateway_with("kraken-public", FakeAdapter())
    now = datetime.now(UTC)
    result = gateway.fetch_bars(
        "kraken-public", "BTC-USD", (now - timedelta(hours=1)).isoformat(),
        now.isoformat(), asset_class="crypto")
    assert result["entitlement"] == "public_data_no_broker_entitlement"
    assert result["provenance"] == {
        "access": "keyless", "licensed": False, "vendor_rights_verified": False,
        "redistribution_authorized": False, "relay_to_peers_authorized": False,
    }
    assert result["live_execution"] is False
