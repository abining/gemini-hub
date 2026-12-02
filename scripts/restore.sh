#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/restore.sh --archive PATH [OPTIONS]

Safely restore Gemini Hub data/ (and optionally separate master.key) from a validated backup archive.
Validates archive format, path safety, required hub.db, SQLite integrity, and Hub schema BEFORE
stopping gemini-hub or modifying data/. Takes a pre-restore safety snapshot before replacing data/.

Options:
  --dir PATH              Deployment directory (default: current directory)
  --archive PATH          Backup tarball (.tar.gz) to restore (required)
  --checksums PATH        Optional SHA256 file (defaults to <archive>.sha256 if present)
  --master-key-file PATH  Optional separate master key file to restore to secrets/master.key
  --allow-empty-db        Explicitly allow restoring a gemini-hub-data-v1 archive with has_hub_db=false
  --validate-only         Validate archive and exit without stopping service or changing data/
  --no-start              Stop service (if running) and restore data/, without starting container afterward
  --yes                   Skip interactive confirmation
  -h, --help              Show this help
EOF
}

DEPLOY_DIR="$(pwd)"
ARCHIVE_PATH=""
CHECKSUM_PATH=""
MASTER_KEY_SRC=""
ALLOW_EMPTY_DB=false
VALIDATE_ONLY=false
NO_START=false
CONFIRMED=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DEPLOY_DIR="$2"; shift 2 ;;
    --archive) ARCHIVE_PATH="$2"; shift 2 ;;
    --checksums) CHECKSUM_PATH="$2"; shift 2 ;;
    --master-key-file) MASTER_KEY_SRC="$2"; shift 2 ;;
    --allow-empty-db) ALLOW_EMPTY_DB=true; shift ;;
    --validate-only) VALIDATE_ONLY=true; shift ;;
    --no-start) NO_START=true; shift ;;
    --yes) CONFIRMED=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$ARCHIVE_PATH" ]]; then
  echo "ERROR: --archive is required." >&2
  usage >&2
  exit 2
fi

DEPLOY_DIR="$(cd -- "$DEPLOY_DIR" && pwd)"
ARCHIVE_PATH="$(cd -- "$(dirname -- "$ARCHIVE_PATH")" && pwd)/$(basename -- "$ARCHIVE_PATH")"

if [[ ! -f "$ARCHIVE_PATH" ]]; then
  echo "ERROR: Backup archive not found: $ARCHIVE_PATH" >&2
  exit 1
fi

if [[ -n "$MASTER_KEY_SRC" && ! -s "$MASTER_KEY_SRC" ]]; then
  echo "ERROR: Master key file is missing or empty: $MASTER_KEY_SRC" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required to validate backup format and Hub SQLite schema." >&2
  exit 1
fi

verify_sha256() {
  local cfile="$1"
  local cdir
  cdir="$(cd -- "$(dirname -- "$cfile")" && pwd)"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$cdir" && sha256sum -c "$(basename -- "$cfile")")
  else
    (cd "$cdir" && shasum -a 256 -c "$(basename -- "$cfile")")
  fi
}

if [[ -z "$CHECKSUM_PATH" && -f "${ARCHIVE_PATH}.sha256" ]]; then
  CHECKSUM_PATH="${ARCHIVE_PATH}.sha256"
fi

if [[ -n "$CHECKSUM_PATH" ]]; then
  echo "[info] Verifying archive checksum via $CHECKSUM_PATH..."
  verify_sha256 "$CHECKSUM_PATH"
fi

umask 077
TS="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$DEPLOY_DIR/backups" "$DEPLOY_DIR/secrets"
STAGE_DIR="$DEPLOY_DIR/backups/.restore-stage-${TS}-$$"
PREV_DATA_DIR="$DEPLOY_DIR/backups/pre-restore-data-${TS}"

cleanup() {
  rm -rf "$STAGE_DIR" >/dev/null 2>&1 || true
}
trap cleanup EXIT

