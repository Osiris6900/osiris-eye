"""R4 quant hunt regressions: fabricated health, calendar holidays,
malformed-input 500s, XML entity expansion, adapter range/validation,
experiment-registry races, cache bounds, attestation ambiguity."""
import json
import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from osiris_api.main import app
from osiris_api.prod_services import calendar_service, experiment_service
from osiris_api.prod_services import liquidity_service

client = TestClient(app, raise_server_exceptions=False)

_ANALYST = {"Authorization": "Bearer fixture-analyst-token-rbac41"}


def _analyst_headers(monkeypatch, tmp_path):
    """research-read role auth for the RBAC-gated GET routes."""
    import json as _json

    monkeypatch.setenv("OSIRIS_CONTROL_DB", str(tmp_path / "control.sqlite3"))
    monkeypatch.setenv("OSIRIS_ADMIN_TOKENS", _json.dumps(
        {"analyst": "fixture-analyst-token-rbac41"}))
    return _ANALYST



# --- fabricated health -------------------------------------------------

def test_prod_command_health_get_is_unknown_not_fabricated_ok(monkeypatch, tmp_path):
    response = client.get("/prod-services/command/health",
                          headers=_analyst_headers(monkeypatch, tmp_path))
    assert response.status_code == 503
    body = response.json()
    assert body["overall_status"] == "unknown"
    assert body["healthy"] is None
    assert body["live_trading_authorized"] is False


def test_prod_command_health_post_aggregates_caller_supplied_only():
    response = client.post("/prod-services/command/health", json={
        "services": [{"name": "a", "status": "ok"},
                     {"name": "b", "status": "down"}]})
    assert response.status_code == 200
    body = response.json()
    assert body["overall_status"] == "degraded"
    assert body["source"] == "caller_supplied"
    assert body["independently_verified"] is False
    assert client.post("/prod-services/command/health",
                       json={}).status_code == 422
    assert client.post("/prod-services/command/health",
                       json={"services": []}).status_code == 422


def test_research_lab_command_snapshot_get_is_unknown(monkeypatch, tmp_path):
    response = client.get("/research-lab/command/snapshot",
                          headers=_analyst_headers(monkeypatch, tmp_path))
    assert response.status_code == 503
    assert response.json()["overall_status"] == "unknown"
    ok = client.post("/research-lab/command/snapshot",
                     json={"modules": {"api": "ok", "p2p": "down"}})
    assert ok.status_code == 200
    assert ok.json()["overall_status"] == "degraded"
    assert ok.json()["independently_verified"] is False


def test_health_status_is_earned_not_hardcoded(monkeypatch):
    from osiris_api import main
    from osiris_api.control_plane import clock

    monkeypatch.setattr(clock, "current_clock_health",
                        lambda: {"status": "degraded"})
    # main.health imports current_clock_health at call time from the module.
    body = client.get("/health").json()
    assert body["status"] == "degraded"
    assert body["live_execution"] is False
    assert main.store.probe() is True


def test_store_probe_fails_for_missing_file_without_creating_it(tmp_path):
    from osiris_api.data_store import ResearchStore

    store = ResearchStore(str(tmp_path / "s.sqlite3"))
    assert store.probe() is True
    (tmp_path / "s.sqlite3").unlink()
    assert store.probe() is False
    assert not (tmp_path / "s.sqlite3").exists()


# --- calendar ----------------------------------------------------------

def test_next_open_skips_seeded_christmas_holiday():
    # 2026-12-24 is Thursday; 25th is the seeded XNYS Christmas holiday,
    # 26-27 weekend, so next open is Monday 28th. The old empty-holiday
    # path answered the 25th.
    out = calendar_service.next_open_day_seeded(date(2026, 12, 24), "XNYS")
    assert out["next_open"] == "2026-12-28"
    assert out["holidays_source"] == "seeded_exchange_holiday_calendar"
    assert out["live_trading_authorized"] is False


def test_next_open_fails_closed_outside_coverage_and_unknown_venue(monkeypatch, tmp_path):
    # Coverage end moves as the seeded calendar is refreshed (#623
    # extended XNYS through 2027); derive the out-of-range date from
    # the calendar itself so the fail-closed assertion stays exact.
    from osiris_api.exchange_holiday_calendar import calendar
    coverage_end = calendar()["venues"]["XNYS"]["end"]
    with pytest.raises(ValueError, match="out_of_range"):
        calendar_service.next_open_day_seeded(coverage_end, "XNYS")
    with pytest.raises(ValueError, match="unavailable"):
        calendar_service.next_open_day_seeded(date(2026, 6, 1), "XXXX")
    headers = _analyst_headers(monkeypatch, tmp_path)
    response = client.get("/prod-services/calendar/next-open",
                          params={"exchange": "XNYS", "on": "2026-12-24"},
                          headers=headers)
    assert response.status_code == 200
    assert response.json()["next_open"] == "2026-12-28"
    assert client.get("/prod-services/calendar/next-open",
                      params={"exchange": "XXXX"},
                      headers=headers).status_code == 503
    assert client.get("/prod-services/calendar/next-open",
                      params={"on": "not-a-date"},
                      headers=headers).status_code == 422


