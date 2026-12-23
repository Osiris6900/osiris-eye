"""Safe test-only pure functions wired under systems-a RBAC routes.

delivery_metrics.evaluate_operational_alerts, event_correlation.
cluster_events and keyless_stream_validation.parse_keyless_symbol over
caller-supplied snapshots only: no store read, no persistence, no alert
delivery/retransmission, no licence or redistribution claim, paper-only.
"""
import json

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app

BASE = "/api/v1/intelligence/systems-a"
VIEWER = {"Authorization": "Bearer fixture-viewer-token-a"}
ANALYST = {"Authorization": "Bearer fixture-analyst-token-a"}
SHARED = {"Authorization": "Bearer shared-prod-token-0123456789abcdef"}
ENDPOINTS = ["/delivery-metrics/evaluate-alerts",
             "/event-correlation/cluster", "/keyless-symbol/parse"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENV", "production")
    monkeypatch.setenv("OSIRIS_API_TOKEN",
                       "shared-prod-token-0123456789abcdef")
    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", json.dumps({
        "viewer": "fixture-viewer-token-a",
        "analyst": "fixture-analyst-token-a"}))
    return TestClient(app)


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_viewer_403_before_validation_anonymous_and_shared_401(client, endpoint):
    garbage = {"unexpected": True}
    assert client.post(BASE + endpoint, json=garbage,
                       headers=VIEWER).status_code == 403
    assert client.post(BASE + endpoint, json=garbage).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=SHARED).status_code == 401
    assert client.post(BASE + endpoint, json=garbage,
                       headers=ANALYST).status_code == 422


def _report(**overrides):
    report = {
        "schema": "osiris.delivery_metrics.v1", "generated_at": 1_700_000_000,
        "outbox": {"configured": True, "pending": 150, "quarantined": 2},
        "receipt_ledger": {"configured": True, "pending": 3,
                           "acknowledged": 10, "unconfirmed": 1,
                           "outstanding_examined": 3,
                           "oldest_outstanding_age_seconds": 999},
        "retry_scheduler": {"configured": True, "enabled": True,
                            "counts": {"held": 1, "denied": 0, "expired": 2},
                            "dead_letter": 3},
        "notes": ["local_sqlite_observation_only"],
    }
    report.update(overrides)
    return report


def test_delivery_alerts_evaluated_with_honest_labels(client):
    ok = client.post(BASE + "/delivery-metrics/evaluate-alerts",
                     headers=ANALYST, json={"report": _report()})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert {a["alert"] for a in body["alerts"]} == {
        "outbox_backlog", "quarantined_observations", "stale_pending_receipts",
        "unconfirmed_deliveries", "dead_letter_rows"}
    assert body["alert_count"] == 5
    assert body["metrics_caller_asserted"] is True
    assert body["store_read"] is False
    assert body["alert_delivery_authorized"] is False
    assert body["retransmission_authorized"] is False
    assert body["persisted"] is False
    assert body["live_trading_authorized"] is False
    # Raising every threshold above the snapshot silences the alerts.
    quiet = client.post(BASE + "/delivery-metrics/evaluate-alerts",
                        headers=ANALYST, json={
                            "report": _report(), "outbox_pending_threshold": 200,
                            "quarantine_threshold": 5,
                            "pending_receipt_age_seconds": 3600,
                            "unconfirmed_threshold": 5,
                            "dead_letter_threshold": 5})
    assert quiet.json()["alerts"] == []
    # Unconfigured sections are a valid, alert-free snapshot.
    empty = _report(outbox={"configured": False},
                    receipt_ledger={"configured": False},
                    retry_scheduler={"configured": True, "enabled": False})
    assert client.post(BASE + "/delivery-metrics/evaluate-alerts",
                       headers=ANALYST,
                       json={"report": empty}).json()["alerts"] == []


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("outbox"),                                  # missing section
    lambda r: r.update(schema="other"),                         # wrong schema
    lambda r: r["outbox"].pop("pending"),                       # KeyError shape
    lambda r: r["outbox"].update(pending=True),                 # bool count
    lambda r: r["outbox"].update(pending=10**400),              # huge int
    lambda r: r["outbox"].update(extra=1),                      # unknown field
    lambda r: r["receipt_ledger"].update(
        oldest_outstanding_age_seconds="old"),
    lambda r: r["retry_scheduler"].update(dead_letter=99),      # inconsistent
    lambda r: r.update(generated_at=-1),
])
def test_delivery_report_strictly_validated_never_500(client, mutate):
    report = _report()
    mutate(report)
    assert client.post(BASE + "/delivery-metrics/evaluate-alerts",
                       headers=ANALYST,
                       json={"report": report}).status_code == 422
    assert client.post(BASE + "/delivery-metrics/evaluate-alerts",
                       headers=ANALYST, json={
                           "report": _report(),
                           "outbox_pending_threshold": 10**400}
                       ).status_code == 422


