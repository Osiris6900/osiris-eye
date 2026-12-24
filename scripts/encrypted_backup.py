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

Restore guards (same state directory): a successful restore atomically
claims a receipt file ``.osiris-restore-receipt-<backup_id>.json`` in the
destination directory *before* the plaintext is published. Restoring the
same backup again into that directory (duplicate / split-brain writer),
or restoring a backup older than one already restored there (stale
rollback/replay), is refused unless the operator passes the explicit
``allow_duplicate_restore`` override. A crash after the claim leaves the
receipt behind, so a retry fails closed for operator investigation
instead of silently creating a second live copy. The guard is scoped to
one destination directory on one host: it cannot fence a restore into a
different directory or host, and stale ordering uses the backup header
timestamp, so cross-host split-brain still needs the writer lease /
independent-host drill. Receipts contain hashes/ids only, no plaintext.

Key rotation (``rotate``) re-encrypts an existing backup under a new
key while preserving its ``backup_id``, ``created_at_utc`` and
``source_name``: rotation must neither re-arm the duplicate/stale
restore guard nor make an old backup look fresh for RPO purposes.
Restore also refuses a future-dated backup (beyond a small clock-skew
allowance), because its receipt would poison the stale-restore guard
and block every real restore into that directory afterwards, and can
pin the expected ``source_name`` so the wrong database's backup is
not restored into a ledger path. Plaintext/backup sizes are bounded
so a hostile or corrupt file cannot exhaust memory before any
integrity check runs.

