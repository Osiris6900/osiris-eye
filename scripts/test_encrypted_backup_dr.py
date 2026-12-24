"""#379 encrypted backup/restore + drill artifact verification tests."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import encrypted_backup  # noqa: E402
from encrypted_backup import (  # noqa: E402
    BackupError, MAGIC, RECEIPT_PREFIX, SQLITE_MAGIC, backup_file,
    decrypt_backup, encrypt_backup, load_key, restore_file, verify_file,
    verify_sqlite_bytes,
)
from verify_encrypted_dr_artifacts import verify  # noqa: E402

KEY = bytes(range(32))


def make_sqlite(path: Path) -> bytes:
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'paper-only')")
    return path.read_bytes()


class EncryptedBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "ledger.sqlite3"
        self.plain = make_sqlite(self.db)
        self.enc = self.root / "ledger.sqlite3.enc"

    def test_roundtrip_and_no_plaintext_leak(self):
        info = backup_file(self.db, self.enc, KEY)
        blob = self.enc.read_bytes()
        self.assertTrue(blob.startswith(MAGIC))
        self.assertNotIn(SQLITE_MAGIC, blob)
        self.assertNotIn(b"paper-only", blob)
        self.assertEqual(stat.S_IMODE(self.enc.stat().st_mode), 0o600)
        out = self.root / "restored.sqlite3"
        rinfo = restore_file(self.enc, out, KEY)
        # Online-backup snapshot bytes may differ from the source file
        # (change counter); content and recorded hash must match.
        self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(),
                         info["plaintext_sha256"])
        with sqlite3.connect(str(out)) as conn:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchall(),
                             [("paper-only",)])
        self.assertEqual(rinfo["plaintext_sha256"], info["plaintext_sha256"])
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

    def test_nondeterministic_nonce(self):
        a = encrypt_backup(self.plain, KEY, "x.sqlite3")
        b = encrypt_backup(self.plain, KEY, "x.sqlite3")
        self.assertNotEqual(a, b)

    def test_wrong_key_fails_closed_no_partial(self):
        backup_file(self.db, self.enc, KEY)
        out = self.root / "restored.sqlite3"
        with self.assertRaises(BackupError):
            restore_file(self.enc, out, os.urandom(32))
        self.assertFalse(out.exists())
        self.assertEqual(list(self.root.glob(".osiris-enc-*")), [])

    def test_tampered_ciphertext_and_header_rejected(self):
        backup_file(self.db, self.enc, KEY)
        blob = bytearray(self.enc.read_bytes())
        blob[-1] ^= 1
        with self.assertRaises(BackupError):
            decrypt_backup(bytes(blob), KEY)
        blob2 = bytearray(self.enc.read_bytes())
        idx = blob2.find(b"plaintext_size")
        blob2[idx + 20] ^= 1  # header is AAD-bound
        with self.assertRaises(BackupError):
            decrypt_backup(bytes(blob2), KEY)

    def test_truncated_and_plaintext_input_rejected(self):
        backup_file(self.db, self.enc, KEY)
        with self.assertRaises(BackupError):
            decrypt_backup(self.enc.read_bytes()[:40], KEY)
        with self.assertRaises(BackupError):
            decrypt_backup(self.plain, KEY)

    def test_refuses_overwrite_and_symlink_source(self):
        backup_file(self.db, self.enc, KEY)
        with self.assertRaises(BackupError):
            backup_file(self.db, self.enc, KEY)
        link = self.root / "link.sqlite3"
        link.symlink_to(self.db)
        with self.assertRaises(BackupError):
            backup_file(link, self.root / "other.enc", KEY)

    def test_corrupt_sqlite_source_refused(self):
        bad = self.root / "bad.sqlite3"
        bad.write_bytes(SQLITE_MAGIC + b"\x00" * 200)
        with self.assertRaises(BackupError):
            backup_file(bad, self.root / "bad.enc", KEY)
        self.assertFalse((self.root / "bad.enc").exists())

    def test_wal_committed_rows_are_in_backup(self):
        # Regression: raw main-file bytes miss committed WAL rows.
        wal_db = self.root / "wal.sqlite3"
        conn = sqlite3.connect(str(wal_db))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t VALUES ('wal-only-row')")
            conn.commit()
            self.assertNotIn(b"wal-only-row", wal_db.read_bytes())
            backup_file(wal_db, self.enc, KEY)
        finally:
            conn.close()
        out = self.root / "wal-restored.sqlite3"
        restore_file(self.enc, out, KEY)
        with sqlite3.connect(str(out)) as restored:
            self.assertEqual(
                restored.execute("SELECT v FROM t").fetchall(),
                [("wal-only-row",)])

    def test_crafted_header_missing_fields_fails_closed(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from encrypted_backup import key_fingerprint
        header = {"schema": "osiris.encrypted-backup.v1",
                  "cipher": "AES-256-GCM", "key_id": key_fingerprint(KEY),
                  "live_trading_authorized": False}
        hb = json.dumps(header, sort_keys=True).encode()
        prefix = MAGIC + struct.pack(">I", len(hb)) + hb
        nonce = os.urandom(12)
        blob = prefix + nonce + AESGCM(KEY).encrypt(nonce, self.plain, prefix)
        with self.assertRaises(BackupError):
            decrypt_backup(blob, KEY)

    def test_appended_bytes_and_claimed_sqlite_rejected(self):
        backup_file(self.db, self.enc, KEY)
        with self.assertRaises(BackupError):
            decrypt_backup(self.enc.read_bytes() + b"x", KEY)
        fake = self.root / "fake.sqlite3"
        fake.write_bytes(b"not a database at all")
        with self.assertRaises(BackupError):
            backup_file(fake, self.root / "fake.enc", KEY)
        self.assertFalse((self.root / "fake.enc").exists())

    def test_key_file_symlink_rejected(self):
        kf = self.root / "real-key.txt"
        kf.write_text(base64.b64encode(KEY).decode())
        kf.chmod(0o600)
        link = self.root / "link-key.txt"
        link.symlink_to(kf)
        with self.assertRaises(BackupError):
            load_key(link)

    def test_verify_sqlite_bytes_closes_connection_before_temp_cleanup(self):
        # Regression (#379 cross-host DR drill): sqlite3's connection
        # context manager commits/rolls back but does not close, so an
        # unclosed probe connection held probe.sqlite3 open and the
        # TemporaryDirectory cleanup raised WinError 32 on Windows.
        # Simulate Windows semantics on any platform: temp cleanup is
        # refused (PermissionError, like WinError 32) while any probe
        # connection is still usable, i.e. not closed.
        real_connect = sqlite3.connect
        real_tempdir = tempfile.TemporaryDirectory
        opened = []

        def tracking_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            opened.append(conn)
            return conn

        class WindowsTempDir:
            def __init__(self, *args, **kwargs):
                self._inner = real_tempdir(*args, **kwargs)

            def __enter__(self):
                return self._inner.__enter__()

            def __exit__(self, *exc):
                for conn in opened:
                    try:
                        conn.execute("SELECT 1")
                    except sqlite3.ProgrammingError:
                        continue  # closed: handle released, cleanup ok
                    raise PermissionError(
                        "[WinError 32] probe.sqlite3 is in use by an "
                        "unclosed sqlite3 connection")
                return self._inner.__exit__(*exc)

        with mock.patch.object(encrypted_backup.sqlite3, "connect",
                               tracking_connect), \
                mock.patch.object(encrypted_backup.tempfile,
                                  "TemporaryDirectory", WindowsTempDir):
            verify_sqlite_bytes(self.plain)
            self.assertEqual(len(opened), 1)
            # Failure path must close too, not just the happy path.
            with self.assertRaises(BackupError):
                verify_sqlite_bytes(SQLITE_MAGIC + b"\x00" * 512)
            self.assertEqual(len(opened), 2)
        for conn in opened:
            with self.assertRaises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")

    def test_verify_writes_nothing(self):
        backup_file(self.db, self.enc, KEY)
        before = sorted(p.name for p in self.root.iterdir())
        info = verify_file(self.enc, KEY)
        self.assertTrue(info["verified"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_key_loading_fail_closed(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(BackupError):
                load_key()
        with mock.patch.dict(os.environ,
                             {"OSIRIS_BACKUP_KEY": "too-short"}):
            with self.assertRaises(BackupError):
                load_key()
        with mock.patch.dict(os.environ, {"OSIRIS_BACKUP_KEY": KEY.hex()}):
            self.assertEqual(load_key(), KEY)
        with mock.patch.dict(
                os.environ,
                {"OSIRIS_BACKUP_KEY": base64.b64encode(KEY).decode()}):
            self.assertEqual(load_key(), KEY)

    def test_key_file_permissions_enforced(self):
        kf = self.root / "key.txt"
        kf.write_text(base64.b64encode(KEY).decode())
        kf.chmod(0o644)
        with self.assertRaises(BackupError):
            load_key(kf)
        kf.chmod(0o600)
        self.assertEqual(load_key(kf), KEY)

    def test_cli_keygen_backup_restore(self):
        script = Path(__file__).resolve().parent / "encrypted_backup.py"
        kf = self.root / "key.txt"
        env = {k: v for k, v in os.environ.items()
               if k != "OSIRIS_BACKUP_KEY"}
        subprocess.run([sys.executable, str(script), "keygen", str(kf)],
                       check=True, capture_output=True, env=env)
        self.assertEqual(stat.S_IMODE(kf.stat().st_mode), 0o600)
        with self.assertRaises(subprocess.CalledProcessError):
            subprocess.run([sys.executable, str(script), "keygen", str(kf)],
                           check=True, capture_output=True, env=env)
        subprocess.run([sys.executable, str(script), "backup", str(self.db),
                        str(self.enc), "--key-file", str(kf)],
                       check=True, capture_output=True, env=env)
        out = self.root / "restored.sqlite3"
        subprocess.run([sys.executable, str(script), "restore", str(self.enc),
                        str(out), "--key-file", str(kf)],
                       check=True, capture_output=True, env=env)
        with sqlite3.connect(str(out)) as conn:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchall(),
                             [("paper-only",)])
        # No key anywhere -> nonzero, no output.
        out2 = self.root / "restored2.sqlite3"
        proc = subprocess.run(
            [sys.executable, str(script), "restore", str(self.enc),
             str(out2)], capture_output=True, env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(out2.exists())


class RestoreGuardTests(unittest.TestCase):
    """#322 duplicate/split-brain, stale, corruption, partial-restore."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "ledger.sqlite3"
        self.plain = make_sqlite(self.db)
        self.enc = self.root / "ledger.sqlite3.enc"
        self.info = backup_file(self.db, self.enc, KEY)

    def receipts(self):
        return sorted(self.root.glob(RECEIPT_PREFIX + "*.json"))

    def test_duplicate_restore_refused_even_after_dest_deleted(self):
        out = self.root / "restored.sqlite3"
        info = restore_file(self.enc, out, KEY)
        self.assertEqual(len(self.receipts()), 1)
        receipt = json.loads(self.receipts()[0].read_text())
        self.assertEqual(receipt["backup_id"], info["backup_id"])
        self.assertEqual(receipt["guard_scope"],
                         "same_destination_directory_only")
        self.assertFalse(receipt["live_trading_authorized"])
        self.assertNotIn(b"paper-only", self.receipts()[0].read_bytes())
        with self.assertRaisesRegex(BackupError, "duplicate_restore"):
            restore_file(self.enc, self.root / "second.sqlite3", KEY)
        self.assertFalse((self.root / "second.sqlite3").exists())
        out.unlink()  # deleting the copy must not re-arm the backup
        with self.assertRaisesRegex(BackupError, "duplicate_restore"):
            restore_file(self.enc, out, KEY)
        self.assertFalse(out.exists())

    def test_duplicate_override_is_explicit_and_recorded(self):
        restore_file(self.enc, self.root / "a.sqlite3", KEY)
        restore_file(self.enc, self.root / "b.sqlite3", KEY,
                     allow_duplicate_restore=True)
        overrides = [json.loads(r.read_text()) for r in self.receipts()
                     if json.loads(r.read_text())
                     ["duplicate_or_stale_override"]]
        self.assertEqual(len(overrides), 1)

    def test_restore_into_fresh_directory_allowed(self):
        restore_file(self.enc, self.root / "a.sqlite3", KEY)
        fresh = self.root / "recovery-host-dir"
        restore_file(self.enc, fresh / "a.sqlite3", KEY)  # DR target dir
        # WAL online-backup snapshot bytes may differ from the source
        # file (change counter); hash + content must match the backup.
        restored = (fresh / "a.sqlite3").read_bytes()
        self.assertEqual(hashlib.sha256(restored).hexdigest(),
                         self.info["plaintext_sha256"])
        with sqlite3.connect(str(fresh / "a.sqlite3")) as conn:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchall(),
                             [("paper-only",)])

    def test_stale_backup_refused_after_newer_restore(self):
        newer_db = self.root / "newer.sqlite3"
        make_sqlite(newer_db)
        newer_enc = self.root / "newer.sqlite3.enc"
        backup_file(newer_db, newer_enc, KEY)
        restore_file(newer_enc, self.root / "live.sqlite3", KEY)
        with self.assertRaisesRegex(BackupError, "stale_backup_restore"):
            restore_file(self.enc, self.root / "rolled-back.sqlite3", KEY)
        self.assertFalse((self.root / "rolled-back.sqlite3").exists())

    def test_unreadable_receipt_fails_closed(self):
        (self.root / (RECEIPT_PREFIX + "deadbeef.json")).write_text("{nope")
        with self.assertRaisesRegex(BackupError, "receipt_unreadable"):
            restore_file(self.enc, self.root / "a.sqlite3", KEY)
        self.assertFalse((self.root / "a.sqlite3").exists())

    def test_failed_restore_claims_no_receipt_and_can_retry(self):
        out = self.root / "a.sqlite3"
        with self.assertRaises(BackupError):
            restore_file(self.enc, out, os.urandom(32))
        self.assertEqual(self.receipts(), [])
        restore_file(self.enc, out, KEY)  # correct key still works
        self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(),
                         self.info["plaintext_sha256"])
        with sqlite3.connect(str(out)) as conn:
            self.assertEqual(conn.execute("SELECT v FROM t").fetchall(),
                             [("paper-only",)])

    def test_corruption_variants_refused_no_partial(self):
        blob = self.enc.read_bytes()
        variants = {
            "appended": blob + b"X",
            "truncated_ciphertext": blob[:len(blob) // 2],
            "nonce_flip": blob[:60] + bytes([blob[60] ^ 1]) + blob[61:],
            "magic_flip": bytes([blob[0] ^ 1]) + blob[1:],
        }
        for name, mutated in variants.items():
            bad = self.root / (name + ".enc")
            bad.write_bytes(mutated)
            dest = self.root / (name + ".sqlite3")
            with self.assertRaises(BackupError, msg=name):
                restore_file(bad, dest, KEY)
            self.assertFalse(dest.exists(), name)
        self.assertEqual(self.receipts(), [])
        self.assertEqual(list(self.root.glob(".osiris-enc-*")), [])

    def test_partial_restore_corrupt_payload_no_output(self):
        for payload in (SQLITE_MAGIC + b"\x00" * 500, b"not sqlite at all"):
            bad = self.root / "bad.enc"
            bad.write_bytes(encrypt_backup(payload, KEY, "x.sqlite3"))
            dest = self.root / "bad.sqlite3"
            with self.assertRaises(BackupError):
                restore_file(bad, dest, KEY)
            self.assertFalse(dest.exists())
            bad.unlink()
        self.assertEqual(self.receipts(), [])
        self.assertEqual(list(self.root.glob(".osiris-enc-*")), [])

    def test_concurrent_duplicate_restore_exactly_one_wins(self):
        import threading
        results = []

        def attempt(name):
            try:
                restore_file(self.enc, self.root / name, KEY)
                results.append("ok")
            except BackupError:
                results.append("refused")

        threads = [threading.Thread(target=attempt,
                                     args=(f"race{i}.sqlite3",))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["ok"] + ["refused"] * 7)
        self.assertEqual(len(self.receipts()), 1)

    def test_existing_dest_content_never_overwritten(self):
        dest = self.root / "live.sqlite3"
        dest.write_bytes(b"live-state")
        with self.assertRaisesRegex(BackupError, "destination_exists"):
            restore_file(self.enc, dest, KEY)
        self.assertEqual(dest.read_bytes(), b"live-state")
        self.assertEqual(self.receipts(), [])

    def test_backup_ids_unique_and_legacy_backup_still_guarded(self):
        other = self.root / "other.enc"
        info_a = backup_file(self.db, other, KEY)
        self.assertEqual(len(info_a["backup_id"]), 32)
        # Simulate a pre-backup_id backup by stripping the field would
        # break the AAD, so exercise the derived-id path directly.
        from encrypted_backup import backup_id_of
        header = {"plaintext_sha256": "a" * 64,
                  "created_at_utc": "2026-12-22T00:00:00+00:00"}
        self.assertEqual(backup_id_of(header), backup_id_of(dict(header)))
        self.assertEqual(len(backup_id_of(header)), 32)


class VerifyEncryptedDrArtifactsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        db = self.root / "src.sqlite3"
        make_sqlite(db)
        self.enc = self.root / "local-paper-backup.sqlite3.enc"
        info = backup_file(db, self.enc, KEY)
        db.unlink()
        self.report = {
            "schema": "osiris.local-encrypted-dr-drill.v1",
            "status": "passed",
            "commit_sha": "a" * 40,
            "scope": "single-host-temporary-sqlite-paper-ledger-encrypted-backup",
            "temporary_fixture_only": True,
            "independent_hosts_verified": False,
            "production_service_recovery_verified": False,
            "real_dr_failover_tested": False,
            "encrypted_backup_tested": True,
            "cipher": "AES-256-GCM",
            "key_id": info["key_id"],
            "wrong_key_restore_rejected": True,
            "duplicate_restore_rejected_same_directory": True,
            "stale_backup_restore_rejected_same_directory": True,
            "tampered_backup_restore_rejected": True,
            "partial_restore_left_no_output": True,
            "restore_guard_scope": "same_destination_directory_only",
            "plaintext_retained_in_artifacts": False,
            "live_execution": False,
            "live_trading_authorized": False,
            "broker_order_submitted": False,
            "backup_file": "local-paper-backup.sqlite3.enc",
            "backup_sha256": hashlib.sha256(
                self.enc.read_bytes()).hexdigest(),
            "backup_plaintext_sha256": info["plaintext_sha256"],
            "restored_plaintext_sha256": info["plaintext_sha256"],
            "fills_at_backup": 1, "fills_before_failure": 2,
            "fills_restored": 1,
            "backup_completed_at_utc": "2026-12-23T00:00:00+00:00",
            "failure_injected_at_utc": "2026-12-23T00:00:00.020000+00:00",
            "rto_measured_s_local_only": 0.05,
            "rpo_measured_events_local_only": 1,
            "rpo_measured_time_s_local_only": 0.02,
            "rto_target_s_declared": None,
            "rpo_target_events_declared": None,
            "rto_target_met_local_only": None,
            "rpo_target_met_local_only": None,
            "rto_slo_certified": False, "rpo_slo_certified": False,
            "t18_release_gate_accepted": False,
        }
        self._write()

    def _write(self):
        (self.root / "local-encrypted-dr-report.json").write_text(
            json.dumps(self.report, sort_keys=True, indent=2) + "\n")
        manifest = self.root / "sha256-manifest.txt"
        manifest.write_text("".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
            for p in sorted(self.root.iterdir()) if p != manifest))

    def test_valid_with_and_without_key(self):
        self.assertEqual(verify(self.root), [])
        self.assertEqual(verify(self.root, KEY), [])
        self.assertTrue(verify(self.root, os.urandom(32)))

    def test_promoted_claims_rejected(self):
        for field in ("independent_hosts_verified",
                      "production_service_recovery_verified",
                      "real_dr_failover_tested", "rto_slo_certified",
                      "rpo_slo_certified", "t18_release_gate_accepted",
                      "live_trading_authorized",
                      "plaintext_retained_in_artifacts"):
            self.report[field] = True
            self._write()
            self.assertTrue(verify(self.root), field)
            self.report[field] = False
        for field in ("duplicate_restore_rejected_same_directory",
                      "stale_backup_restore_rejected_same_directory",
                      "tampered_backup_restore_rejected",
                      "partial_restore_left_no_output"):
            self.report[field] = False
            self._write()
            self.assertTrue(verify(self.root), field)
            self.report[field] = True
        self._write()
        self.assertEqual(verify(self.root), [])

    def test_plaintext_artifact_rejected(self):
        make_sqlite(self.root / "local-paper-backup.sqlite3")
        self.assertTrue(verify(self.root))

    def test_rpo_arithmetic_and_manifest_tamper_rejected(self):
        self.report["rpo_measured_events_local_only"] = 0
        self._write()
        self.assertIn("rpo_event_arithmetic_mismatch", verify(self.root))
        self.report["rpo_measured_events_local_only"] = 1
        self._write()
        (self.root / "sha256-manifest.txt").write_text("0" * 64 + "  x\n")
        self.assertIn("manifest_mismatch", verify(self.root))


    def test_nan_rto_rejected(self):
        self.report["rto_measured_s_local_only"] = float("nan")
        self._write()
        self.assertTrue(any("rto" in e for e in verify(self.root)))

    def test_extra_promoted_claim_field_rejected(self):
        # Subset checking let an added promotion claim through.
        self.report["independent_drill_passed"] = True
        self._write()
        self.assertIn("invalid_report_fields", verify(self.root))
        del self.report["independent_drill_passed"]
        del self.report["cipher"]  # missing field is also invalid
        self._write()
        self.assertIn("invalid_report_fields", verify(self.root))

    def test_target_met_must_agree_with_measured(self):
        self.report["rto_target_s_declared"] = 0.01  # measured 0.05
        self.report["rto_target_met_local_only"] = True
        self._write()
        self.assertIn("invalid_rto_target_met_local_only",
                      verify(self.root))
        self.report["rto_target_met_local_only"] = False
        self.report["rpo_target_met_local_only"] = True  # no target
        self._write()
        self.assertIn("invalid_rpo_target_met_local_only",
                      verify(self.root))

    def test_rpo_time_must_agree_with_timestamps(self):
        self.report["rpo_measured_time_s_local_only"] = 999.0
        self._write()
        self.assertIn("rpo_time_timestamp_mismatch", verify(self.root))
        self.report["rpo_measured_time_s_local_only"] = 0.02
        self.report["failure_injected_at_utc"] = \
            "2026-12-22T23:59:59+00:00"
        self._write()
        self.assertIn("failure_before_backup_completed",
                      verify(self.root))

    def test_malformed_digest_and_key_id_rejected(self):
        self.report["backup_plaintext_sha256"] = "not-a-hash"
        self.report["restored_plaintext_sha256"] = "not-a-hash"
        self.report["key_id"] = "xyz"
        self._write()
        errors = verify(self.root)
        self.assertIn("invalid_backup_plaintext_sha256", errors)
        self.assertIn("invalid_key_id", errors)