def test_holiday_calendar_json_is_packaged():
    import pathlib
    pyproject = (pathlib.Path(__file__).resolve().parents[1]
                 / "pyproject.toml").read_text()
    assert "exchange_holiday_calendar.json" in pyproject


# --- malformed input must be 422, never 500 ----------------------------

@pytest.mark.parametrize("path,payload", [
    ("/platform/incidents/assess", {"checks": "x"}),
    ("/platform/incidents/assess", {"checks": [1]}),
    ("/platform/sre/health", {"services": "x"}),
    ("/platform/sre/health", {"services": [1]}),
    ("/research/events/calendar-audit", {"events": "x"}),
    ("/research/events/calendar-audit", {"events": [1]}),
    ("/research/knowledge-graph/audit", {"nodes": [1], "edges": [2]}),
    ("/research/knowledge-graph/audit", {"nodes": "x", "edges": "y"}),
    ("/research/market/replay", {"events": [{"a": 1}]}),
    ("/research/news/audit", {"items": "x"}),
    ("/research/options/greeks-aggregate", {"positions": [1, 2]}),
    ("/surveillance/trades/analyze", {"events": [1]}),
])
def test_malformed_payloads_are_422_not_500(path, payload):
    assert client.post(path, json=payload).status_code == 422


# --- XML entity expansion ----------------------------------------------

def test_xml_doctype_rejected_in_watch_parsers():
    from osiris_api import frontier_watch, ocean_watch

    bomb = (b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "xxxxxxxxxx">'
            b'<!ENTITY b "&a;&a;&a;&a;&a;">]><r>&b;</r>')
    for module in (frontier_watch, ocean_watch):
        with pytest.raises(ValueError, match="xml_doctype_rejected"):
            module._parse_xml(bomb)
        root = module._parse_xml(b"<rss><channel><item/></channel></rss>")
        assert root.tag == "rss"


# --- model artifact shape ----------------------------------------------

def test_predict_artifact_rejects_malformed_shape():
    from osiris_api.control_plane.models import ModelService

    good = {"coefficients": [1.0, 2.0], "mean": [0.0], "scale": [1.0]}
    assert ModelService.predict_artifact(good, [3.0]) == 7.0
    for bad in (
        {"coefficients": [1.0, 2.0, 3.0], "mean": [0.0], "scale": [1.0]},
        {"coefficients": [1.0, 2.0], "mean": [0.0], "scale": [0.0]},
        {"coefficients": [1.0, float("nan")], "mean": [0.0], "scale": [1.0]},
        {"coefficients": [1.0, 2.0], "mean": [0.0]},
        {"mean": [0.0], "scale": [1.0], "coefficients": "x"},
        None,
    ):
        with pytest.raises(ValueError):
            ModelService.predict_artifact(bad, [3.0])


# --- public adapters: range, duplicates, finite, caps ------------------

def _csv_transport(monkeypatch, module, body: bytes):
    monkeypatch.setattr(module, "_get", lambda url, timeout=8.0: body)


def test_stooq_adapter_drops_out_of_window_and_rejects_duplicates(monkeypatch):
    from osiris_api import public_market_data as pmd

    body = (b"Date,Open,High,Low,Close,Volume\n"
            b"2026-01-01,10,11,9,10,100\n"
            b"2026-01-02,10,11,9,10,100\n"
            b"2027-06-01,10,11,9,10,100\n")  # after end: lookahead row
    _csv_transport(monkeypatch, pmd, body)
    bars = pmd.StooqDailyMarketDataAdapter().fetch_bars(
        "aapl.us", "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z")
    assert [b["event_time"][:10] for b in bars] == ["2026-01-01", "2026-01-02"]

    dup = (b"Date,Open,High,Low,Close,Volume\n"
           b"2026-01-01,10,11,9,10,100\n2026-01-01,10,11,9,10,100\n")
    _csv_transport(monkeypatch, pmd, dup)
    with pytest.raises(ValueError, match="duplicate"):
        pmd.StooqDailyMarketDataAdapter().fetch_bars(
            "aapl.us", "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z")
    with pytest.raises(ValueError):
        pmd.StooqDailyMarketDataAdapter().fetch_bars(
            None, "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z")
    with pytest.raises(ValueError):
        pmd.StooqDailyMarketDataAdapter(timeout_seconds=True)


