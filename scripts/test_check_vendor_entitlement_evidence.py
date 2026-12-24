"""Tests for fail-closed market-data vendor rights metadata."""
from __future__ import annotations

from datetime import date
import unittest
from check_vendor_entitlement_evidence import validate


def example():
    return {
        "schema": "osiris.vendor-entitlement-evidence.v1",
        "vendor": "EXAMPLE — not a real contract",
        "contract_reference": "SAMPLE-ONLY",
        "reviewer": "EXAMPLE-ONLY",
        "reviewed_on": "2026-11-01",
        "expires_on": "2027-11-01",
        "permitted_uses": ["internal_research", "paper_trading"],
        "instruments": ["BTC-USD"],
        "evidence_url": "https://example.invalid/sample-only",
        "evidence_sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
        "vendor_countersignature_verified": False,
    }


class VendorEvidenceTests(unittest.TestCase):
    def test_malformed_https_urls_are_rejected(self):
        for url in ("https://[broken", "https://example.invalid:wrong/report",
                    "https://example.invalid:99999/report"):
            with self.subTest(url=url):
                data = example()
                data["evidence_url"] = url
                self.assertIn("invalid_evidence_url",
                              validate(data, as_of=date(2026, 11, 11))["errors"])

    def test_metadata_never_authorizes_live_feed(self):
        result = validate(example(), as_of=date(2026, 11, 11))
        self.assertTrue(result["metadata_valid"])
        self.assertFalse(result["vendor_rights_verified"])
        self.assertFalse(result["live_feed_authorized"])
        self.assertFalse(result["redistribution_authorized"])
        self.assertFalse(result["t09_accepted"])

    def test_invalid_or_expired_evidence_rejected(self):
        for field, value in (
            ("reviewed_on", "2027-01-01"),
            ("expires_on", "2026-10-01"),
            ("evidence_sha256", "wrong"),
            ("evidence_url", "http://example.invalid"),
            ("permitted_uses", ["paper_trading", "paper_trading"]),
            ("permitted_uses", ["all_uses"]),
            ("instruments", []),
            ("vendor", ""),
            ("vendor_countersignature_verified", "yes"),
        ):
            with self.subTest(field=field):
                data = example()
                data[field] = value
                self.assertFalse(validate(data, as_of=date(2026, 11, 11))["metadata_valid"])

    def test_claimed_countersignature_is_not_independent_verification(self):
        data = example()
        data["vendor_countersignature_verified"] = True
        result = validate(data, as_of=date(2026, 11, 11))
        self.assertTrue(result["metadata_valid"])
        self.assertFalse(result["vendor_rights_verified"])



    def test_filler_digest_and_self_review_rejected(self):
        for digest in ("0" * 64, "ab" * 32):
            data = example(); data["evidence_sha256"] = digest
            self.assertFalse(validate(data, as_of=date(2026, 11, 11))
                             ["metadata_valid"], digest)
        data = example()
        data["reviewer"] = data["vendor"].lower()
        self.assertIn("reviewer_is_vendor",
                      validate(data, as_of=date(2026, 11, 11))["errors"])

    def test_split_instruments_and_local_evidence_rejected(self):
        data = example(); data["instruments"] = ["BTC-USD", "btc-usd"]
        self.assertFalse(validate(data, as_of=date(2026, 11, 11))
                         ["metadata_valid"])
        for url in ("https://127.0.0.1/evidence", "https://localhost/e",
                    "https://10.0.0.5/e"):
            data = example(); data["evidence_url"] = url
            self.assertFalse(validate(data, as_of=date(2026, 11, 11))
                             ["metadata_valid"], url)
        data = example(); data["reviewed_on"] = "20261101"
        self.assertFalse(validate(data, as_of=date(2026, 11, 11))
                         ["metadata_valid"])

if __name__ == "__main__":
    unittest.main()
