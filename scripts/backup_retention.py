#!/usr/bin/env python3
"""Encrypted-backup retention + freshness (RPO age) check (#379/#322).

Two operator gaps this closes, fail-closed and same-host honest:

- Retention: encrypted backups previously accumulated forever (disk
  exhaustion is itself a DR failure). ``plan``/``prune`` keep the
  newest ``keep_last`` *verified* backups plus every verified backup
  younger than ``max_age_days`` and delete only the rest. A backup is
  prune-eligible only after full AES-256-GCM verification with the
  configured key: unparseable, tampered, wrong-key, symlinked or
  non-backup files are kept and reported, never deleted. The newest
  verified backup is never deleted, whatever the policy says.
  Deletion re-checks file identity (inode/size/mtime) immediately
  before unlink so a swapped file is not removed. Dry-run is the
  default; deletion requires explicit ``--apply``.
- Freshness: ``freshness`` reports the age of the newest *verified*
  backup against a declared RPO age budget and exits non-zero when
  the budget is exceeded or no verified backup exists, so a silently
  stopped backup job is detectable instead of discovered at restore
  time. Header timestamps alone never count: an unverifiable file
  cannot make the estate look fresh.

Scope honesty: this is single-host local tooling. It is NOT
independent-host disaster-recovery evidence (#379/#322); that still
requires a second physical machine and measured RTO/RPO from an
independently hosted drill. PAPER-ONLY: nothing here authorizes
live trading, and no signoff/attestation is implied.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from encrypted_backup import (  # noqa: E402
    BackupError, MAGIC, MAX_BACKUP_BYTES, load_key, verify_file,
)

SCHEMA = "osiris.encrypted-backup.retention.v1"
MAX_SCAN_FILES = 10_000


class RetentionError(RuntimeError):
    """Fail-closed error; message is a stable machine-readable code."""


def _scan(directory: Path, key: bytes) -> tuple[list[dict], list[dict]]:
    """Return (verified, kept_unverified) rows for one directory."""
    if directory.is_symlink() or not directory.is_dir():
        raise RetentionError("backup_dir_missing_or_symlink")
    entries = sorted(directory.iterdir(), key=lambda p: p.name)
    if len(entries) > MAX_SCAN_FILES:
        raise RetentionError("backup_dir_too_many_entries_refusing")
    verified: list[dict] = []
    kept: list[dict] = []
    for path in entries:
        if path.is_symlink() or not path.is_file():
            kept.append({"name": path.name, "reason": "not_regular_file"})
            continue
        try:
            with path.open("rb") as handle:
                magic = handle.read(len(MAGIC))
        except OSError:
            kept.append({"name": path.name, "reason": "unreadable"})
            continue
        if magic != MAGIC:
            kept.append({"name": path.name, "reason": "not_a_backup"})
            continue
        info = path.stat()
        if info.st_size > MAX_BACKUP_BYTES:
            # Never load an oversized file to verify it, and never
            # delete what was not verified: keep and report it.
            kept.append({"name": path.name,
                         "reason": "unverified:backup_too_large_refusing"})
            continue
        try:
            result = verify_file(path, key, expect_sqlite=False)
        except BackupError as exc:
            # Tampered / wrong-key / corrupt: evidence, not garbage.
            # Never prune what we cannot verify.
            kept.append({"name": path.name,
                         "reason": f"unverified:{exc}"})
            continue
        created = datetime.fromisoformat(result["backup_created_at_utc"])
        verified.append({
            "name": path.name,
            "path": path,
            "backup_id": result["backup_id"],
            "created_at": created,
            "inode": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
        })
    verified.sort(key=lambda row: (row["created_at"], row["name"]))
    return verified, kept


def plan_retention(directory: Path, key: bytes, *, keep_last: int,
                   max_age_days: float, now: datetime) -> dict:
    """Compute keep/delete sets; deletes nothing."""
    if type(keep_last) is not int or keep_last < 1:
        raise RetentionError("keep_last_must_be_at_least_1")
    if isinstance(max_age_days, bool) or not isinstance(
            max_age_days, (int, float)) \
            or not math.isfinite(max_age_days) or max_age_days < 0:
        raise RetentionError("invalid_max_age_days")
    if now.tzinfo is None:
        raise RetentionError("now_must_be_timezone_aware")
    verified, kept_unverified = _scan(directory, key)
    # Keep-last is by row, not by backup_id: two files can carry the
    # same backup_id (a copy, or a key-rotated twin), and keying on
    # the id kept every duplicate forever, defeating retention.
    newest_rows = set(range(max(0, len(verified) - keep_last),
                            len(verified)))
    keep: list[dict] = []
    delete: list[dict] = []
    for index, row in enumerate(verified):
        age_days = (now - row["created_at"]).total_seconds() / 86400.0
        # A future-dated backup (clock skew/forgery that still
        # verifies) is kept: age arithmetic must not condemn it.
        if index in newest_rows or age_days <= max_age_days:
            keep.append(row)
        else:
            delete.append(row)
    if verified and all(row not in keep for row in verified[-1:]):
        raise RetentionError("refusing_to_delete_newest_verified_backup")
    return {"verified": verified, "keep": keep, "delete": delete,
            "kept_unverified": kept_unverified}


def _public(row: dict) -> dict:
    return {"name": row["name"], "backup_id": row["backup_id"],
            "created_at_utc": row["created_at"].isoformat()}


def apply_retention(plan: dict) -> list[str]:
    """Delete planned files, re-checking identity before each unlink."""
    deleted: list[str] = []
    try:
        return _apply_retention(plan, deleted)
    finally:
        if deleted:
            # Make the deletions durable, not just visible: a crash
            # must not resurrect pruned backups (or lose the record
            # that retention ran) on the recovery path.
            directory = plan["delete"][0]["path"].parent
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def _apply_retention(plan: dict, deleted: list[str]) -> list[str]:
    for row in plan["delete"]:
        path: Path = row["path"]
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise RetentionError(
                f"planned_backup_vanished:{row['name']}") from exc
        if not stat.S_ISREG(info.st_mode) \
                or info.st_ino != row["inode"] \
                or info.st_size != row["size"] \
                or info.st_mtime_ns != row["mtime_ns"]:
            raise RetentionError(
                f"planned_backup_changed_refusing:{row['name']}")
        path.unlink()
        deleted.append(row["name"])
    return deleted


def freshness(directory: Path, key: bytes, *, rpo_max_age_seconds: float,
              now: datetime) -> dict:
    """Age of newest verified backup vs the declared RPO budget."""
    if isinstance(rpo_max_age_seconds, bool) or not isinstance(
            rpo_max_age_seconds, (int, float)) \
            or not math.isfinite(rpo_max_age_seconds) \
            or rpo_max_age_seconds <= 0:
        raise RetentionError("invalid_rpo_max_age_seconds")
    if now.tzinfo is None:
        raise RetentionError("now_must_be_timezone_aware")
    verified, kept_unverified = _scan(directory, key)
    base = {
        "schema": SCHEMA,
        "same_host_only": True,
        "independent_hosts_verified": False,
        "live_trading_authorized": False,
        "rpo_max_age_seconds_declared": rpo_max_age_seconds,
        "verified_backup_count": len(verified),
        "unverified_kept_count": len(kept_unverified),
    }
    if not verified:
        return {**base, "fresh": False,
                "reason": "no_verified_backup",
                "newest_verified_age_seconds": None}
    newest = verified[-1]
    age = (now - newest["created_at"]).total_seconds()
    if age < 0:
        return {**base, "fresh": False,
                "reason": "newest_verified_backup_future_dated",
                "newest_verified_age_seconds": round(age, 3),
                "newest_verified_backup": _public(newest)}
    return {**base, "fresh": age <= rpo_max_age_seconds,
            "reason": "within_rpo_budget" if age <= rpo_max_age_seconds
                      else "rpo_budget_exceeded",
            "newest_verified_age_seconds": round(age, 3),
            "newest_verified_backup": _public(newest)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prune = sub.add_parser("prune", help="plan (default) or apply retention")
    prune.add_argument("directory", type=Path)
    prune.add_argument("--keep-last", type=int, default=7)
    prune.add_argument("--max-age-days", type=float, default=30.0)
    prune.add_argument("--apply", action="store_true",
                       help="actually delete planned backups "
                            "(default is dry-run plan only)")
    prune.add_argument("--key-file", type=Path, default=None)
    fresh = sub.add_parser("freshness", help="RPO age check, exit-coded")
    fresh.add_argument("directory", type=Path)
    fresh.add_argument("--rpo-max-age-seconds", type=float, required=True)
    fresh.add_argument("--key-file", type=Path, default=None)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        key = load_key(args.key_file)
        if args.command == "freshness":
            result = freshness(
                args.directory, key,
                rpo_max_age_seconds=args.rpo_max_age_seconds, now=now)
            print(json.dumps(result, sort_keys=True))
            return 0 if result["fresh"] else 1
        plan = plan_retention(args.directory, key,
                              keep_last=args.keep_last,
                              max_age_days=args.max_age_days, now=now)
        deleted = apply_retention(plan) if args.apply else []
        print(json.dumps({
            "schema": SCHEMA,
            "same_host_only": True,
            "independent_hosts_verified": False,
            "live_trading_authorized": False,
            "dry_run": not args.apply,
            "keep": [_public(r) for r in plan["keep"]],
            "delete_planned": [_public(r) for r in plan["delete"]],
            "deleted": deleted,
            "kept_unverified": plan["kept_unverified"],
        }, sort_keys=True))
        return 0
    except (RetentionError, BackupError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
