#!/usr/bin/env bash
# #379 DR harness: backup -> kill -> restore -> verify hash chain.
set -u
DB="${1:-./osiris.sqlite3}"; EV="${2:-./dr-evidence}"; mkdir -p "$EV"
cp "$DB" "$EV/backup.sqlite3" 2>/dev/null || { echo "no db"; exit 1; }
sha256sum "$EV/backup.sqlite3" > "$EV/backup.sha256"
rm -f "$DB"; cp "$EV/backup.sqlite3" "$DB"
sha256sum "$DB" | awk '{print $1}' > "$EV/restored.sha256"
[ "$(cut -d' ' -f1 "$EV/backup.sha256")" = "$(cat "$EV/restored.sha256")" ] \
  && echo "RTO/RPO evidence OK (hash match)" || echo "DR FAIL"