def _events():
    return [
        {"kind": "severestorms", "title": "Hurricane Example",
         "latitude": 25.0, "longitude": -80.0,
         "event_time": "2026-11-08T10:00:00+00:00", "source": "nasa_eonet_v3"},
        {"kind": "marine_alert", "title": "Hurricane Warning",
         "latitude": 25.4, "longitude": -80.3,
         "event_time": "2026-11-08T10:30:00+00:00",
         "source": "nws_weather_gov_alerts"},
        {"kind": "geomagnetic", "title": "Kp 6 storm",
         "event_time": "2026-11-08T10:00:00+00:00", "source": "noaa_swpc"},
    ]


def test_event_correlation_clusters_with_honest_labels(client):
    ok = client.post(BASE + "/event-correlation/cluster", headers=ANALYST,
                     json={"events": _events(), "window_hours": 24})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["cluster_count"] == 2 and body["multi_sense_clusters"] == 1
    assert body["events_submitted"] == 3
    assert body["events_caller_asserted"] is True
    assert body["store_scanned"] is False
    assert body["market_impact_proven"] is False
    assert body["persisted"] is False
    assert body["live_trading_authorized"] is False


@pytest.mark.parametrize("payload", [
    {"events": []},
    {"events": _events() * 100},                      # >200: reject, not drop
    {"events": _events(), "window_hours": 0},
    {"events": _events(), "window_hours": 169},
    {"events": _events(), "window_hours": True},
    {"events": [{"kind": "not_a_kind",
                 "event_time": "2026-11-08T10:00:00+00:00"}]},
    {"events": [{"kind": "wildfires",
                 "event_time": "2026-11-08T10:00:00"}]},       # naive time
    {"events": [{"kind": "wildfires", "event_time": "not-a-time"}]},
    {"events": [{"kind": "wildfires", "latitude": 10.0,
                 "event_time": "2026-11-08T10:00:00+00:00"}]},  # lon missing
    {"events": [{"kind": "wildfires", "latitude": 10**400, "longitude": 0,
                 "event_time": "2026-11-08T10:00:00+00:00"}]},  # huge int
    {"events": [{"kind": "wildfires", "title": "x" * 241,
                 "event_time": "2026-11-08T10:00:00+00:00"}]},
    {"events": [{"kind": "wildfires", "surprise": 1,
                 "event_time": "2026-11-08T10:00:00+00:00"}]},
    {"events": ["not-an-object"]},
])
def test_event_correlation_rejects_malformed_never_drops(client, payload):
    assert client.post(BASE + "/event-correlation/cluster", headers=ANALYST,
                       json=payload).status_code == 422


def test_keyless_symbol_parse_with_honest_labels(client):
    ok = client.post(BASE + "/keyless-symbol/parse", headers=ANALYST, json={
        "provider": "binance-public", "provider_symbol": "BTCUSDT"})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    # USDT is never conflated with USD.
    assert (body["base"], body["quote"], body["asset_class"]) == (
        "BTC", "USDT", "crypto")
    assert body["licensed"] is False
    assert body["redistribution_authorized"] is False
    assert body["relay_to_peers_authorized"] is False
    assert body["instrument_master_checked"] is False
    assert body["mapping_persisted"] is False
    assert body["live_trading_authorized"] is False
    # Stooq suffix proves no currency: quote stays honestly null.
    stooq = client.post(BASE + "/keyless-symbol/parse", headers=ANALYST, json={
        "provider": "stooq-daily", "provider_symbol": "SPY.US"})
    assert stooq.json()["quote"] is None
    assert stooq.json()["quote_currency_proven"] is False


@pytest.mark.parametrize("payload", [
    {"provider": "coinbase-public", "provider_symbol": "btc-usd"},
    {"provider": "coinbase-public", "provider_symbol": " BTC-USD"},
    {"provider": "not-a-provider", "provider_symbol": "BTC-USD"},
    {"provider": "kraken-public", "provider_symbol": "BTC-USDT"},
    {"provider": "coinbase-public", "provider_symbol": "BTC-USD", "extra": 1},
    {"provider": "coinbase-public"},
    {"provider": 7, "provider_symbol": "BTC-USD"},
    {"provider": "coinbase-public", "provider_symbol": "X" * 65},
])
def test_keyless_symbol_parse_strict(client, payload):
    assert client.post(BASE + "/keyless-symbol/parse", headers=ANALYST,
                       json=payload).status_code == 422
