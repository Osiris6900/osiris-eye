#!/usr/bin/env bash
# #379 local hash check ONLY: copy -> hash -> restore-to-scratch -> hash.
# Single host, plaintext copy, same filesystem. This is NOT encrypted
# backup evidence, NOT an independently hosted drill, and measures no
# RTO/RPO. For encrypted backup/restore use scripts/encrypted_backup.py
# and scripts/run_encrypted_dr_drill.py; for the real two-machine drill
# see docs/external-packets/322-379-dr-drill-worksheet.md.
# Non-destructive: the source DB is never deleted or modified.
# Fail-closed: any mismatch exits nonzero.
set -eu
DB="${1:-./osiris.sqlite3}"; EV="${2:-./dr-evidence}"
[ -f "$DB" ] || { echo "no db: $DB" >&2; exit 1; }
[ ! -L "$DB" ] || { echo "refusing symlink db: $DB" >&2; exit 1; }
mkdir -p "$EV"
cp "$DB" "$EV/backup.sqlite3"
sha256sum "$EV/backup.sqlite3" > "$EV/backup.sha256"
cp "$EV/backup.sqlite3" "$EV/restored.sqlite3"
sha256sum "$EV/restored.sqlite3" | awk '{print $1}' > "$EV/restored.sha256"
if [ "$(cut -d' ' -f1 "$EV/backup.sha256")" = "$(cat "$EV/restored.sha256")" ]; then
  echo "local single-host hash check OK (not DR evidence, no RTO/RPO measured)"
else
  echo "DR hash check FAIL" >&2
  exit 1
fi
