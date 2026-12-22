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
from encrypted_backup import (  # noqa: E402
    BackupError, MAGIC, SQLITE_MAGIC, backup_file, decrypt_backup,
    encrypt_backup, load_key, restore_file, verify_file,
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
            "rto_measured_s_local_only": 0.05,
            "rpo_measured_events_local_only": 1,
            "rpo_measured_time_s_local_only": 0.02,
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


if __name__ == "__main__":
    unittest.main()
