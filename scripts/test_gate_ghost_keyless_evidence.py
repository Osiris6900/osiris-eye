"""Tests for gate ghost-keyless evidence prep (fail-closed, T09 honest).

Fixtures are synthetic local archives built in a temp dir; they claim
nothing about real entitlements. Keyless data must never satisfy T09.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))

import gate_ghost_keyless_evidence as gate_evidence  # noqa: E402
from osiris_api.keyless_connection import provenance  # noqa: E402
from osiris_api.keyless_pipeline import (  # noqa: E402
    GENESIS_HASH, SCHEMA, _canonical, _record_hash,
)

NOW = datetime(2026, 12, 23, 0, 30, tzinfo=UTC)
LABELS = {
    "access": "keyless", "licensed": False,
    "vendor_rights_verified": False, "redistribution_authorized": False,
    "relay_to_peers_authorized": False, "live_trading_authorized": False,
}


def write_archive(path: Path, *, age_seconds: int = 60) -> None:
    previous = GENESIS_HASH
    lines = []
    for provider in ("coinbase-public", "kraken-public"):
        for symbol in ("BTC-USD", "ETH-USD"):
            event = NOW - timedelta(seconds=age_seconds)
            record = {
                "schema": SCHEMA, "provider": provider,
                "ingested_at": NOW.isoformat(),
                "bar": {"symbol": symbol, "event_time": event.isoformat(),
                        "available_at": NOW.isoformat(), "open": 100.0,
                        "high": 101.0, "low": 99.0, "close": 100.5,
                        "volume": 1.0},
                "provenance": provenance(provider),
                **LABELS, "prev_hash": previous,
            }
            record["record_hash"] = _record_hash(record)
            previous = record["record_hash"]
            lines.append(_canonical(record))
    path.write_bytes(b"\n".join(lines) + b"\n")


def ghost_payload(*, price_b: str = "100.60") -> dict:
    now_ms = int(NOW.timestamp() * 1000)
    return {
        "schema": "osiris.ghost-public-trade-consistency.v1",
        "symbol": "BTC-USD",
        "observations": [
            {"source": "coinbase-public", "symbol": "BTC-USD",
             "price": "100.50", "exchange_ms": now_ms - 1000,
             "received_ms": now_ms - 500, "transport_authenticated": True},
            {"source": "kraken-public", "symbol": "BTC-USD",
             "price": price_b, "exchange_ms": now_ms - 1000,
             "received_ms": now_ms - 500, "transport_authenticated": True},
        ],
    }


class GateGhostKeylessEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.archive = Path(self.tmp.name) / "archive.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, **kwargs):
        return gate_evidence.build_evidence(
            archive=self.archive, clock=lambda: NOW, **kwargs)

    def test_fresh_consistent_prep_ready_but_t09_remaining(self):
        write_archive(self.archive)
        result = self.build(ghost_payload=ghost_payload())
        self.assertEqual(result["status"], "evidence_prep_ready")
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["keyless_archive"]["fresh"])
        self.assertEqual(result["ghost_consistency"]["status"], "consistent")
        # Honesty: prep only, no gate promoted, T09 stays Remaining.
        self.assertTrue(result["evidence_prep_only"])
        self.assertFalse(result["acceptance_satisfied"])
        self.assertFalse(result["gate_promotion"])
        self.assertEqual(result["t09_status"], "Remaining")
        self.assertEqual(result["gates"]["T09"],
                         {"status": "Remaining",
                          "acceptance_satisfied": False})
        self.assertFalse(result["licensed"])
        self.assertFalse(result["redistribution_authorized"])
        self.assertFalse(result["relay_to_peers_authorized"])
        self.assertFalse(result["live_trading_authorized"])

    def test_stale_archive_not_ready(self):
        write_archive(self.archive, age_seconds=3600)
        result = self.build()
        self.assertEqual(result["status"], "not_ready")
        self.assertIn("keyless_archive_stale", result["errors"])
        self.assertFalse(result["keyless_archive"]["signals_allowed"])
        self.assertEqual(result["t09_status"], "Remaining")

    def test_missing_archive_unavailable_not_faked(self):
        result = self.build()
        self.assertEqual(result["status"], "not_ready")
        self.assertIn("keyless_archive_unavailable", result["errors"])
        self.assertFalse(result["keyless_archive"]["available"])
        self.assertIsNone(result["keyless_archive"]["archive_head_hash"])

    def test_broken_chain_rejected(self):
        write_archive(self.archive)
        lines = self.archive.read_bytes().splitlines()
        record = json.loads(lines[0])
        record["bar"]["close"] = 999999.0  # tamper without resealing
        lines[0] = json.dumps(record).encode()
        self.archive.write_bytes(b"\n".join(lines) + b"\n")
        result = self.build()
        self.assertEqual(result["status"], "not_ready")
        self.assertIsNone(result["keyless_archive"])
        self.assertTrue(any(e.startswith("keyless_archive_rejected:")
                            for e in result["errors"]))

    def test_licence_claim_rejected_not_laundered(self):
        write_archive(self.archive)
        payload = ghost_payload()
        payload["licensed"] = True
        result = self.build(ghost_payload=payload)
        self.assertEqual(result["status"], "not_ready")
        self.assertTrue(any(
            e.startswith("licence_or_rights_claim_rejected:")
            for e in result["errors"]))
        self.assertFalse(result["licensed"])
        self.assertEqual(result["t09_status"], "Remaining")

    def test_divergent_ghost_prices_rejected(self):
        write_archive(self.archive)
        result = self.build(ghost_payload=ghost_payload(price_b="200.00"))
        self.assertEqual(result["status"], "not_ready")
        self.assertTrue(any(e.startswith("ghost_consistency_rejected:")
                            for e in result["errors"]))


if __name__ == "__main__":
    unittest.main()