mkdir -p "$STAGE_DIR"

# Validate archive safety, explicit format, required hub.db, SQLite integrity, and Hub schema
# BEFORE confirming/stopping service/modifying live data/.
python3 - "$ARCHIVE_PATH" "$STAGE_DIR" "$ALLOW_EMPTY_DB" <<'PY'
import json
import os
import sqlite3
import sys
import tarfile
from pathlib import Path, PurePosixPath

archive_path = Path(sys.argv[1])
stage_dir = Path(sys.argv[2])
allow_empty_db = sys.argv[3] == "true"

ALLOWED_TOP_LEVEL = {"backup-manifest.json", "hub.db", "lmdb", "media", "cookies"}
REQUIRED_HUB_TABLES = {
    "admin_config",
    "admin_sessions",
    "login_attempts",
    "accounts",
    "api_keys",
    "conversations",
    "messages",
    "request_logs",
}
REQUIRED_COLUMNS = {
    "admin_config": {"key", "value"},
    "accounts": {"id", "encrypted_cookies", "cookie_fingerprint"},
    "api_keys": {"id", "key_hash", "scopes_json"},
}

with tarfile.open(archive_path, mode="r:gz") as tf:
    members = tf.getmembers()
    if not members:
        raise SystemExit("ERROR: Backup archive is empty.")

    safe_members: list[tuple[tarfile.TarInfo, PurePosixPath | None]] = []
    seen_files: set[str] = set()

    for m in members:
        raw_name = m.name
        if raw_name.startswith("/") or "\\" in raw_name:
            raise SystemExit(f"ERROR: Unsafe archive entry path: {raw_name!r}")
        if m.issym() or m.islnk() or m.ischr() or m.isblk() or m.isfifo():
            raise SystemExit(f"ERROR: Unsupported non-regular archive entry type: {raw_name!r}")
        if not (m.isdir() or m.isreg()):
            raise SystemExit(f"ERROR: Unsupported archive entry type: {raw_name!r}")

        cleaned = raw_name
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if cleaned in ("", "."):
            if not m.isdir():
                raise SystemExit(f"ERROR: Unexpected root non-dir entry: {raw_name!r}")
            continue

        rel = PurePosixPath(cleaned)
        if any(part in ("..", "") for part in rel.parts):
            raise SystemExit(f"ERROR: Unsafe path traversal in archive entry: {raw_name!r}")

        top = rel.parts[0]
        if top not in ALLOWED_TOP_LEVEL:
            raise SystemExit(
                f"ERROR: Archive contains unexpected entry {rel.as_posix()!r}; not a valid Gemini Hub data backup."
            )
        if top in ("backup-manifest.json", "hub.db") and len(rel.parts) != 1:
            raise SystemExit(f"ERROR: Invalid nested path under {top!r}: {rel.as_posix()!r}")
        if top in ("backup-manifest.json", "hub.db") and not m.isreg():
            raise SystemExit(f"ERROR: {top!r} must be a regular file.")

        safe_members.append((m, rel))
        if m.isreg():
            seen_files.add(rel.as_posix())

    # Safely extract regular files and directories into stage_dir
    for m, rel in safe_members:
        assert rel is not None
        dest = (stage_dir / rel.as_posix()).resolve()
        dest.relative_to(stage_dir.resolve())
        if m.isdir():
            dest.mkdir(parents=True, exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(m)
            if src_fh is None:
                raise SystemExit(f"ERROR: Unable to read archive member {rel.as_posix()!r}")
            with src_fh, open(dest, "wb") as out_fh:
                out_fh.write(src_fh.read())

manifest_path = stage_dir / "backup-manifest.json"
db_path = stage_dir / "hub.db"

if manifest_path.is_file():
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"ERROR: Invalid backup-manifest.json: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != "gemini-hub-data-v1":
        raise SystemExit("ERROR: Unsupported backup manifest format; expected 'gemini-hub-data-v1'.")
    has_hub_db = manifest.get("has_hub_db")
    if not isinstance(has_hub_db, bool):
        raise SystemExit("ERROR: Invalid backup-manifest.json: 'has_hub_db' must be boolean.")
    if not has_hub_db:
        if not allow_empty_db:
            raise SystemExit(
                "ERROR: Backup archive marks has_hub_db=false; pass --allow-empty-db to restore an empty pre-init snapshot."
            )
        if db_path.exists():
            raise SystemExit("ERROR: Inconsistent backup: has_hub_db=false yet hub.db is present.")
    elif not db_path.is_file():
        raise SystemExit("ERROR: Backup manifest declares has_hub_db=true, but hub.db is missing.")
else:
    if not db_path.is_file():
        raise SystemExit(
            "ERROR: Archive missing required hub.db (and has no gemini-hub-data-v1 empty manifest); refusing to modify data/."
        )

if db_path.is_file():
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise SystemExit(f"ERROR: Failed to open hub.db as SQLite database: {exc}") from exc
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        if not row or row[0] != "ok":
            raise SystemExit(f"ERROR: hub.db failed SQLite integrity_check: {row}")
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        missing_tables = sorted(REQUIRED_HUB_TABLES - tables)
        if missing_tables:
            raise SystemExit(
                f"ERROR: hub.db is not a valid Gemini Hub database (missing tables: {', '.join(missing_tables)})."
            )
        for tbl, req_cols in REQUIRED_COLUMNS.items():
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl});").fetchall()}
            missing_cols = sorted(req_cols - cols)
            if missing_cols:
                raise SystemExit(
                    f"ERROR: hub.db table {tbl!r} missing required columns: {', '.join(missing_cols)}"
                )
    except sqlite3.Error as exc:
        raise SystemExit(f"ERROR: hub.db SQLite schema/integrity verification failed: {exc}") from exc
    finally:
        conn.close()

