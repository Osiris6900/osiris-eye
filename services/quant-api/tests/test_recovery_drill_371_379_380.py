"""#371/#379/#380 same-host recovery drill + crypto-audit prep.

The drill is single-host fixture evidence only: independent-host DR,
external crypto review and release signoff stay pending and unclaimed.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "recovery_drill_371", ROOT / "scripts" / "recovery_drill_371.py")
drill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(drill)


def test_combined_drill_measures_rto_rpo_and_fences_stale_writer(tmp_path):
    output = tmp_path / "drill-out"
    report = drill.run_drill(
        output, os.urandom(32), rto_target_s=60, rpo_target_events=1)
    assert drill.verify_report(report) == []
    assert report["measurement_class"] == "same_host_local_only"
    assert report["independent_hosts_verified"] is False
    assert report["independent_host_drill_pending"] is True
    assert report["live_trading_authorized"] is False
    assert report["rpo_measured_events_local_only"] == 1
    assert report["rto_measured_s_local_only"] >= 0
    assert report["rto_target_met_local_only"] is True
    assert report["rpo_target_met_local_only"] is True
    assert report["wrong_key_restore_rejected"] is True
    assert report["tampered_ciphertext_restore_rejected"] is True
    split = report["split_brain_check"]
    assert split["stale_primary_incarnation_rejected"] is True
    assert split["book_unchanged_after_stale_attempt"] is True
    assert split["epoch_after_recovery"] == split["epoch_at_backup"] + 1
    assert split["quorum"] is False
    assert split["independent_host_partition_tested"] is False
    # Retained artifacts: encrypted backup + report + manifest, no plaintext.
    names = sorted(p.name for p in output.iterdir())
    assert names == [
        "local-paper-backup.sqlite3.enc",
        "local-recovery-drill-371-report.json",
        "sha256-manifest.txt",
    ]
    for path in output.iterdir():
        assert b"SQLite format 3\x00" not in path.read_bytes()
    on_disk = json.loads(
        (output / "local-recovery-drill-371-report.json").read_text())
    assert drill.verify_report(on_disk) == []


def test_drill_refuses_live_environment_and_reused_output(tmp_path, monkeypatch):
    monkeypatch.setenv("OSIRIS_ENABLE_LIVE_EXECUTION", "1")
    with pytest.raises(RuntimeError, match="live_execution_environment_refused"):
        drill.run_drill(tmp_path / "live", os.urandom(32))
    monkeypatch.delenv("OSIRIS_ENABLE_LIVE_EXECUTION")
    used = tmp_path / "used"
    used.mkdir()
    (used / "stale.txt").write_text("x")
    with pytest.raises(RuntimeError, match="output_dir_not_empty_refusing"):
        drill.run_drill(used, os.urandom(32))


def test_verify_report_rejects_promoted_claims_and_bad_arithmetic(tmp_path):
    report = drill.run_drill(tmp_path / "out", os.urandom(32))
    for field in ("independent_hosts_verified", "live_trading_authorized",
                  "rto_slo_certified", "external_crypto_review_verified",
                  "release_signoff_accepted"):
        promoted = copy.deepcopy(report)
        promoted[field] = True
        assert drill.verify_report(promoted), field
    promoted = copy.deepcopy(report)
    promoted["split_brain_check"]["independent_host_partition_tested"] = True
    assert drill.verify_report(promoted)
    bad = copy.deepcopy(report)
    bad["rpo_measured_events_local_only"] = 0
    assert "rpo_event_arithmetic_mismatch" in drill.verify_report(bad)
    bad = copy.deepcopy(report)
    bad["split_brain_check"]["epoch_after_recovery"] += 5
    assert "recovery_epoch_arithmetic_mismatch" in drill.verify_report(bad)
    # Forged/inconsistent reports the subset verifier used to pass:
    for mutate, expected in (
        (lambda r: r.update(independent_drill_passed=True),
         "invalid_report_fields"),
        (lambda r: r.update(scope="promoted"), "invalid_report_scope"),
        (lambda r: r.update(backup_sha256="garbage"),
         "invalid_backup_sha256"),
        (lambda r: r.update(key_id="x"), "invalid_key_id"),
        (lambda r: r.update(rto_measured_s_local_only=float("inf")),
         "invalid_rto_measured_s_local_only"),
        (lambda r: r.update(rpo_measured_time_s_local_only=float("nan")),
         "invalid_rpo_measured_time_s_local_only"),
        (lambda r: r.update(fills_after_recovery_commit=99),
         "recovery_commit_fill_arithmetic_mismatch"),
        (lambda r: r.update(
            backup_completed_at_utc="2999-01-01T00:00:00+00:00"),
         "failure_before_backup_completed"),
        (lambda r: r["split_brain_check"].update(extra=True),
         "invalid_split_brain_fields"),
    ):
        forged = copy.deepcopy(report)
        mutate(forged)
        assert expected in drill.verify_report(forged), expected
    forged = copy.deepcopy(report)
    forged.update(rto_target_s_declared=0.0,
                  rto_measured_s_local_only=5.0,
                  rto_target_met_local_only=True)
    assert "invalid_rto_target_met_local_only" in drill.verify_report(forged)
    assert drill.verify_report(None) == ["invalid_report"]
    assert drill.verify_report({"schema": "x"}) != []


def test_crypto_prep_inventory_is_deterministic_and_content_free(tmp_path):
    (tmp_path / "scripts").mkdir()
    secret = "do-not-leak-this-value"
    (tmp_path / "scripts" / "a.py").write_text(
        f"from cryptography.hazmat.primitives.ciphers.aead import AESGCM\n"
        f"KEY = '{secret}'\n")
    (tmp_path / "scripts" / "b.py").write_text(
        "from nacl.signing import SigningKey  # Ed25519\nimport hashlib\n"
        "hashlib.sha256(b'x')\n")
    (tmp_path / "scripts" / "plain.py").write_text("print('hello')\n")
    first = drill.build_crypto_audit_prep(tmp_path, commit="a" * 40)
    second = drill.build_crypto_audit_prep(tmp_path, commit="a" * 40)
    assert first == second
    assert secret not in json.dumps(first)
    assert first["status"] == "not_commissioned"
    assert first["independent_review_verified"] is False
    assert first["findings_recorded"] is False
    assert first["live_trading_authorized"] is False
    paths = [item["path"] for item in first["inventory"]]
    assert paths == ["scripts/a.py", "scripts/b.py"]
    assert first["primitive_file_counts"]["aes_gcm"] == 1
    assert first["primitive_file_counts"]["ed25519"] == 1
    assert first["primitive_file_counts"]["sha256"] == 1
    # Scope evidence documents are absent in the fixture tree, so prep
    # must report itself incomplete rather than claim readiness.
    assert first["audit_prep_complete"] is False
    assert first["scope_evidence"]["threat_model"]["evidence_missing"] == [
        "docs/SECURITY_THREAT_MODEL.md"]


def test_crypto_prep_on_repo_covers_every_scope_line():
    prep = drill.build_crypto_audit_prep(ROOT, commit="b" * 40)
    assert prep["inventory_file_count"] > 0
    assert prep["primitive_file_counts"]["aes_gcm"] >= 1
    for line, entry in prep["scope_evidence"].items():
        assert entry["evidence_missing"] == [], line
    assert prep["audit_prep_complete"] is True
    # Complete preparation still is not a review or a signoff.
    assert prep["status"] == "not_commissioned"
    assert prep["independent_review_verified"] is False
