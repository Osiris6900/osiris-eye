"""Tests for spec-path wrappers: data/, network/, risk/, pulse/dep scripts.

No network: fake transports/sockets only. Wrappers must stay honest --
provenance failures are refused, kill switches still gate broadcast,
risk re-exports are the same objects, and nothing enables live trading.
"""
import asyncio
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from osiris_api.data import GlobalNexus, GhostSniffer, verify_provenance
from osiris_api.data.ghost_sniffer import GhostSnifferRefused, parse_frame
from osiris_api.data.global_nexus import GlobalNexusRefused
from osiris_api.data_store import ResearchStore
from osiris_api.global_market_watch import PROVIDER_BINANCE, PROVIDER_FRANKFURTER
from osiris_api.network import P2PBroadcaster, P2PBroadcasterRefused
from osiris_api.observation_outbox import ObservationOutbox
from osiris_api.p2p_ingestion import ENABLE_ENV as INGEST_ENV
from osiris_api.risk import (
    OrderInputValidator,
    RiskEngine,
    RiskLimits,
    check_order,
)
from osiris_api.risk.engine import RiskEngine as EngineViaSpecPath
from osiris_api.risk.input_validator import (
    OrderInputValidator as ValidatorViaSpecPath,
)
from osiris_api.risk_validation.engine import RiskEngine as CanonicalEngine

NOW = datetime(2026, 11, 6, 12, 0, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[3]


def make_observation(provider=PROVIDER_BINANCE, instrument="BTCUSDT"):
    payload = json.dumps({"price": 69000.5}, separators=(",", ":"),
                         sort_keys=True)
    return {
        "schema": "osiris.observation.v1",
        "instrument": instrument,
        "observed_at": NOW.isoformat(),
        "provider": provider,
        "payload": payload,
        "payload_sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }


def fake_transport(url, timeout):
    if "binance.com" in url:
        return json.dumps({"symbol": "BTCUSDT", "lastPrice": "69000.50",
                           "priceChangePercent": "1.25",
                           "volume": "1234.5"}).encode()
    if "frankfurter" in url:
        return json.dumps({"base": "USD", "date": "2026-11-06",
                           "rates": {"EUR": 0.921}}).encode()
    raise RuntimeError("watch_source_unavailable")


class FakeSocket:
    def __init__(self, frames):
        self._frames = list(frames)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, frame):
        pass

    async def recv(self):
        if self._frames:
            return self._frames.pop(0)
        raise ConnectionError("stream_closed")


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProvenanceTests(unittest.TestCase):
    def test_valid_observation_passes(self):
        obs = make_observation()
        self.assertIs(verify_provenance(obs), obs)

    def test_tampered_payload_refused(self):
        obs = make_observation()
        obs["payload"] = json.dumps({"price": 1.0})
        with self.assertRaises(GhostSnifferRefused):
            verify_provenance(obs)

    def test_unknown_provider_and_schema_refused(self):
        with self.assertRaises(GhostSnifferRefused):
            verify_provenance(make_observation(provider="made-up-feed"))
        obs = make_observation()
        obs["schema"] = "osiris.observation.v999"
        with self.assertRaises(GhostSnifferRefused):
            verify_provenance(obs)

    def test_parse_frame_refuses_unknown_provider_and_bad_price(self):
        with self.assertRaises(GhostSnifferRefused):
            parse_frame("made-up-feed", "{}")
        frame = json.dumps({"data": {"e": "24hrMiniTicker", "E": 1,
                                     "s": "BTCUSDT", "c": "0", "v": "1"}})
        with self.assertRaises(GhostSnifferRefused):
            parse_frame(PROVIDER_BINANCE, frame)
        good = json.dumps({"data": {"e": "24hrMiniTicker", "E": 1,
                                    "s": "BTCUSDT", "c": "69001.0",
                                    "v": "1"}})
        self.assertEqual(parse_frame(PROVIDER_BINANCE, good)[0]["price"],
                         69001.0)


class GhostSnifferTests(unittest.TestCase):
    def test_requires_store_and_allowlisted_providers(self):
        with self.assertRaises(GhostSnifferRefused):
            GhostSniffer(None)
        with tempfile.TemporaryDirectory() as tmp:
            store = ResearchStore(str(Path(tmp) / "s.sqlite3"))
            with self.assertRaises(GhostSnifferRefused):
                GhostSniffer(store, watchlist={"made-up-feed": ("BTC",)})

    def test_async_sniff_ingests_via_gates_paper_only(self):
        frame = json.dumps({
            "stream": "btcusdt@miniTicker",
            "data": {"e": "24hrMiniTicker",
                     "E": int(NOW.timestamp() * 1000) - 250,
                     "s": "BTCUSDT", "c": "69001.0", "v": "12.5"}})
        ticks = {"t": 5000.0}

        async def no_sleep(seconds):
            return None

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {INGEST_ENV: "1"}):
            store = ResearchStore(str(Path(tmp) / "s.sqlite3"))
            sniffer = GhostSniffer(
                store, watchlist={PROVIDER_BINANCE: ("BTCUSDT",)})
            result = asyncio.run(sniffer.sniff(
                stream_seconds=5.0, max_messages=1,
                connect=lambda url: FakeSocket([frame]),
                clock=lambda: ticks["t"], sleep=no_sleep,
                now_fn=lambda: NOW))
        self.assertEqual(result["totals"]["ingested"], 1)
        self.assertTrue(result["keyless"])
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_trading_authorized"])
        self.assertFalse(result["live_execution"])