lmdb_data = stage_dir / "lmdb" / "data.mdb"
if lmdb_data.exists() and (not lmdb_data.is_file() or lmdb_data.stat().st_size == 0):
    raise SystemExit("ERROR: Archive contains invalid or empty lmdb/data.mdb.")

print("[ok] Verified backup archive format, SQLite integrity, and Gemini Hub schema")
PY

if [[ "$VALIDATE_ONLY" == "true" ]]; then
  echo "[ok] Validation-only check passed; data/ and service left untouched."
  exit 0
fi

if [[ "$CONFIRMED" != "true" ]]; then
  if [[ -t 0 && -r /dev/tty ]]; then
    read -r -p "Restore will replace '$DEPLOY_DIR/data'. Continue? [y/N]: " ANS < /dev/tty || ANS="n"
    if [[ ! "$ANS" =~ ^[Yy]$ ]]; then
      echo "Aborted."
      exit 1
    fi
  else
    echo "ERROR: Non-interactive restore requires --yes." >&2
    exit 2
  fi
fi

WAS_RUNNING=false
if [[ -f "$DEPLOY_DIR/compose.yaml" ]] && command -v docker >/dev/null 2>&1; then
  CID="$(cd "$DEPLOY_DIR" && docker compose ps -q gemini-hub 2>/dev/null || true)"
  if [[ -n "$CID" ]]; then
    STATE_PAIR="$(docker inspect --format '{{.State.Running}}:{{.State.Restarting}}' "$CID" 2>/dev/null || echo false:false)"
    if [[ "$STATE_PAIR" == *"true"* ]]; then
      WAS_RUNNING=true
      echo "[info] Stopping gemini-hub service (other services untouched)..."
      (cd "$DEPLOY_DIR" && docker compose stop gemini-hub)
    fi
  fi
fi

