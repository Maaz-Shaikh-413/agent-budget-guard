#!/usr/bin/env bash
set -euo pipefail

# Run from the project root. Keeps timestamped SQLite-consistent backups.
BACKUP_DIR="${BACKUP_DIR:-./backups}"
DB_PATH="${DB_PATH:-./data/hosted.sqlite}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

if [[ ! -f "$DB_PATH" ]]; then
  echo "Database not found: $DB_PATH" >&2
  exit 1
fi
mkdir -p "$BACKUP_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST="$BACKUP_DIR/hosted-$STAMP.sqlite"
python3 - "$DB_PATH" "$DEST" <<'PYCODE'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
    result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"Backup integrity check failed: {result}")
finally:
    dst.close(); src.close()
PYCODE
chmod 600 "$DEST"
find "$BACKUP_DIR" -type f -name 'hosted-*.sqlite' -mtime "+$RETENTION_DAYS" -delete
echo "Backup created: $DEST"