class GlobalNexusTests(unittest.TestCase):
    def test_collect_aggregates_without_fabricating(self):
        nexus = GlobalNexus(watchlist={
            PROVIDER_BINANCE: ("BTCUSDT",),
            PROVIDER_FRANKFURTER: ("EUR",),
        })
        result = nexus.collect(transport=fake_transport, now=NOW)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["by_provider"],
                         {PROVIDER_BINANCE: 1, PROVIDER_FRANKFURTER: 1})
        self.assertEqual(result["by_instrument"],
                         {"BTCUSDT": 1, "USD-EUR": 1})
        for obs in result["observations"]:
            verify_provenance(
                obs, allowed_providers={PROVIDER_BINANCE,
                                        PROVIDER_FRANKFURTER})
        self.assertFalse(result["live_trading_authorized"])

    def test_unknown_source_refused(self):
        with self.assertRaises(GlobalNexusRefused):
            GlobalNexus(watchlist={"made-up-feed": ("BTC",)})

    def test_dead_source_reported_not_invented(self):
        nexus = GlobalNexus(watchlist={PROVIDER_BINANCE: ("BTCUSDT",)})

        def dead(url, timeout):
            raise RuntimeError("watch_source_unavailable")

        result = nexus.collect(transport=dead, now=NOW)
        self.assertEqual(result["observations"], [])
        self.assertEqual(len(result["errors"]), 1)


class BroadcasterTests(unittest.TestCase):
    def test_requires_writer_and_store(self):
        with self.assertRaises(P2PBroadcasterRefused):
            P2PBroadcaster(None)
        lines = []
        broadcaster = P2PBroadcaster(lines.append)
        with self.assertRaises(P2PBroadcasterRefused):
            broadcaster.broadcast_market_cycle()
        with self.assertRaises(P2PBroadcasterRefused):
            broadcaster.enqueue(make_observation())

    def test_kill_switch_still_gates_market_cycle(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {}, clear=True):
            store = ResearchStore(str(Path(tmp) / "s.sqlite3"))
            broadcaster = P2PBroadcaster(lambda line: None, store=store)
            with self.assertRaises(P2PBroadcasterRefused):
                broadcaster.broadcast_market_cycle(
                    transport=fake_transport, now=NOW)

    def test_outbox_enqueue_and_drain(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {INGEST_ENV: "1"}):
            outbox = ObservationOutbox(str(Path(tmp) / "o.sqlite3"))
            lines = []
            broadcaster = P2PBroadcaster(lines.append, outbox=outbox)
            self.assertTrue(broadcaster.enqueue(make_observation()))
            self.assertFalse(broadcaster.enqueue(make_observation()))
            drained = broadcaster.drain_outbox(
                allowed_providers={PROVIDER_BINANCE}, now=NOW)
            self.assertEqual(drained, 1)
            self.assertEqual(json.loads(lines[0])["instrument"], "BTCUSDT")


class RiskPackageTests(unittest.TestCase):
    def test_reexports_are_same_objects(self):
        self.assertIs(RiskEngine, CanonicalEngine)
        self.assertIs(EngineViaSpecPath, CanonicalEngine)
        self.assertIs(ValidatorViaSpecPath, OrderInputValidator)

    def test_legacy_risk_surface_still_works(self):
        self.assertEqual(RiskLimits().max_order_notional, 10000.0)
        approved, _reason = check_order(
            quantity=1.0, price=10.0, current_position_notional=0.0,
            daily_pnl=0.0)
        self.assertTrue(approved)

    def test_engine_fail_closed(self):
        engine = RiskEngine({"stale_data_threshold_seconds": 30})
        order = {"order_id": "o1", "symbol": "BTCUSD", "side": "buy",
                 "quantity": 1.0, "price": 100.0}
        self.assertFalse(engine.check_order(order, 0).allowed)


class ScriptTests(unittest.TestCase):
    def test_run_market_pulse_summary(self):
        pulse = load_script("run_market_pulse")
        nexus = GlobalNexus(watchlist={PROVIDER_BINANCE: ("BTCUSDT",)})
        summary = pulse.run_pulse(nexus=nexus, transport=fake_transport)
        self.assertEqual(summary["fetched"], 1)
        self.assertEqual(summary["by_provider"], {PROVIDER_BINANCE: 1})
        self.assertFalse(summary["live_trading_authorized"])

    def test_dep_audit_wraps_checkers_without_claiming_osv(self):
        audit = load_script("dep_audit")
        calls = []

        def fake_runner(name, argv):
            calls.append((name, argv))
            return {"checker": name, "command": " ".join(argv),
                    "exit_code": 0, "passed": True,
                    "stdout_tail": [], "stderr_tail": []}

        summary = audit.run_audit(runner=fake_runner)
        self.assertTrue(summary["passed"])
        self.assertEqual(summary["osv"], "not_run")
        self.assertFalse(summary["vulnerability_scan_claimed"])
        self.assertEqual(
            [name for name, _ in calls],
            ["check_dependency_inventory", "check_python_lock",
             "check_p2p_known_vulnerable_locks"])
        with self.assertRaises(ValueError):
            audit.run_audit(osv_scan=True, runner=fake_runner)


if __name__ == "__main__":
    unittest.main()
