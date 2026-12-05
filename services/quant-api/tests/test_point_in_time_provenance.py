"""Offline provenance tests. The records here are fixtures, not captures."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from osiris_api.point_in_time_provenance import (
    ProvenanceRejected,
    admit_point_in_time_batch,
    admit_point_in_time_record,
    payload_sha256,
)

NOW = datetime(2026, 1, 5, 15, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[3]


def _macro(**overrides):
    payload = {"series_id": "CUUR0000SA0", "value": 321.5}
    record = {
        "kind": "macro",
        "source": "operator-file",
        "subject": "MACRO:BLS:CUUR0000SA0",
        "event_time": "2025-12-31T00:00:00Z",
        "available_at": "2026-01-05T14:00:00Z",
        "entitlement_reference": "operator-label-not-a-contract",
        "redistribution_rights": "permitted",
        "payload": payload,
        "payload_sha256": payload_sha256(payload),
    }
    record.update(overrides)
    return record


def test_admits_macro_without_accepting_a_gate():
    admitted = admit_point_in_time_record(_macro(), now=NOW)
    assert admitted["kind"] == "macro"
    assert admitted["vendor_rights_verified"] is False
    assert admitted["t09_accepted"] is False
    assert admitted["t10_accepted"] is False
    assert admitted["release_evidence"] is False
    assert admitted["synthesized"] is False
    assert admitted["live_orders_enabled"] is False
    assert len(admitted["record_sha256"]) == 64


def test_unavailable_macro_stays_null():
    payload = {"series_id": "CUUR0000SA0", "value": None, "value_status": "unavailable"}
    record = _macro(payload=payload, payload_sha256=payload_sha256(payload))
    admitted = admit_point_in_time_record(record, now=NOW)
    assert admitted["payload"]["value"] is None


def test_news_requires_https_and_a_matching_digest():
    payload = {"title": "CPI print", "url": "https://example.invalid/cpi"}
    record = _macro(
        kind="news",
        subject="CPI",
        payload=payload,
        payload_sha256=payload_sha256(payload),
    )
    admitted = admit_point_in_time_record(record, now=NOW)
    assert admitted["kind"] == "news"
    payload["title"] = "rewritten"
    record["payload"] = payload
    with pytest.raises(ProvenanceRejected, match="payload_digest_mismatch"):
        admit_point_in_time_record(record, now=NOW)


@pytest.mark.parametrize("mutate", [
    lambda row: row.update(available_at="2025-01-01T00:00:00Z"),
    lambda row: row.update(available_at="2026-01-05T16:00:00Z"),
    lambda row: row.update(redistribution_rights="unknown"),
    lambda row: row.update(entitlement_reference="  "),
    lambda row: row.update(synthetic=True),
    lambda row: row.update(release_evidence=True),
    lambda row: row.update(vendor_rights_verified=True),
])
def test_rejects_bad_time_rights_and_extra_claims(mutate):
    row = _macro()
    mutate(row)
    with pytest.raises(ProvenanceRejected):
        admit_point_in_time_record(row, now=NOW)


def test_empty_batch_and_http_news_link_are_refused():
    with pytest.raises(ProvenanceRejected, match="records_required"):
        admit_point_in_time_batch([], now=NOW)
    payload = {"title": "CPI", "url": "http://example.invalid/cpi"}
    row = _macro(
        kind="news",
        subject="CPI",
        payload=payload,
        payload_sha256=payload_sha256(payload),
    )
    with pytest.raises(ProvenanceRejected, match="https_news_link_required"):
        admit_point_in_time_record(row, now=NOW)


def test_script_refuses_a_record_that_claims_release_evidence(tmp_path):
    row = _macro()
    row["release_evidence"] = True
    path = tmp_path / "news.json"
    path.write_text(json.dumps(row), encoding="utf-8")
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_macro_news_provenance.py"),
            str(path),
            "--now",
            NOW.isoformat(),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 1
    body = json.loads(completed.stdout)
    assert body["admitted"] is False
    assert body["t09_accepted"] is False
    assert body["t10_accepted"] is False
    assert body["release_evidence"] is False
