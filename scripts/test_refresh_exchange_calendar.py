#!/usr/bin/env python3
"""CLI tests for scripts/refresh_exchange_calendar.py.

The calendar library is covered by services/quant-api/tests/
test_calendar_refresh.py, but the operator CLI itself was referenced by no
workflow, verify_all check, or test. These tests exercise the CLI surface
only: --check validates the seeded calendar without writing, and
--derive-xnys prints a labelled rule-derived fragment without applying it.
Nothing here is licensed vendor data and no gate is promoted.
"""
import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "refresh_exchange_calendar.py"
CALENDAR = (
    ROOT / "services" / "quant-api" / "src" / "osiris_api"
    / "exchange_holiday_calendar.json"
)


def run_cli(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT, capture_output=True, text=True, timeout=60, check=False,
    )


class RefreshExchangeCalendarCliTests(unittest.TestCase):
    def test_check_validates_seeded_calendar_without_writing(self):
        before = hashlib.sha256(CALENDAR.read_bytes()).hexdigest()
        result = run_cli("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("calendar valid", result.stdout)
        self.assertEqual(
            hashlib.sha256(CALENDAR.read_bytes()).hexdigest(), before)

    def test_derive_xnys_is_labelled_rule_derived_and_not_applied(self):
        before = hashlib.sha256(CALENDAR.read_bytes()).hexdigest()
        result = run_cli("--derive-xnys", "2028")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        fragment = json.loads(result.stdout)
        sources = fragment["sources"]
        self.assertTrue(sources)
        for source in sources.values():
            self.assertEqual(
                source["kind"], "rule_derived_public_schedule")
        self.assertIn("not licensed", json.dumps(fragment).lower())
        self.assertEqual(
            hashlib.sha256(CALENDAR.read_bytes()).hexdigest(), before)

    def test_ingest_missing_file_fails_closed_without_writing(self):
        before = hashlib.sha256(CALENDAR.read_bytes()).hexdigest()
        result = run_cli("--ingest", str(ROOT / "does-not-exist.json"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            hashlib.sha256(CALENDAR.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
