#!/usr/bin/env python3
"""Combined same-host recovery drill + crypto-audit prep (#371/#379/#380).

What this adds over the pieces that already existed
(``run_encrypted_dr_drill.py``: encrypted backup/restore with measured
local RTO/RPO; ``run_paper_writer_fence_exercise.py``: writer-incarnation
fence on a live DB): the two are exercised *in sequence on the restored
database*. A fenced primary writer takes an AES-256-GCM encrypted backup,
commits one more paper fill (the measurable RPO loss), the primary file
is destroyed, the ledger is restored from the encrypted backup only, a
recovery incarnation takes the next epoch after lease expiry and commits,
and the stale primary incarnation rejoining afterwards must be rejected
with ``split_brain_rejected`` and must not change the book. Wrong-key and
tampered-ciphertext restores must fail closed with no partial output.

Scope honesty: everything runs on ONE host against a throwaway fixture.
``independent_hosts_verified`` is always false, no RTO/RPO SLO is
certified, a copied database reusing the same token+incarnation is not
detected, and this is not a quorum. The independently hosted two-machine
drill (docs/external-packets/322-379-dr-drill-worksheet.md), the external
crypto review, feed-rights approval and paper-only release signoff for
#371 remain external and pending. PAPER-ONLY throughout:
``live_trading_authorized`` is false in every report.

``crypto-prep`` builds the deterministic inventory an external reviewer
needs before commissioning (#380/#371): which files use which crypto
primitives (path + SHA-256 + primitive names only, never file content or
secret values) and whether the evidence document for each commissioned
scope line exists. It is preparation, not an audit: it records no
findings and verifies no independence.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "services" / "quant-api" / "src"))

from encrypted_backup import (  # noqa: E402
    BackupError, backup_file, key_fingerprint, load_key, restore_file,
    SQLITE_MAGIC,
)

SCHEMA = "osiris.local-recovery-drill-371.v1"
PREP_SCHEMA = "osiris.crypto-audit-prep.v1"
_ENV_KEYS = (
    "OSIRIS_PAPER_EXECUTION_DB",
    "OSIRIS_INSTRUMENT_DB_PATH",
    "OSIRIS_PAPER_WRITER_TOKEN",
    "OSIRIS_PAPER_WRITER_INCARNATION",
    "OSIRIS_ENABLE_LIVE_EXECUTION",
    "OSIRIS_INSTRUMENT_FIXTURE",
)

# Commissioned scope lines mirror SCOPE_FIELDS in
# scripts/check_external_crypto_review_intake.py; each maps to the
# in-repo evidence a reviewer is handed for that line.
SCOPE_EVIDENCE = {
    "p2p_e2ee": ["docs/P2P_SECURITY_MODEL.md"],
    "identity_key_lifecycle": [
        "docs/KEY_CUSTODY.md",
        "docs/P2P_KEY_ROTATION_REVOCATION_RUNBOOK.md",
    ],
    "relay_bootstrap": ["docs/P2P_PUBLIC_DISCOVERY.md"],
    "replay_protection": ["docs/CLOCK_DRIFT_ORDERING.md"],
    "threat_model": ["docs/SECURITY_THREAT_MODEL.md"],
    "operational_security": ["docs/SECRETS_AND_KEY_MANAGEMENT.md"],
    "paper_risk_boundary": ["docs/RUST_TRUST_BOUNDARY.md"],
    "supply_chain_ci_provenance": ["docs/P2P_DEPENDENCY_REVIEW.md"],
    "incident_handling": ["docs/INCIDENT_CONTROL_RUNBOOK.md"],
    "negative_tests": [
        "scripts/test_encrypted_backup_dr.py",
        "scripts/check_external_crypto_review_intake.py",
    ],
}

PRIMITIVE_PATTERNS = {
    "aes_gcm": r"AESGCM|aes_gcm|Aes256Gcm",
    "chacha20_poly1305": r"ChaCha20Poly1305|chacha20poly1305",
    "ed25519": r"Ed25519|ed25519",
    "x25519": r"X25519|x25519",
    "hkdf": r"HKDF|hkdf",
    "hmac": r"\bHMAC\b|hmac\.",
    "sha256": r"sha256|Sha256|SHA-256",
    "blake2_blake3": r"blake2|blake3|Blake2|Blake3",
    "argon2_scrypt_pbkdf2": r"argon2|scrypt|pbkdf2|Argon2|Scrypt|Pbkdf2",
    "csprng": r"os\.urandom|secrets\.|OsRng|getrandom|rand::rngs",
    "tls": r"rustls|native_tls|ssl\.SSLContext|create_default_context",
}
_SCAN_DIRS = ("scripts", "services", "crates", "apps")
_SCAN_SUFFIXES = {".py", ".rs", ".toml"}
_SKIP_PARTS = {".git", "target", "node_modules", "__pycache__"}
_MAX_SCAN_BYTES = 2_000_000


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _commit(root: Path = ROOT) -> str:
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True,
            stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("exact_git_commit_required") from exc
    if len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise RuntimeError("invalid_git_commit")
    return commit


def _assert_paper_only(payload: dict) -> None:
    if payload.get("live_execution") is not False:
        raise RuntimeError("live_execution_not_disabled")
    if payload.get("broker_order_submitted") is not False:
        raise RuntimeError("broker_order_submission_not_disabled")


def run_drill(output: Path, key: bytes, rto_target_s: float | None = None,
              rpo_target_events: int | None = None) -> dict:
    """Same-host encrypted-backup restore + stale-writer rejoin drill."""
    from osiris_api.control_plane.clock import use_labelled_process_clock
    from osiris_api.paper_authority import paper_writer
    from osiris_api.paper_execution import (
        initialize_paper_account, reconcile, recover, snapshot,
        submit_paper_order,
    )

    use_labelled_process_clock()
    if os.getenv("OSIRIS_ENABLE_LIVE_EXECUTION"):
        raise RuntimeError("live_execution_environment_refused")
    if output.exists() and any(output.iterdir()):
        raise RuntimeError("output_dir_not_empty_refusing")
    output.mkdir(parents=True, exist_ok=True)
    commit = _commit()
    now = datetime.now(timezone.utc)
    observed = (now - timedelta(seconds=10)).isoformat()
    timestamp = now.isoformat()
    clock = [1_700_000_000.0]
    previous = {name: os.environ.get(name) for name in _ENV_KEYS}

    def order(client_id: str) -> dict:
        return submit_paper_order(
            client_order_id=client_id, symbol="BTC", side="BUY",
            quantity="1", price="100", fee="0",
            observed_at=observed, now=timestamp)

    try:
        with tempfile.TemporaryDirectory(prefix="osiris-recovery-371-") as tmp:
            root = Path(tmp)
            primary = root / "primary.sqlite3"
            backup = output / "local-paper-backup.sqlite3.enc"
            os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(primary)
            os.environ["OSIRIS_INSTRUMENT_DB_PATH"] = str(
                root / "instruments.sqlite3")
            for name in ("OSIRIS_PAPER_WRITER_TOKEN",
                         "OSIRIS_PAPER_WRITER_INCARNATION",
                         "OSIRIS_INSTRUMENT_FIXTURE"):
                os.environ.pop(name, None)

            with paper_writer("alpha", incarnation="inc-primary",
                              clock=lambda: clock[0]):
                initialize_paper_account("1000")
                fill1 = order("recovery-371-fixture-1")
                _assert_paper_only(fill1)
                if fill1.get("status") != "filled":
                    raise RuntimeError("fixture_order_not_filled")
                at_backup = snapshot()
            _assert_paper_only(at_backup)
            if at_backup["fill_count"] != 1 or not reconcile()["passed"]:
                raise RuntimeError("fixture_ledger_not_reconciled")
            epoch_at_backup = at_backup["authority"]["epoch"]

            backup_info = backup_file(primary, backup, key)
            backup_done_wall = datetime.now(timezone.utc)
            if SQLITE_MAGIC in backup.read_bytes():
                raise RuntimeError("plaintext_sqlite_bytes_in_encrypted_backup")

            # Negative checks (#380): wrong key and tampered ciphertext
            # fail closed and leave no partial plaintext behind.
            for label, blob, attempt_key in (
                ("wrong_key", backup.read_bytes(), os.urandom(32)),
                ("tampered", backup.read_bytes()[:-1]
                 + bytes([backup.read_bytes()[-1] ^ 1]), key),
            ):
                candidate = root / f"{label}.enc"
                candidate.write_bytes(blob)
                dest = root / f"{label}-restore.sqlite3"
                try:
                    restore_file(candidate, dest, attempt_key)
                    raise RuntimeError(f"{label}_restore_succeeded")
                except BackupError:
                    pass
                if dest.exists():
                    raise RuntimeError(f"{label}_restore_left_partial_output")

            # One more durable fill after the backup: the RPO loss.
            with paper_writer("alpha", incarnation="inc-primary",
                              clock=lambda: clock[0]):
                fill2 = order("recovery-371-fixture-2")
            _assert_paper_only(fill2)
            before_failure = snapshot()
            if before_failure["fill_count"] != 2 or not reconcile()["passed"]:
                raise RuntimeError("pre_failure_ledger_not_reconciled")

            # Failure injection: primary destroyed. RTO clock starts.
            failure_wall = datetime.now(timezone.utc)
            failure_mono = time.monotonic()
            primary.unlink()

            restored_path = root / "restored.sqlite3"
            restore_info = restore_file(backup, restored_path, key)
            if restore_info["plaintext_sha256"] != backup_info["plaintext_sha256"]:
                raise RuntimeError("restored_hash_mismatch")
            os.environ["OSIRIS_PAPER_EXECUTION_DB"] = str(restored_path)
            recovery = recover()
            restored = snapshot()
            _assert_paper_only(restored)
            if recovery.get("audit_ok") is not True or not reconcile()["passed"]:
                raise RuntimeError("restored_ledger_not_reconciled")
            if restored != at_backup:
                raise RuntimeError("restored_ledger_differs_from_at_backup_snapshot")
            healthy_mono = time.monotonic()

            # Recovery writer: lease from the restored DB has expired
            # (simulated clock), so a new incarnation takes the next
            # epoch and can commit on the restored ledger.
            clock[0] += 31
            with paper_writer("alpha", incarnation="inc-recovery",
                              clock=lambda: clock[0]):
                fill3 = order("recovery-371-recovery-1")
            _assert_paper_only(fill3)
            if fill3.get("status") != "filled":
                raise RuntimeError("recovery_order_not_filled")
            after_recovery = snapshot()
            epoch_after_recovery = after_recovery["authority"]["epoch"]
            if epoch_after_recovery != epoch_at_backup + 1:
                raise RuntimeError("recovery_epoch_did_not_advance")

            # Split-brain prevention: the stale primary incarnation
            # rejoins while the recovery lease is live and must be
            # fenced without changing the book.
            try:
                with paper_writer("alpha", incarnation="inc-primary",
                                  clock=lambda: clock[0]):
                    order("recovery-371-stale-primary")
            except ValueError as exc:
                if str(exc) != "split_brain_rejected":
                    raise
                stale_rejected = True
            else:
                stale_rejected = False
            if not stale_rejected:
                raise RuntimeError("stale_primary_writer_not_rejected")
            if snapshot() != after_recovery:
                raise RuntimeError("stale_primary_writer_changed_the_book")

            rto_s = round(healthy_mono - failure_mono, 6)
            rpo_events = before_failure["fill_count"] - restored["fill_count"]
            rpo_time_s = round(
                (failure_wall - backup_done_wall).total_seconds(), 6)
            if rpo_events != 1:
                raise RuntimeError("rpo_event_measurement_unexpected")

            report = {
                "schema": SCHEMA,
                "status": "passed",
                "commit_sha": commit,
                "scope": "single-host-temporary-sqlite-paper-ledger-"
                         "encrypted-backup-stale-writer-rejoin",
                "measurement_class": "same_host_local_only",
                "temporary_fixture_only": True,
                "independent_hosts_verified": False,
                "independent_host_drill_pending": True,
                "production_service_recovery_verified": False,
                "real_dr_failover_tested": False,
                "encrypted_backup_tested": True,
                "cipher": "AES-256-GCM",
                "key_id": key_fingerprint(key),
                "wrong_key_restore_rejected": True,
                "tampered_ciphertext_restore_rejected": True,
                "plaintext_retained_in_artifacts": False,
                "live_execution": False,
                "live_trading_authorized": False,
                "broker_order_submitted": False,
                "backup_file": backup.name,
                "backup_sha256": _digest(backup),
                "backup_plaintext_sha256": backup_info["plaintext_sha256"],
                "restored_plaintext_sha256": restore_info["plaintext_sha256"],
                "fills_at_backup": at_backup["fill_count"],
                "fills_before_failure": before_failure["fill_count"],
                "fills_restored": restored["fill_count"],
                "fills_after_recovery_commit": after_recovery["fill_count"],
                "backup_completed_at_utc": backup_done_wall.isoformat(),
                "failure_injected_at_utc": failure_wall.isoformat(),
                "rto_measured_s_local_only": rto_s,
                "rpo_measured_events_local_only": rpo_events,
                "rpo_measured_time_s_local_only": rpo_time_s,
                "rto_target_s_declared": rto_target_s,
                "rpo_target_events_declared": rpo_target_events,
                "rto_target_met_local_only": (
                    None if rto_target_s is None else rto_s <= rto_target_s),
                "rpo_target_met_local_only": (
                    None if rpo_target_events is None
                    else rpo_events <= rpo_target_events),
                "rto_slo_certified": False,
                "rpo_slo_certified": False,
                "split_brain_check": {
                    "stale_primary_incarnation_rejected": True,
                    "book_unchanged_after_stale_attempt": True,
                    "epoch_at_backup": epoch_at_backup,
                    "epoch_after_recovery": epoch_after_recovery,
                    "lease_expiry_simulated_clock": True,
                    "quorum": False,
                    "copied_database_same_token_detected": False,
                    "independent_host_partition_tested": False,
                },
                "external_crypto_review_verified": False,
                "release_signoff_accepted": False,
                "t18_release_gate_accepted": False,
            }
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    errors = verify_report(report)
    if errors:
        raise RuntimeError("drill_report_failed_self_verify:" + ",".join(errors))
    report_path = output / "local-recovery-drill-371-report.json"
    report_path.write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    manifest = output / "sha256-manifest.txt"
    manifest.write_text(
        "".join(f"{_digest(p)}  {p.name}\n"
                for p in sorted(output.iterdir()) if p != manifest),
        encoding="utf-8")
    return report


REPORT_KEYS = {
    "schema", "status", "commit_sha", "scope", "measurement_class",
    "temporary_fixture_only", "independent_hosts_verified",
    "independent_host_drill_pending",
    "production_service_recovery_verified", "real_dr_failover_tested",
    "encrypted_backup_tested", "cipher", "key_id",
    "wrong_key_restore_rejected", "tampered_ciphertext_restore_rejected",
    "plaintext_retained_in_artifacts", "live_execution",
    "live_trading_authorized", "broker_order_submitted", "backup_file",
    "backup_sha256", "backup_plaintext_sha256",
    "restored_plaintext_sha256", "fills_at_backup",
    "fills_before_failure", "fills_restored",
    "fills_after_recovery_commit", "backup_completed_at_utc",
    "failure_injected_at_utc", "rto_measured_s_local_only",
    "rpo_measured_events_local_only", "rpo_measured_time_s_local_only",
    "rto_target_s_declared", "rpo_target_events_declared",
    "rto_target_met_local_only", "rpo_target_met_local_only",
    "rto_slo_certified", "rpo_slo_certified", "split_brain_check",
    "external_crypto_review_verified", "release_signoff_accepted",
    "t18_release_gate_accepted",
}
_SPLIT_KEYS = {
    "stale_primary_incarnation_rejected",
    "book_unchanged_after_stale_attempt", "epoch_at_backup",
    "epoch_after_recovery", "lease_expiry_simulated_clock", "quorum",
    "copied_database_same_token_detected",
    "independent_host_partition_tested",
}
_HEX16 = re.compile(r"[0-9a-f]{16}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def verify_report(report: object) -> list[str]:
    """Reject promoted claims and inconsistent RTO/RPO arithmetic.

    Exact-shape, mirroring verify_encrypted_dr_artifacts: checking a
    subset let a forged report add a promoted claim (e.g.
    ``independent_drill_passed``), assert target-met verdicts that
    contradict its own numbers, carry non-finite measurements, garbage
    digests, or reversed timestamps and still verify (#371/#379).
    """
    if not isinstance(report, dict):
        return ["invalid_report"]
    errors: list[str] = []
    if set(report) != REPORT_KEYS:
        errors.append("invalid_report_fields")
    expected = {
        "schema": SCHEMA,
        "status": "passed",
        "scope": "single-host-temporary-sqlite-paper-ledger-"
                 "encrypted-backup-stale-writer-rejoin",
        "measurement_class": "same_host_local_only",
        "temporary_fixture_only": True,
        "independent_hosts_verified": False,
        "independent_host_drill_pending": True,
        "production_service_recovery_verified": False,
        "real_dr_failover_tested": False,
        "encrypted_backup_tested": True,
        "cipher": "AES-256-GCM",
        "wrong_key_restore_rejected": True,
        "tampered_ciphertext_restore_rejected": True,
        "plaintext_retained_in_artifacts": False,
        "live_execution": False,
        "live_trading_authorized": False,
        "broker_order_submitted": False,
        "backup_file": "local-paper-backup.sqlite3.enc",
        "rto_slo_certified": False,
        "rpo_slo_certified": False,
        "external_crypto_review_verified": False,
        "release_signoff_accepted": False,
        "t18_release_gate_accepted": False,
    }
    for field, value in expected.items():
        if report.get(field) != value:
            errors.append("invalid_report_" + field)
    commit = report.get("commit_sha")
    if (not isinstance(commit, str) or len(commit) != 40
            or any(c not in "0123456789abcdef" for c in commit)):
        errors.append("invalid_commit_sha")
    for field in ("backup_sha256", "backup_plaintext_sha256",
                  "restored_plaintext_sha256"):
        value = report.get(field)
        if not isinstance(value, str) or not _HEX64.fullmatch(value):
            errors.append("invalid_" + field)
    key_id = report.get("key_id")
    if not isinstance(key_id, str) or not _HEX16.fullmatch(key_id):
        errors.append("invalid_key_id")
    if report.get("backup_plaintext_sha256") != report.get(
            "restored_plaintext_sha256"):
        errors.append("backup_restore_plaintext_digest_mismatch")
    fills = (report.get("fills_at_backup"),
             report.get("fills_before_failure"),
             report.get("fills_restored"),
             report.get("fills_after_recovery_commit"))
    if not all(type(f) is int and f >= 0 for f in fills):
        errors.append("invalid_fill_counts")
    elif report.get("rpo_measured_events_local_only") != fills[1] - fills[2]:
        errors.append("rpo_event_arithmetic_mismatch")
    elif fills[2] != fills[0]:
        errors.append("restored_fills_differ_from_at_backup")
    elif fills[3] != fills[2] + 1:
        errors.append("recovery_commit_fill_arithmetic_mismatch")
    for field in ("rto_measured_s_local_only",
                  "rpo_measured_time_s_local_only",
                  "rto_target_s_declared", "rpo_target_events_declared"):
        value = report.get(field)
        if field.endswith("_declared") and value is None:
            continue
        if type(value) not in (int, float) or not math.isfinite(value) \
                or value < 0:
            errors.append("invalid_" + field)
    for declared_field, measured_field, met_field in (
            ("rto_target_s_declared", "rto_measured_s_local_only",
             "rto_target_met_local_only"),
            ("rpo_target_events_declared",
             "rpo_measured_events_local_only",
             "rpo_target_met_local_only")):
        declared = report.get(declared_field)
        measured = report.get(measured_field)
        met = report.get(met_field)
        if declared is None:
            if met is not None:
                errors.append("invalid_" + met_field)
        elif type(measured) in (int, float) \
                and type(declared) in (int, float) \
                and met is not (measured <= declared):
            errors.append("invalid_" + met_field)
    stamps = {}
    for field in ("backup_completed_at_utc", "failure_injected_at_utc"):
        raw = report.get(field)
        try:
            parsed = datetime.fromisoformat(raw) \
                if isinstance(raw, str) else None
        except ValueError:
            parsed = None
        if parsed is None or parsed.tzinfo is None:
            errors.append("invalid_" + field)
        else:
            stamps[field] = parsed
    if len(stamps) == 2:
        delta = (stamps["failure_injected_at_utc"]
                 - stamps["backup_completed_at_utc"]).total_seconds()
        rpo_time = report.get("rpo_measured_time_s_local_only")
        if delta < 0:
            errors.append("failure_before_backup_completed")
        elif type(rpo_time) in (int, float) and math.isfinite(rpo_time) \
                and abs(rpo_time - delta) > 0.002:
            errors.append("rpo_time_timestamp_mismatch")
    split = report.get("split_brain_check")
    if not isinstance(split, dict):
        errors.append("missing_split_brain_check")
    else:
        if set(split) != _SPLIT_KEYS:
            errors.append("invalid_split_brain_fields")
        split_expected = {
            "stale_primary_incarnation_rejected": True,
            "book_unchanged_after_stale_attempt": True,
            "lease_expiry_simulated_clock": True,
            "quorum": False,
            "copied_database_same_token_detected": False,
            "independent_host_partition_tested": False,
        }
        for field, value in split_expected.items():
            if split.get(field) != value:
                errors.append("invalid_split_brain_" + field)
        epochs = (split.get("epoch_at_backup"),
                  split.get("epoch_after_recovery"))
        if not all(type(e) is int for e in epochs) \
                or epochs[1] != epochs[0] + 1:
            errors.append("recovery_epoch_arithmetic_mismatch")
    return errors

def build_crypto_audit_prep(root: Path = ROOT,
                            commit: str | None = None) -> dict:
    """Deterministic reviewer inventory; preparation, not an audit.

    Records only relative paths, SHA-256 digests and primitive names.
    File content (and therefore any secret value) never enters the
    output. ``audit_prep_complete`` means every commissioned scope line
    has its evidence document present and the inventory is non-empty;
    it never means a review happened.
    """
    root = Path(root)
    patterns = {name: re.compile(pat)
                for name, pat in PRIMITIVE_PATTERNS.items()}
    inventory: list[dict] = []
    counts = {name: 0 for name in patterns}
    for dirname in _SCAN_DIRS:
        base = root / dirname
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            if path.suffix not in _SCAN_SUFFIXES:
                continue
            if _SKIP_PARTS & set(path.relative_to(root).parts):
                continue
            if path.stat().st_size > _MAX_SCAN_BYTES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError):
                continue
            found = sorted(name for name, pat in patterns.items()
                           if pat.search(text))
            if not found:
                continue
            for name in found:
                counts[name] += 1
            inventory.append({
                "path": path.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(
                    path.read_bytes()).hexdigest(),
                "primitives": found,
            })
    inventory.sort(key=lambda item: item["path"])
    scope = {}
    for line, evidence in sorted(SCOPE_EVIDENCE.items()):
        present = [p for p in evidence if (root / p).is_file()]
        scope[line] = {
            "evidence_present": present,
            "evidence_missing": [p for p in evidence if p not in present],
        }
    prep_complete = bool(inventory) and all(
        not entry["evidence_missing"] for entry in scope.values())
    return {
        "schema": PREP_SCHEMA,
        "commit_sha": commit,
        "status": "not_commissioned",
        "audit_prep_complete": prep_complete,
        "independent_review_verified": False,
        "signed_report_present": False,
        "findings_recorded": False,
        "live_trading_authorized": False,
        "inventory_file_count": len(inventory),
        "primitive_file_counts": counts,
        "inventory": inventory,
        "scope_evidence": scope,
        "intake_checker": "scripts/check_external_crypto_review_intake.py",
        "reviewer_packet":
            "docs/external-packets/323-380-reviewer-commissioning-packet.md",
        "boundary": "preparation_only_no_audit_no_findings_no_signoff",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    drill = sub.add_parser("drill", help="same-host recovery drill")
    drill.add_argument("--output-dir", type=Path, required=True)
    drill.add_argument("--key-file", type=Path, default=None)
    drill.add_argument("--rto-target-s", type=float, default=None)
    drill.add_argument("--rpo-target-events", type=int, default=None)
    prep = sub.add_parser("crypto-prep", help="crypto audit prep inventory")
    prep.add_argument("--root", type=Path, default=ROOT)
    prep.add_argument("--output", type=Path, default=None)
    verify = sub.add_parser("verify-report", help="verify a drill report")
    verify.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    if args.command == "drill":
        try:
            key = load_key(args.key_file)
        except BackupError as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 1
        report = run_drill(args.output_dir, key, args.rto_target_s,
                           args.rpo_target_events)
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.command == "crypto-prep":
        try:
            commit = _commit(args.root)
        except RuntimeError:
            commit = None
        payload = build_crypto_audit_prep(args.root, commit)
        text = json.dumps(payload, sort_keys=True, indent=2) + "\n"
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(text, encoding="utf-8")
        print(text, end="")
        return 0 if payload["audit_prep_complete"] else 1
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = None
    errors = verify_report(report)
    print(json.dumps({"verified": not errors, "errors": errors,
                      "independent_hosts_verified": False,
                      "live_trading_authorized": False}, sort_keys=True))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