This is local tooling. An encrypted backup produced and restored on one
host is NOT independent-host disaster-recovery evidence (#379/#322);
that still requires a second physical machine and measured RTO/RPO.
PAPER-ONLY: nothing here authorizes live trading.
"""
from __future__ import annotations

import argparse
import base64
import binascii
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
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
# backup_id is optional so pre-backup_id (legacy) backups still parse;
# backup_id_of() derives a stable id for them. No other extra keys.
_HEADER_KEYS_WITH_ID = _HEADER_KEYS | {"backup_id"}
_HEX16 = re.compile(r"[0-9a-f]{16}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
RECEIPT_PREFIX = ".osiris-restore-receipt-"
RECEIPT_SCHEMA = "osiris.encrypted-backup.restore-receipt.v1"
# Hard bounds, checked before reading/decrypting: an unbounded
# read_bytes() of a hostile or corrupt "backup" is a memory-exhaustion
# failure in the recovery path itself. 1 GiB is far above any paper
# ledger this tooling serves; raising it is a deliberate code change.
MAX_PLAINTEXT_BYTES = 1 << 30
MAX_BACKUP_BYTES = MAX_PLAINTEXT_BYTES + MAX_HEADER_LEN + 4096
# A backup stamped further than this into the future is refused at
# restore time (see module docstring: receipt poisoning).
MAX_CLOCK_SKEW_SECONDS = 300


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
            if len(set(decoded)) == 1:
                raise BackupError("backup_key_weak_repeated_byte")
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
        # Publish without overwrite: link(2) fails if dest appeared since
        # the existence check, closing the TOCTOU window os.replace left.
        try:
            os.link(tmp, dest)
        except FileExistsError as exc:
            raise BackupError(
                "destination_exists_refusing_overwrite") from exc
        tmp.unlink()
        _fsync_dir(dest.parent)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encrypt_backup(plaintext: bytes, key: bytes, source_name: str,
                   *, backup_id: str | None = None,
                   created_at_utc: str | None = None) -> bytes:
    """Encrypt; ``backup_id``/``created_at_utc`` are preserved only by
    key rotation, so a rotated backup keeps its restore-guard identity
    and its true age instead of looking like a brand-new backup."""
    if len(key) != 32:
        raise BackupError("backup_key_must_be_32_bytes_hex_or_base64")
    if len(set(key)) == 1:
        # All-zero / repeated-byte keys are public knowledge, not keys.
        raise BackupError("backup_key_weak_repeated_byte")
    if not plaintext:
        raise BackupError("plaintext_empty_refusing_backup")
    if len(plaintext) > MAX_PLAINTEXT_BYTES:
        raise BackupError("plaintext_too_large_refusing_backup")
    if backup_id is not None and not _HEX32.fullmatch(backup_id):
        raise BackupError("invalid_backup_id")
    if created_at_utc is not None:
        _header_created_at({"created_at_utc": created_at_utc})
    header = {
        "schema": SCHEMA,
        "backup_id": backup_id or secrets.token_hex(16),
        "cipher": CIPHER,
        "key_id": key_fingerprint(key),
        "created_at_utc": created_at_utc
        or datetime.now(timezone.utc).isoformat(),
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
    # backup_id (duplicate/stale restore guard) is the one optional key,
    # so legacy backups without it still parse with a derived id.
    if set(header) not in (_HEADER_KEYS, _HEADER_KEYS_WITH_ID):
        raise BackupError("invalid_backup_header_fields")
    if "backup_id" in header and (
            not isinstance(header["backup_id"], str)
            or not _HEX32.fullmatch(header["backup_id"])):
        raise BackupError("invalid_backup_id")
    if not isinstance(header["key_id"], str) \
            or not _HEX16.fullmatch(header["key_id"]) \
            or not isinstance(header["plaintext_sha256"], str) \
            or not _HEX64.fullmatch(header["plaintext_sha256"]) \
            or type(header["plaintext_size"]) is not int \
            or header["plaintext_size"] < 1 \
            or header["plaintext_size"] > MAX_PLAINTEXT_BYTES \
            or not isinstance(header["source_name"], str) \
            or not header["source_name"] \
            or Path(header["source_name"]).name != header["source_name"]:
        raise BackupError("invalid_backup_header_fields")
    _header_created_at(header)  # fail closed on unparseable timestamp
    payload = rest[4 + header_len:]
    if len(payload) < NONCE_LEN + 16:  # nonce + GCM tag minimum
        raise BackupError("truncated_backup")
    # GCM ciphertext is plaintext + 16-byte tag, exactly: appended or
    # truncated bytes are rejected before any decryption attempt.
    if len(payload) != NONCE_LEN + header["plaintext_size"] + 16:
        raise BackupError("backup_payload_size_mismatch")
    return header, MAGIC + rest[:4 + header_len], payload


def _header_created_at(header: dict) -> datetime:
    raw = header.get("created_at_utc")
    if not isinstance(raw, str):
        raise BackupError("invalid_backup_created_at")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise BackupError("invalid_backup_created_at") from exc
    if parsed.tzinfo is None:
        raise BackupError("invalid_backup_created_at")
    return parsed


def backup_id_of(header: dict) -> str:
    """Header backup_id, or a derived id for pre-backup_id backups."""
    if header.get("backup_id"):
        return header["backup_id"]
    seed = (header["plaintext_sha256"] + "|"
            + header["created_at_utc"]).encode("utf-8")
    return hashlib.sha256(seed).hexdigest()[:32]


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
            # sqlite3's connection context manager only commits/rolls back
            # the transaction; it does NOT close the connection. Leaving
            # it open keeps a handle on probe.sqlite3, so the enclosing
            # TemporaryDirectory cleanup fails on Windows with WinError 32
            # (file in use) -- observed in the #379 cross-host DR drill
            # restoring a VM backup on Windows. Close explicitly.
            conn = sqlite3.connect(
                "file:" + pathname2url(str(probe)) + "?mode=ro", uri=True)
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or row[0] != "ok":
                    raise BackupError("sqlite_integrity_failed")
                fk = conn.execute("PRAGMA foreign_key_check").fetchall()
                if fk:
                    raise BackupError("sqlite_foreign_key_failed")
            finally:
                conn.close()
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


def _read_backup_blob(source: Path) -> bytes:
    """Read a backup file with the size bound enforced before and
    during the read (a file growing past the bound mid-read is also
    refused), so restore/verify never load an unbounded file."""
    if source.is_symlink() or not source.is_file():
        raise BackupError("source_missing_or_symlink")
    if source.stat().st_size > MAX_BACKUP_BYTES:
        raise BackupError("backup_too_large_refusing")
    with source.open("rb") as handle:
        blob = handle.read(MAX_BACKUP_BYTES + 1)
    if len(blob) > MAX_BACKUP_BYTES:
        raise BackupError("backup_too_large_refusing")
    return blob


def _check_expected_source(header: dict,
                           expect_source_name: str | None) -> None:
    if expect_source_name is not None \
            and header["source_name"] != Path(expect_source_name).name:
        raise BackupError("backup_source_name_mismatch")


def backup_file(source: Path, dest: Path, key: bytes) -> dict:
    if source.is_symlink() or not source.is_file():
        raise BackupError("source_missing_or_symlink")
    if source.stat().st_size > MAX_PLAINTEXT_BYTES:
        raise BackupError("plaintext_too_large_refusing_backup")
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
    header, _, _ = _parse(blob)
    _atomic_write(dest, blob)
    return {
        "backup_id": backup_id_of(header),
        "backup_file": dest.name,
        "backup_sha256": hashlib.sha256(blob).hexdigest(),
        "plaintext_sha256": hashlib.sha256(plaintext).hexdigest(),
        "plaintext_size": len(plaintext),
        "key_id": key_fingerprint(key),
        "cipher": CIPHER,
    }


def _claim_restore_receipt(dest: Path, header: dict,
                           allow_duplicate_restore: bool) -> Path:
    """Atomically claim this backup's restore in dest's directory.

    Refuses duplicate restores and stale rollbacks (a newer backup was
    already restored here). Unreadable receipts fail closed: without
    them, neither property can be proven. Returns the receipt path.
    """
    directory = dest.parent
    directory.mkdir(parents=True, exist_ok=True)
    backup_id = backup_id_of(header)
    created = _header_created_at(header)
    if not allow_duplicate_restore:
        for receipt in sorted(directory.glob(RECEIPT_PREFIX + "*.json")):
            if receipt.is_symlink() or not receipt.is_file():
                raise BackupError("restore_receipt_unsafe_fail_closed")
            try:
                prior = json.loads(receipt.read_text(encoding="utf-8"))
                prior_created = datetime.fromisoformat(
                    prior["backup_created_at_utc"])
                prior_id = prior["backup_id"]
                if prior.get("schema") != RECEIPT_SCHEMA or \
                        prior_created.tzinfo is None:
                    raise ValueError("bad receipt")
            except (ValueError, KeyError, TypeError, OSError) as exc:
                raise BackupError(
                    "restore_receipt_unreadable_fail_closed") from exc
            if prior_id == backup_id:
                raise BackupError("duplicate_restore_refused")
            if prior_created > created:
                raise BackupError("stale_backup_restore_refused")
    suffix = backup_id + (("-override-" + secrets.token_hex(4))
                          if allow_duplicate_restore else "")
    receipt_path = directory / (RECEIPT_PREFIX + suffix + ".json")
    payload = {
        "schema": RECEIPT_SCHEMA,
        "backup_id": backup_id,
        "backup_created_at_utc": header["created_at_utc"],
        "plaintext_sha256": header["plaintext_sha256"],
        "restored_file": dest.name,
        "restored_at_utc": datetime.now(timezone.utc).isoformat(),
        "key_id": header["key_id"],
        "duplicate_or_stale_override": bool(allow_duplicate_restore),
        "guard_scope": "same_destination_directory_only",
        "live_trading_authorized": False,
    }
    try:
        fd = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                     0o600)
    except FileExistsError as exc:
        raise BackupError("duplicate_restore_refused") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(directory)
    except BaseException:
        receipt_path.unlink(missing_ok=True)
        raise
    return receipt_path


def restore_file(source: Path, dest: Path, key: bytes,
                 expect_sqlite: bool = True,
                 allow_duplicate_restore: bool = False,
                 expect_source_name: str | None = None,
                 now: datetime | None = None) -> dict:
    if dest.exists() or dest.is_symlink():
        raise BackupError("destination_exists_refusing_overwrite")
    # Decrypt + integrity-check fully in memory before claiming the
    # restore, so a refused restore leaves no dest, receipt or temp
    # file and may be retried with the correct key/bytes.
    header, plaintext = decrypt_backup(_read_backup_blob(source), key)
    _check_expected_source(header, expect_source_name)
    # A future-dated backup's receipt would make every genuine backup
    # look "stale" in this directory forever. Refuse before claiming;
    # the operator fixes the clock / re-takes the backup instead.
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise BackupError("now_must_be_timezone_aware")
    if _header_created_at(header) > moment + timedelta(
            seconds=MAX_CLOCK_SKEW_SECONDS):
        raise BackupError("backup_created_in_future_refused")
    if expect_sqlite:
        verify_sqlite_bytes(plaintext)
    receipt = _claim_restore_receipt(dest, header, allow_duplicate_restore)
    try:
        _atomic_write(dest, plaintext)
    except BaseException:
        if not dest.exists():
            # Publish provably did not happen; release the claim so the
            # operator can retry. A hard crash cannot run this cleanup,
            # leaving the receipt as a fail-closed marker instead.
            receipt.unlink(missing_ok=True)
        raise
    return {
        "backup_id": backup_id_of(header),
        "restored_file": dest.name,
        "restore_receipt_file": receipt.name,
        "plaintext_sha256": header["plaintext_sha256"],
        "plaintext_size": header["plaintext_size"],
        "backup_created_at_utc": header["created_at_utc"],
        "key_id": header["key_id"],
    }


def verify_file(source: Path, key: bytes, expect_sqlite: bool = True,
                expect_source_name: str | None = None) -> dict:
    """Decrypt and integrity-check in memory; writes nothing."""
    header, plaintext = decrypt_backup(_read_backup_blob(source), key)
    _check_expected_source(header, expect_source_name)
    if expect_sqlite:
        verify_sqlite_bytes(plaintext)
    return {
        "verified": True,
        "backup_id": backup_id_of(header),
        "source_name": header["source_name"],
        "plaintext_sha256": header["plaintext_sha256"],
        "plaintext_size": header["plaintext_size"],
        "backup_created_at_utc": header["created_at_utc"],
        "key_id": header["key_id"],
    }


def rotate_backup_file(source: Path, dest: Path, old_key: bytes,
                       new_key: bytes,
                       expect_sqlite: bool = True) -> dict:
    """Re-encrypt an existing backup under a new key (#379).

    Identity is preserved on purpose: same ``backup_id`` (the
    duplicate/stale restore guard still recognises it), same
    ``created_at_utc`` (retention/freshness age stays honest), same
    ``source_name`` and plaintext hash; only the key, nonce and
    ciphertext change. The rotated blob is decrypt-verified under the
    new key before it is published, and the source file is untouched,
    so a failed rotation loses nothing. Same-key "rotation" and weak
    new keys are refused. Local tooling only: rotating a backup on
    one host is not independent-host DR evidence.
    """
    if dest.exists() or dest.is_symlink():
        raise BackupError("destination_exists_refusing_overwrite")
    if len(new_key) != 32:
        raise BackupError("backup_key_must_be_32_bytes_hex_or_base64")
    if len(set(new_key)) == 1:
        raise BackupError("backup_key_weak_repeated_byte")
    if new_key == old_key:
        raise BackupError("backup_key_rotation_same_key_refused")
    header, plaintext = decrypt_backup(_read_backup_blob(source), old_key)
    if expect_sqlite:
        verify_sqlite_bytes(plaintext)
    blob = encrypt_backup(
        plaintext, new_key, header["source_name"],
        backup_id=backup_id_of(header),
        created_at_utc=header["created_at_utc"])
    new_header, roundtrip = decrypt_backup(blob, new_key)
    if roundtrip != plaintext \
            or new_header["plaintext_sha256"] != header["plaintext_sha256"] \
            or backup_id_of(new_header) != backup_id_of(header) \
            or new_header["created_at_utc"] != header["created_at_utc"]:
        raise BackupError("backup_key_rotation_verification_failed")
    _atomic_write(dest, blob)
    return {
        "rotated": True,
        "backup_id": backup_id_of(header),
        "backup_file": dest.name,
        "source_name": header["source_name"],
        "backup_created_at_utc": header["created_at_utc"],
        "plaintext_sha256": header["plaintext_sha256"],
        "plaintext_size": header["plaintext_size"],
        "old_key_id": header["key_id"],
        "new_key_id": key_fingerprint(new_key),
        "identity_preserved": True,
        "same_host_only": True,
        "independent_hosts_verified": False,
        "live_trading_authorized": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "restore", "verify", "rotate"):
        p = sub.add_parser(name)
        p.add_argument("source", type=Path)
        if name != "verify":
            p.add_argument("dest", type=Path)
        p.add_argument("--key-file", type=Path, default=None,
                       help="current key file (default: OSIRIS_BACKUP_KEY)")
        if name != "backup":
            p.add_argument("--allow-non-sqlite", action="store_true")
        if name in ("restore", "verify"):
            p.add_argument(
                "--expect-source-name", default=None,
                help="refuse unless the backup was taken from a source "
                     "file with this name (wrong-database guard)")
        if name == "rotate":
            p.add_argument(
                "--new-key-file", type=Path, required=True,
                help="new key file to re-encrypt under; backup_id and "
                     "created_at are preserved")
        if name == "restore":
            p.add_argument(
                "--allow-duplicate-restore", action="store_true",
                help="operator override: allow duplicate/stale restore "
                     "into a directory that already restored this or a "
                     "newer backup (split-brain risk; recorded in the "
                     "restore receipt)")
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
            result = restore_file(
                args.source, args.dest, key,
                expect_sqlite=not args.allow_non_sqlite,
                allow_duplicate_restore=args.allow_duplicate_restore,
                expect_source_name=args.expect_source_name)
        elif args.command == "rotate":
            result = rotate_backup_file(
                args.source, args.dest, key, load_key(args.new_key_file),
                expect_sqlite=not args.allow_non_sqlite)
        else:
            result = verify_file(
                args.source, key,
                expect_sqlite=not args.allow_non_sqlite,
                expect_source_name=args.expect_source_name)
    except BackupError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