if [[ -d "$DEPLOY_DIR/data" ]]; then
  echo "[info] Saving current data/ to $PREV_DATA_DIR before replacing..."
  mkdir -p "$PREV_DATA_DIR"
  cp -Rp "$DEPLOY_DIR/data/." "$PREV_DATA_DIR/"
  chmod 700 "$PREV_DATA_DIR"
fi

mkdir -p "$DEPLOY_DIR/data"
find "$DEPLOY_DIR/data" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
cp -Rp "$STAGE_DIR/." "$DEPLOY_DIR/data/"

# Keep backup manifest out of live data/ and remove stale WAL/SHM/LMDB locks
rm -f \
  "$DEPLOY_DIR/data/backup-manifest.json" \
  "$DEPLOY_DIR/data/hub.db-wal" \
  "$DEPLOY_DIR/data/hub.db-shm" \
  "$DEPLOY_DIR/data/lmdb/lock.mdb"
mkdir -p "$DEPLOY_DIR/data/lmdb" "$DEPLOY_DIR/data/media" "$DEPLOY_DIR/data/cookies"

chmod 755 "$DEPLOY_DIR/data" "$DEPLOY_DIR/data/lmdb" "$DEPLOY_DIR/data/media"
chmod 700 "$DEPLOY_DIR/data/cookies"
if [[ -f "$DEPLOY_DIR/data/hub.db" ]]; then
  chmod 600 "$DEPLOY_DIR/data/hub.db"
fi

if [[ -n "$MASTER_KEY_SRC" ]]; then
  mkdir -p "$DEPLOY_DIR/.rollback"
  if [[ -f "$DEPLOY_DIR/secrets/master.key" ]]; then
    cp "$DEPLOY_DIR/secrets/master.key" "$DEPLOY_DIR/.rollback/pre-restore-master-${TS}.key"
    chmod 600 "$DEPLOY_DIR/.rollback/pre-restore-master-${TS}.key"
  fi
  cp "$MASTER_KEY_SRC" "$DEPLOY_DIR/secrets/master.key"
  chmod 600 "$DEPLOY_DIR/secrets/master.key"
  echo "[ok] Restored separate master key (previous key backed up in .rollback/)"
fi

if [[ "$(id -u)" -eq 0 ]]; then
  chown -R 10001:10001 "$DEPLOY_DIR/data" "$DEPLOY_DIR/secrets"
fi

if [[ "$WAS_RUNNING" == "true" && "$NO_START" != "true" ]]; then
  HEALTH_URL="${HUB_HEALTH_URL:-http://127.0.0.1:18620/health}"
  echo "[info] Restarting gemini-hub service..."
  (cd "$DEPLOY_DIR" && docker compose up -d --no-build --pull never gemini-hub)
  HEALTH_OK=false
  for _ in $(seq 1 30); do
    STATUS="$(docker inspect gemini-hub --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' 2>/dev/null || echo unknown)"
    if [[ "$STATUS" == "exited" || "$STATUS" == "dead" ]]; then
      break
    fi
    if [[ "$HEALTH_URL" == "none" ]]; then
      [[ "$STATUS" == "healthy" ]] && HEALTH_OK=true && break
    elif command -v curl >/dev/null 2>&1; then
      if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
        HEALTH_OK=true
        break
      fi
    elif [[ "$STATUS" == "healthy" ]]; then
      HEALTH_OK=true
      break
    fi
    sleep 1
  done
  if [[ "$HEALTH_OK" == "true" ]]; then
    echo "[ok] Restored gemini-hub is healthy on $HEALTH_URL"
    exit 0
  fi
  echo "WARN: Service started, but health check did not succeed within 30s; inspect 'docker compose logs gemini-hub'." >&2
  exit 1
fi

if [[ "$NO_START" == "true" ]]; then
  echo "[ok] Data restore completed (--no-start; service left stopped for caller)"
else
  echo "[done] Data restore completed in $DEPLOY_DIR/data"
fi
