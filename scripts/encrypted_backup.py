#!/usr/bin/env python3
"""Encrypted backup/restore for OSIRIS paper state (#379).

AES-256-GCM with a raw 32-byte key supplied via environment
(``OSIRIS_BACKUP_KEY``, base64 or hex) or a key file. The key is never
accepted on the command line (visible in ``ps``), never logged, and there
is no plaintext fallback: missing/weak key, tampered ciphertext, header
mismatch, or a failed integrity check all fail closed with no partial
output left behind.

File format::

    magic b"OSIRIS-ENC-BACKUP-v1\\n" | uint32be header_len | header JSON
    | 12-byte nonce | AES-256-GCM ciphertext+tag

The magic, length and header JSON are bound as GCM additional data, so
any header edit (timestamp, plaintext hash, key id) breaks decryption.

This is local tooling. An encrypted backup produced and restored on one
host is NOT independent-host disaster-recovery evidence (#379/#322);
that still requires a second physical machine and measured RTO/RPO.
PAPER-ONLY: nothing here authorizes live trading.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import struct
import sys
import tempfile
from urllib.request import pathname2url

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"OSIRIS-ENC-BACKUP-v1\n"
SCHEMA = "osiris.encrypted-backup.v1"
CIPHER = "AES-256-GCM"
KEY_ENV = "OSIRIS_BACKUP_KEY"
NONCE_LEN = 12
MAX_HEADER_LEN = 65536
SQLITE_MAGIC = b"SQLite format 3\x00"
_HEADER_KEYS = {
    "schema", "cipher", "key_id", "created_at_utc", "source_name",
    "plaintext_sha256", "plaintext_size", "live_trading_authorized",
}
_HEX16 = re.compile(r"[0-9a-f]{16}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class BackupError(RuntimeError):
    """Fail-closed error; message is a stable machine-readable code."""


def key_fingerprint(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


def _decode_key_material(raw: str) -> bytes:
    raw = raw.strip()
    if not raw:
        raise BackupError("backup_key_missing")
    for decoder in (
        lambda s: bytes.fromhex(s),
        lambda s: base64.b64decode(s, validate=True),
    ):
        try:
            decoded = decoder(raw)
        except (ValueError, binascii.Error):
            continue
        if len(decoded) == 32:
            return decoded
    raise BackupError("backup_key_must_be_32_bytes_hex_or_base64")


def load_key(key_file: Path | None = None) -> bytes:
    """Load the 32-byte key from a file (must not be group/world readable)
    or from the environment. Never from argv."""
    if key_file is not None:
        # Open once with O_NOFOLLOW and check the opened inode: a path
        # swapped for a symlink / world-readable file between a stat()
        # check and read_text() must not be honoured.
        try:
            fd = os.open(key_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise BackupError("backup_key_file_missing_or_symlink") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise BackupError("backup_key_file_missing_or_symlink")
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise BackupError("backup_key_file_permissions_too_open")
            raw_bytes = os.read(fd, 4097)
            if len(raw_bytes) > 4096:
                raise BackupError("backup_key_file_too_large")
        finally:
            os.close(fd)
        try:
            return _decode_key_material(raw_bytes.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise BackupError(
                "backup_key_must_be_32_bytes_hex_or_base64") from exc
    raw = os.environ.get(KEY_ENV, "")
    if not raw:
        raise BackupError("backup_key_missing")
    return _decode_key_material(raw)


def _atomic_write(dest: Path, data: bytes) -> None:
    if dest.exists() or dest.is_symlink():
        raise BackupError("destination_exists_refusing_overwrite")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".osiris-enc-")
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # link() fails if dest appeared since the exists() check above;
        # os.replace() would silently overwrite that racing file.
        try:
            os.link(tmp, dest)
        except FileExistsError as exc:
            raise BackupError(
                "destination_exists_refusing_overwrite") from exc
        tmp.unlink()
        dir_fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def encrypt_backup(plaintext: bytes, key: bytes, source_name: str) -> bytes:
    if len(key) != 32:
        raise BackupError("backup_key_must_be_32_bytes_hex_or_base64")
    if not plaintext:
        raise BackupError("plaintext_empty_refusing_backup")
    header = {
        "schema": SCHEMA,
        "cipher": CIPHER,
        "key_id": key_fingerprint(key),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_name": Path(source_name).name,
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "plaintext_size": len(plaintext),
        "live_trading_authorized": False,
    }
    header_bytes = json.dumps(header, sort_keys=True).encode("utf-8")
    prefix = MAGIC + struct.pack(">I", len(header_bytes)) + header_bytes
    nonce = os.urandom(NONCE_LEN)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, prefix)
    return prefix + nonce + ciphertext


def _parse(blob: bytes) -> tuple[dict, bytes, bytes]:
    """Return (header, aad_prefix, nonce+ciphertext) or fail closed."""
    if not blob.startswith(MAGIC):
        raise BackupError("not_an_encrypted_backup")
    rest = blob[len(MAGIC):]
    if len(rest) < 4:
        raise BackupError("truncated_backup")
    (header_len,) = struct.unpack(">I", rest[:4])
    if header_len == 0 or header_len > MAX_HEADER_LEN:
        raise BackupError("invalid_header_length")
    header_bytes = rest[4:4 + header_len]
    if len(header_bytes) != header_len:
        raise BackupError("truncated_backup")
    try:
        header = json.loads(header_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupError("invalid_header_json") from exc
    if not isinstance(header, dict):
        raise BackupError("invalid_header_json")
    if header.get("schema") != SCHEMA or header.get("cipher") != CIPHER:
        raise BackupError("unsupported_backup_schema_or_cipher")
    if header.get("live_trading_authorized") is not False:
        raise BackupError("live_trading_flag_not_false")
    # Exact, typed header: a hand-crafted (but key-holder-signed) header
    # missing fields used to crash restore/verify with KeyError instead
    # of failing closed, and extra fields were silently ignored.
    if set(header) != _HEADER_KEYS:
        raise BackupError("invalid_backup_header_fields")
    if not isinstance(header["key_id"], str) \
            or not _HEX16.fullmatch(header["key_id"]) \
            or not isinstance(header["plaintext_sha256"], str) \
            or not _HEX64.fullmatch(header["plaintext_sha256"]) \
            or type(header["plaintext_size"]) is not int \
            or header["plaintext_size"] < 1 \
            or not isinstance(header["source_name"], str) \
            or not header["source_name"] \
            or Path(header["source_name"]).name != header["source_name"]:
        raise BackupError("invalid_backup_header_fields")
    try:
        created = datetime.fromisoformat(header["created_at_utc"])
    except (TypeError, ValueError) as exc:
        raise BackupError("invalid_backup_header_fields") from exc
    if created.tzinfo is None:
        raise BackupError("invalid_backup_header_fields")
    payload = rest[4 + header_len:]
    if len(payload) < NONCE_LEN + 16:  # nonce + GCM tag minimum
        raise BackupError("truncated_backup")
    # GCM ciphertext is plaintext + 16-byte tag, exactly: appended or
    # truncated bytes are rejected before any decryption attempt.
    if len(payload) != NONCE_LEN + header["plaintext_size"] + 16:
        raise BackupError("backup_payload_size_mismatch")
    return header, MAGIC + rest[:4 + header_len], payload


def decrypt_backup(blob: bytes, key: bytes) -> tuple[dict, bytes]:
    if len(key) != 32:
        raise BackupError("backup_key_must_be_32_bytes_hex_or_base64")
    header, aad, payload = _parse(blob)
    if header.get("key_id") != key_fingerprint(key):
        raise BackupError("backup_key_id_mismatch")
    nonce, ciphertext = payload[:NONCE_LEN], payload[NONCE_LEN:]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise BackupError("decryption_failed_tampered_or_wrong_key") from exc
    if len(plaintext) != header.get("plaintext_size"):
        raise BackupError("plaintext_size_mismatch")
    if hashlib.sha256(plaintext).hexdigest() != header.get("plaintext_sha256"):
        raise BackupError("plaintext_hash_mismatch")
    return header, plaintext


def verify_sqlite_bytes(plaintext: bytes) -> None:
    if not plaintext.startswith(SQLITE_MAGIC):
        raise BackupError("restored_bytes_not_sqlite")
    with tempfile.TemporaryDirectory(prefix="osiris-restore-check-") as tmp:
        probe = Path(tmp) / "probe.sqlite3"
        probe.write_bytes(plaintext)
        try:
            with sqlite3.connect(
                    "file:" + pathname2url(str(probe)) + "?mode=ro", uri=True) as conn:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or row[0] != "ok":
                    raise BackupError("sqlite_integrity_failed")
                fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk:
                    raise BackupError("sqlite_foreign_key_failed")
        except sqlite3.DatabaseError as exc:
            raise BackupError("sqlite_integrity_failed") from exc


def _sqlite_snapshot(source: Path) -> bytes:
    """Consistent snapshot via the SQLite online-backup API.

    Reading the main database file's raw bytes misses every committed
    transaction still only in the ``-wal`` sidecar (and can tear a
    concurrent write), so a raw-byte backup of a live WAL ledger
    silently loses acknowledged paper fills. The backup API copies a
    transactionally consistent image including WAL contents.
    """
    with tempfile.TemporaryDirectory(prefix="osiris-backup-snap-") as tmp:
        snap = Path(tmp) / "snapshot.sqlite3"
        try:
            src = sqlite3.connect("file:" + pathname2url(str(source)) + "?mode=rw", uri=True)
            try:
                dst = sqlite3.connect(str(snap))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
        except sqlite3.DatabaseError as exc:
            raise BackupError("sqlite_snapshot_failed") from exc
        return snap.read_bytes()


def backup_file(source: Path, dest: Path, key: bytes) -> dict:
    if source.is_symlink() or not source.is_file():
        raise BackupError("source_missing_or_symlink")
    with source.open("rb") as handle:
        magic = handle.read(len(SQLITE_MAGIC))
    if magic.startswith(SQLITE_MAGIC):
        plaintext = _sqlite_snapshot(source.resolve())
        verify_sqlite_bytes(plaintext)
    elif source.suffix in (".sqlite3", ".db"):
        raise BackupError("source_claimed_sqlite_but_not_sqlite")
    else:
        plaintext = source.read_bytes()
    blob = encrypt_backup(plaintext, key, source.name)
    _atomic_write(dest, blob)
    return {
        "backup_file": dest.name,
        "backup_sha256": hashlib.sha256(blob).hexdigest(),
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "plaintext_size": len(plaintext),
        "key_id": key_fingerprint(key),
        "cipher": CIPHER,
    }


def restore_file(source: Path, dest: Path, key: bytes,
                 expect_sqlite: bool = True) -> dict:
    if source.is_symlink() or not source.is_file():
        raise BackupError("source_missing_or_symlink")
    if dest.exists() or dest.is_symlink():
        raise BackupError("destination_exists_refusing_overwrite")
    header, plaintext = decrypt_backup(source.read_bytes(), key)
    if expect_sqlite:
        verify_sqlite_bytes(plaintext)
    _atomic_write(dest, plaintext)
    return {
        "restored_file": dest.name,
        "plaintext_sha256": header["plaintext_sha256"],
        "plaintext_size": header["plaintext_size"],
        "backup_created_at_utc": header["created_at_utc"],
        "key_id": header["key_id"],
    }


def verify_file(source: Path, key: bytes, expect_sqlite: bool = True) -> dict:
    """Decrypt and integrity-check in memory; writes nothing."""
    if source.is_symlink() or not source.is_file():
        raise BackupError("source_missing_or_symlink")
    header, plaintext = decrypt_backup(source.read_bytes(), key)
    if expect_sqlite:
        verify_sqlite_bytes(plaintext)
    return {
        "verified": True,
        "plaintext_sha256": header["plaintext_sha256"],
        "plaintext_size": header["plaintext_size"],
        "backup_created_at_utc": header["created_at_utc"],
        "key_id": header["key_id"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "restore", "verify"):
        p = sub.add_parser(name)
        p.add_argument("source", type=Path)
        if name != "verify":
            p.add_argument("dest", type=Path)
        p.add_argument("--key-file", type=Path, default=None)
        if name != "backup":
            p.add_argument("--allow-non-sqlite", action="store_true")
    gen = sub.add_parser("keygen", help="write a new 32-byte key file (0600)")
    gen.add_argument("dest", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            key = os.urandom(32)
            _atomic_write(args.dest, (base64.b64encode(key).decode() + "\n").encode())
            print(json.dumps({"key_file": args.dest.name,
                              "key_id": key_fingerprint(key)}))
            return 0
        key = load_key(args.key_file)
        if args.command == "backup":
            result = backup_file(args.source, args.dest, key)
        elif args.command == "restore":
            result = restore_file(args.source, args.dest, key,
                                  expect_sqlite=not args.allow_non_sqlite)
        else:
            result = verify_file(args.source, key,
                                 expect_sqlite=not args.allow_non_sqlite)
    except BackupError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
