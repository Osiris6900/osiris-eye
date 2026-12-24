"""#380 security-verification regressions.

Covers the code-fixable slices only: the fail-closed audit intake validator
(scripts/security_audit_intake.py), fuzz-harness drift/seed-corpus guards
(scripts/run_p2p_wire_fuzz_smoke.py), and the platform threat-model map
(docs/SECURITY_THREAT_MODEL.md). Nothing here is an independent audit, a
penetration test, or close-ready evidence for #380; the tests assert those
boundaries stay explicit.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


intake = _load("security_audit_intake")
fuzz_smoke = _load("run_p2p_wire_fuzz_smoke")
TODAY = date(2026, 12, 22)


def valid_record() -> dict:
    return {
        "schema": "osiris.security_audit_intake.v1",
        "candidate_commit": "0123456789abcdef0123456789abcdef01234567",
        "reviewer": {
            "organization": "Northwind Audit LLP",
            "lead": "Named Lead",
            "independence_attested": True,
            "conflicts_disclosed": True,
        },
        "scope": {
            "threat_model": True,
            "fuzz_campaign": True,
            "dependency_audit": True,
            "penetration_test": True,
            "code_review": True,
        },
        "fuzz_campaign": {
            "tool": "cargo-fuzz/libFuzzer",
            "targets": sorted(intake.REQUIRED_FUZZ_TARGETS),
            "total_cpu_hours": 48.0,
            "corpus_sha256": "0123456789abcdef" * 4,
            "crashes_found": 2,
            "crashes_fixed": 2,
        },
        "penetration_test": {
            "surfaces": ["admin_api", "p2p_admission", "relay"],
            "methodology": "authenticated + unauthenticated, paper-only",
            "started": "2026-12-01",
            "ended": "2026-12-10",
        },
        "dependency_audit": {
            "tools": ["cargo-audit", "pip-audit", "npm audit"],
            "rerun_at_candidate_commit": True,
            "unresolved_critical_high": 0,
        },
        "artifacts": [
            {"url": "https://reports.northwind-audit.com/report.pdf",
             "sha256": "fedcba9876543210" * 4,
             "kind": "signed_report"},
        ],
        "findings": [{"id": "F-1", "severity": "medium", "status": "mitigated"}],
        "decision": "approved",
        "report_date": "2026-12-15",
        "paper_only": True,
        "live_trading_authorized": False,
    }


def failures(record) -> list[str]:
    return intake.check(record, today=TODAY)["failures"]


def test_complete_consistent_record_is_valid_but_never_close_ready():
    result = intake.check(valid_record(), today=TODAY)
    assert result["intake_valid"], result
    # Schema consistency is not verification: these stay false even for a
    # perfect record, so intake can never fabricate closure of #380.
    assert result["independent_audit_verified"] is False
    assert result["signed_report_cryptographically_verified"] is False
    assert result["issue_380_close_ready"] is False
    assert result["live_trading_authorized"] is False


def test_no_argument_reports_not_commissioned_and_fails():
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "security_audit_intake.py")],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 2
    report = json.loads(completed.stdout)
    assert report["status"] == "not_commissioned"
    assert report["intake_valid"] is False
    assert report["issue_380_close_ready"] is False


def test_approval_gates_fail_closed():
    cases = []

    def mutated(mutator, expected):
        record = copy.deepcopy(valid_record())
        mutator(record)
        cases.append((record, expected))

    mutated(lambda r: r["reviewer"].update(independence_attested=False),
            "approval_requires_independence_attested")
    mutated(lambda r: r["reviewer"].update(conflicts_disclosed=False),
            "approval_requires_conflicts_disclosed")
    mutated(lambda r: r["scope"].update(penetration_test=False),
            "approval_requires_complete_scope")
    mutated(lambda r: r["fuzz_campaign"].update(tool="run_p2p_wire_fuzz_smoke.py"),
            "fuzz_smoke_is_not_a_campaign")
    mutated(lambda r: r["fuzz_campaign"].update(total_cpu_hours=0.01),
            "approval_requires_fuzz_campaign_duration")
    mutated(lambda r: r["fuzz_campaign"].update(
        targets=[t for t in r["fuzz_campaign"]["targets"] if t != "decode_gossip_payload"]),
        "approval_requires_all_fuzz_targets")
    mutated(lambda r: r["fuzz_campaign"].update(crashes_fixed=1),
            "approved_with_unfixed_fuzz_crashes")
    mutated(lambda r: r["dependency_audit"].update(rerun_at_candidate_commit=False),
            "approval_requires_dependency_rerun_at_candidate")
    mutated(lambda r: r["dependency_audit"].update(unresolved_critical_high=1),
            "approved_with_unresolved_dependency_critical_high")
    mutated(lambda r: r.update(artifacts=[
        {"url": "https://reports.northwind-audit.com/f.json",
         "sha256": "0123456789abcdef" * 4,
         "kind": "finding_register"}]),
        "approval_requires_signed_report")
    mutated(lambda r: r.update(findings=[
        {"id": "F-9", "severity": "critical", "status": "open"}]),
        "approved_with_open_critical_high_findings")
    mutated(lambda r: r["fuzz_campaign"].update(
        total_cpu_hours=float("inf")), "invalid_fuzz_cpu_hours")
    mutated(lambda r: r.update(findings=[
        {"id": "F-10", "severity": "high", "status": "accepted"}]),
        "approved_with_open_critical_high_findings")
    mutated(lambda r: r["reviewer"].update(
        organization="Example Audit LLP"),
        "approval_rejects_placeholder_reviewer")
    mutated(lambda r: r.update(candidate_commit="a" * 40),
            "approval_rejects_placeholder_candidate_commit")
    mutated(lambda r: r.update(artifacts=[
        {"url": "https://example.invalid/report.pdf",
         "sha256": "fedcba9876543210" * 4, "kind": "signed_report"}]),
        "approval_rejects_placeholder_artifact")
    mutated(lambda r: r.update(artifacts=r["artifacts"] + [
        {"url": r["artifacts"][0]["url"],
         "sha256": "0123456789abcdef" * 4, "kind": "finding_register"}]),
        "duplicate_artifact_url")
    mutated(lambda r: r.update(artifacts=r["artifacts"] + [
        {"url": "https://reports.northwind-audit.com/register.json",
         "sha256": r["artifacts"][0]["sha256"],
         "kind": "finding_register"}]),
        "duplicate_artifact_digest")
    mutated(lambda r: r.update(live_trading_authorized=True),
            "live_trading_must_stay_unauthorized")
    mutated(lambda r: r.update(paper_only=False), "paper_only_required")
    mutated(lambda r: r.update(report_date="2027-01-01"), "report_date_in_future")
    mutated(lambda r: r["penetration_test"].update(ended="2026-11-01"),
            "pentest_ended_before_started")
    mutated(lambda r: r["penetration_test"].update(surfaces=["production_broker"]),
            "invalid_pentest_surfaces")
    mutated(lambda r: r.update(candidate_commit="main"), "invalid_candidate_commit")
    mutated(lambda r: r.update(findings=[
        {"id": "F-1", "severity": "low", "status": "open"},
        {"id": "F-1", "severity": "low", "status": "open"}]),
        "duplicate_finding_ids")
    for record, expected in cases:
        assert expected in failures(record), (expected, failures(record))


def test_malformed_records_fail_closed():
    assert failures(None) == ["invalid_top_level_shape"]
    assert failures({}) == ["invalid_top_level_shape"]
    record = valid_record()
    record["extra"] = True
    assert failures(record) == ["invalid_top_level_shape"]
    record = valid_record()
    record["fuzz_campaign"]["total_cpu_hours"] = True  # bool is not a duration
    assert "invalid_fuzz_cpu_hours" in failures(record)
    record = valid_record()
    record["decision"] = "approved_with_remediation"
    record["findings"] = [{"id": "F-2", "severity": "high", "status": "open"}]
    # Conditional approval may carry open remediation, unlike unconditional.
    assert intake.check(record, today=TODAY)["intake_valid"]
    record = valid_record()
    record["decision"] = "pending"
    record["reviewer"]["independence_attested"] = False
    assert intake.check(record, today=TODAY)["intake_valid"]


def test_fuzz_harness_has_no_drift_and_every_target_has_seeds():
    assert fuzz_smoke.harness_drift() == []
    assert set(fuzz_smoke.TARGETS) == intake.REQUIRED_FUZZ_TARGETS
    for target in fuzz_smoke.TARGETS:
        corpus = ROOT / "services" / "p2p-node" / "fuzz" / "corpus" / target
        seeds = [p for p in corpus.iterdir() if p.is_file()]
        assert seeds, target
        for seed in seeds:
            assert 0 < seed.stat().st_size < 2 * 1024 * 1024


def test_fuzz_smoke_seconds_without_execute_is_an_error():
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "run_p2p_wire_fuzz_smoke.py"),
         "--seconds", "9"],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 2
    assert "--execute" in completed.stderr


def test_threat_model_references_exist_and_boundaries_are_explicit():
    doc = (ROOT / "docs" / "SECURITY_THREAT_MODEL.md").read_text(encoding="utf-8")
    referenced = set(re.findall(r"`((?:docs|scripts|services|crates|apps|\.github)/[^`\s]+)`", doc))
    assert referenced, "threat model must reference concrete controls"
    for path in referenced:
        assert (ROOT / path.rstrip("/")).exists(), f"threat model references missing {path}"
    for phrase in ("NOT COMMISSIONED", "not a penetration test",
                   "live_trading_authorized", "PAPER-ONLY",
                   "never closes", "#380 stays open"):
        assert phrase in doc, phrase