class KeyRotationAndRestoreGuardTests(unittest.TestCase):
    """#379 rotation preserves identity; future/wrong-source refused."""

    NEW_KEY = bytes(range(32, 64))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "ledger.sqlite3"
        make_sqlite(self.db)
        self.enc = self.root / "ledger.sqlite3.enc"
        self.info = backup_file(self.db, self.enc, KEY)

    def test_rotation_preserves_identity_and_age(self):
        from encrypted_backup import rotate_backup_file
        rotated = self.root / "rotated.enc"
        result = rotate_backup_file(self.enc, rotated, KEY, self.NEW_KEY)
        self.assertTrue(result["identity_preserved"])
        self.assertFalse(result["independent_hosts_verified"])
        self.assertFalse(result["live_trading_authorized"])
        self.assertEqual(result["backup_id"], self.info["backup_id"])
        self.assertNotEqual(result["old_key_id"], result["new_key_id"])
        # Old key no longer opens the rotated backup; new key does,
        # with the original created_at (age not refreshed).
        with self.assertRaises(BackupError):
            verify_file(rotated, KEY)
        info = verify_file(rotated, self.NEW_KEY)
        self.assertEqual(info["backup_id"], self.info["backup_id"])
        self.assertEqual(info["source_name"], "ledger.sqlite3")
        original = verify_file(self.enc, KEY)
        self.assertEqual(info["backup_created_at_utc"],
                         original["backup_created_at_utc"])
        self.assertEqual(info["plaintext_sha256"],
                         self.info["plaintext_sha256"])
        # Source untouched; restore under the new key works once, and
        # the original backup is then a duplicate (same backup_id):
        # rotation did not re-arm the restore guard.
        self.assertTrue(verify_file(self.enc, KEY)["verified"])
        restore_file(rotated, self.root / "restored.sqlite3", self.NEW_KEY)
        with self.assertRaisesRegex(BackupError, "duplicate_restore"):
            restore_file(self.enc, self.root / "second.sqlite3", KEY)

    def test_rotation_refuses_same_weak_wrong_and_overwrite(self):
        from encrypted_backup import rotate_backup_file
        with self.assertRaisesRegex(BackupError, "same_key"):
            rotate_backup_file(self.enc, self.root / "a.enc", KEY, KEY)
        with self.assertRaisesRegex(BackupError, "weak"):
            rotate_backup_file(self.enc, self.root / "b.enc",
                               KEY, bytes(32))
        with self.assertRaises(BackupError):
            rotate_backup_file(self.enc, self.root / "c.enc",
                               os.urandom(32), self.NEW_KEY)
        with self.assertRaisesRegex(BackupError, "destination_exists"):
            rotate_backup_file(self.enc, self.enc, KEY, self.NEW_KEY)
        for name in ("a.enc", "b.enc", "c.enc"):
            self.assertFalse((self.root / name).exists(), name)

    def test_future_dated_backup_refused_no_receipt_poison(self):
        from datetime import datetime, timedelta, timezone
        future = encrypt_backup(
            self.db.read_bytes(), KEY, "ledger.sqlite3",
            created_at_utc=(datetime.now(timezone.utc)
                            + timedelta(days=365)).isoformat())
        bad = self.root / "future.enc"
        bad.write_bytes(future)
        dest = self.root / "future-restored.sqlite3"
        with self.assertRaisesRegex(BackupError, "created_in_future"):
            restore_file(bad, dest, KEY)
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.root.glob(RECEIPT_PREFIX + "*.json")),
                         [])
        # The genuine backup still restores afterwards (not "stale").
        restore_file(self.enc, self.root / "ok.sqlite3", KEY)

    def test_expect_source_name_guard(self):
        with self.assertRaisesRegex(BackupError, "source_name_mismatch"):
            restore_file(self.enc, self.root / "x.sqlite3", KEY,
                         expect_source_name="research_lab.sqlite3")
        self.assertFalse((self.root / "x.sqlite3").exists())
        with self.assertRaisesRegex(BackupError, "source_name_mismatch"):
            verify_file(self.enc, KEY,
                        expect_source_name="research_lab.sqlite3")
        restore_file(self.enc, self.root / "y.sqlite3", KEY,
                     expect_source_name="ledger.sqlite3")

    def test_oversized_backup_refused_before_decrypt(self):
        from encrypted_backup import MAX_BACKUP_BYTES
        big = self.root / "big.enc"
        with big.open("wb") as handle:  # sparse, no real 1 GiB write
            handle.write(MAGIC)
            handle.truncate(MAX_BACKUP_BYTES + 1)
        with self.assertRaisesRegex(BackupError, "backup_too_large"):
            verify_file(big, KEY)
        with self.assertRaisesRegex(BackupError, "backup_too_large"):
            restore_file(big, self.root / "big.sqlite3", KEY)
        self.assertFalse((self.root / "big.sqlite3").exists())