def test_global_adapters_validate_values_and_cap_reads(monkeypatch):
    from osiris_api import global_public_market_data as gpd

    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def read(self, n=-1):
            return self.body if n < 0 else self.body[:n]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    nan_csv = (b"Date,Open,High,Low,Close,Volume\n"
               b"2026-01-01,nan,11,9,10,100\n")
    monkeypatch.setattr(gpd, "urlopen",
                        lambda req, timeout=8.0: FakeResponse(nan_csv))
    with pytest.raises(ValueError):
        gpd.StooqDailyEquityAdapter().fetch_bars(
            "aapl.us", "2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z")

    huge = b"x" * (gpd.MAX_RESPONSE_BYTES + 10)
    monkeypatch.setattr(gpd, "urlopen",
                        lambda req, timeout=8.0: FakeResponse(huge))
    with pytest.raises((ValueError, RuntimeError)):
        gpd.BinancePublicSpotAdapter().fetch_bars(
            "BTCUSDT", "2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z")


# --- experiment registry races / leakage --------------------------------

def test_experiment_registry_concurrent_writers_lose_nothing(tmp_path):
    path = str(tmp_path / "e.json")
    errors = []

    def write(i):
        try:
            experiment_service.ProductionExperimentRegistry(path).record(
                {"seed": i}, {"sharpe": float(i)}, "op")
        except Exception as exc:  # noqa: BLE001 - collected and asserted
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    reloaded = experiment_service.ProductionExperimentRegistry(path)
    assert len(reloaded.list()) == 16


def test_experiment_registry_immutable_under_concurrent_conflict(tmp_path):
    path = str(tmp_path / "e.json")
    outcomes = []

    def write(metric):
        try:
            experiment_service.ProductionExperimentRegistry(path).record(
                {"lr": 0.1}, {"sharpe": metric}, "op")
            outcomes.append("ok")
        except ValueError:
            outcomes.append("rejected")

    threads = [threading.Thread(target=write, args=(m,))
               for m in (1.0, 2.0, 3.0, 4.0)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("ok") == 1
    assert outcomes.count("rejected") == 3


def test_experiment_store_corrupt_error_hides_path(tmp_path):
    path = tmp_path / "secret-dir" / "e.json"
    path.parent.mkdir()
    path.write_text("{corrupt")
    with pytest.raises(ValueError) as excinfo:
        experiment_service.ProductionExperimentRegistry(str(path))
    assert "secret-dir" not in str(excinfo.value)


# --- liquidity cache bounds / numeric edges -----------------------------

def test_liquidity_cache_is_bounded_and_rejects_nonfinite_result():
    liquidity_service._cache.clear()
    for i in range(liquidity_service._MAX_CACHE_ENTRIES + 50):
        liquidity_service.amihud_with_cache([0.01 + i * 1e-9], [100.0])
    assert len(liquidity_service._cache) <= \
        liquidity_service._MAX_CACHE_ENTRIES
    with pytest.raises(ValueError):
        liquidity_service.amihud_with_cache([1e308], [1e-308])
    with pytest.raises(ValueError):
        liquidity_service.amihud_with_cache(["0.01"], [100.0])
    with pytest.raises(ValueError):
        liquidity_service.amihud_with_cache([10 ** 400], [100.0])


# --- integration gate ambiguity / coercion ------------------------------

def test_integration_gate_rejects_separator_and_coerced_numbers():
    from pydantic import ValidationError

    from osiris_api.integration_gate import ResearchIntent, VerifiedObservation

    base = {"available_at": "2026-01-01T00:00:00Z",
            "event_time": "2026-01-01T00:00:00Z", "price": 1.0}
    with pytest.raises(ValidationError):
        VerifiedObservation(source="a|b", **base)
    with pytest.raises(ValidationError):
        VerifiedObservation(source="peer", **{**base, "price": True})
    with pytest.raises(ValidationError):
        ResearchIntent(model_id="m|x", instrument="AAPL", quantity=1, max_notional=10)
    with pytest.raises(ValidationError):
        ResearchIntent(model_id="m", instrument="AAPL", quantity="2", max_notional=10)
    with pytest.raises(ValidationError):
        ResearchIntent(model_id="m", instrument="A|B", quantity=1,
                       max_notional=10)
    assert ResearchIntent(model_id="m", instrument="AAPL", quantity=2,
                          max_notional=10).quantity == 2.0


def test_short_bearer_tokens_fail_closed(monkeypatch):
    from osiris_api.admin_centre import AdminAuth

    short = AdminAuth.from_environment(
        {"OSIRIS_ADMIN_TOKENS": json.dumps({"viewer": "only-12-char"})})
    assert short.configured is False
    ok = AdminAuth.from_environment(
        {"OSIRIS_ADMIN_TOKENS": json.dumps({"viewer": "aB3xY9zQ7wE5rT8u"})})  # strong; main rejects weak tokens
    assert ok.configured is True

    monkeypatch.setenv("OSIRIS_API_TOKEN", "short")
    response = client.post("/research/portfolio/weights",
                           json={"volatilities": [0.1, 0.2]},
                           headers={"Authorization": "Bearer short"})
    assert response.status_code == 503