class ShellHarnessTests(unittest.TestCase):
    def test_non_destructive_and_honest_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "osiris.sqlite3"
            plain = make_sqlite(db)
            script = Path(__file__).resolve().parent / \
                "dr_recovery_evidence.sh"
            proc = subprocess.run(
                ["bash", str(script), str(db), str(root / "ev")],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(db.read_bytes(), plain)  # source untouched
            self.assertIn("not DR evidence", proc.stdout)
            self.assertNotIn("RTO/RPO evidence OK", proc.stdout)
            missing = subprocess.run(
                ["bash", str(script), str(root / "nope.sqlite3"),
                 str(root / "ev2")], capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)


class BackupRetentionFreshnessTests(unittest.TestCase):
    """#379/#322 retention + RPO freshness: verified-only pruning."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = __import__("datetime").datetime(
            2026, 12, 23, tzinfo=__import__("datetime").timezone.utc)

    def _backup(self, name, days_ago, key=KEY):
        import encrypted_backup
        from datetime import datetime, timedelta, timezone

        moment = self.now - timedelta(days=days_ago)

        class _Fixed(datetime):
            @classmethod
            def now(cls, tz=None):
                return moment.astimezone(tz) if tz else moment

        with mock.patch.object(encrypted_backup, "datetime", _Fixed):
            blob = encrypt_backup(b"paper-state-" + name.encode(),
                                  key, name)
        path = self.root / name
        path.write_bytes(blob)
        return path

    def test_prune_keeps_newest_and_recent_deletes_only_verified_old(self):
        from backup_retention import apply_retention, plan_retention
        self._backup("old1.enc", 90)
        self._backup("old2.enc", 80)
        self._backup("recent.enc", 2)
        newest = self._backup("newest.enc", 1)
        plan = plan_retention(self.root, KEY, keep_last=1,
                              max_age_days=30, now=self.now)
        self.assertEqual({r["name"] for r in plan["delete"]},
                         {"old1.enc", "old2.enc"})
        deleted = apply_retention(plan)
        self.assertEqual(sorted(deleted), ["old1.enc", "old2.enc"])
        self.assertTrue(newest.exists())
        self.assertTrue((self.root / "recent.enc").exists())

    def test_unverified_and_non_backup_files_never_deleted(self):
        from backup_retention import apply_retention, plan_retention
        self._backup("old.enc", 90)
        self._backup("newest.enc", 1)
        tampered = self._backup("tampered.enc", 95)
        blob = bytearray(tampered.read_bytes())
        blob[-1] ^= 1
        tampered.write_bytes(bytes(blob))
        (self.root / "notes.txt").write_text("keep me")
        wrong_key = self._backup("wrongkey.enc", 96, key=bytes(range(32, 64)))
        plan = plan_retention(self.root, KEY, keep_last=1,
                              max_age_days=30, now=self.now)
        apply_retention(plan)
        self.assertTrue(tampered.exists())
        self.assertTrue(wrong_key.exists())
        self.assertTrue((self.root / "notes.txt").exists())
        self.assertFalse((self.root / "old.enc").exists())
        reasons = {r["name"] for r in plan["kept_unverified"]}
        self.assertTrue({"tampered.enc", "wrongkey.enc", "notes.txt"}
                        <= reasons)

    def test_keep_last_floor_and_policy_validation(self):
        from backup_retention import RetentionError, plan_retention
        self._backup("only.enc", 365)
        plan = plan_retention(self.root, KEY, keep_last=1,
                              max_age_days=0, now=self.now)
        self.assertEqual(plan["delete"], [])  # newest never deleted
        with self.assertRaises(RetentionError):
            plan_retention(self.root, KEY, keep_last=0,
                           max_age_days=30, now=self.now)

    def test_freshness_uses_newest_verified_only(self):
        from backup_retention import freshness
        self._backup("old.enc", 10)
        stale = freshness(self.root, KEY, rpo_max_age_seconds=86400,
                          now=self.now)
        self.assertFalse(stale["fresh"])
        self.assertEqual(stale["reason"], "rpo_budget_exceeded")
        self.assertFalse(stale["independent_hosts_verified"])
        self._backup("fresh.enc", 0)
        ok = freshness(self.root, KEY, rpo_max_age_seconds=86400,
                       now=self.now)
        self.assertTrue(ok["fresh"])

    def test_duplicate_backup_id_copies_are_prunable(self):
        # Keep-last keyed on backup_id kept every duplicate forever.
        from backup_retention import apply_retention, plan_retention
        original = self._backup("a-dup.enc", 90)
        (self.root / "b-dup.enc").write_bytes(original.read_bytes())
        plan = plan_retention(self.root, KEY, keep_last=1,
                              max_age_days=30, now=self.now)
        # Exactly one copy (the keep-last row) survives; keying
        # keep-last on backup_id kept both duplicates forever.
        self.assertEqual({r["name"] for r in plan["delete"]},
                         {"a-dup.enc"})
        apply_retention(plan)
        self.assertTrue((self.root / "b-dup.enc").exists())

    def test_freshness_no_verified_backup_fails_closed(self):
        from backup_retention import freshness
        (self.root / "junk.enc").write_bytes(b"not a backup")
        result = freshness(self.root, KEY, rpo_max_age_seconds=3600,
                           now=self.now)
        self.assertFalse(result["fresh"])
        self.assertEqual(result["reason"], "no_verified_backup")


if __name__ == "__main__":
    unittest.main()
