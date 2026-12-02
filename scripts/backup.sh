#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/backup.sh [OPTIONS]

Create a consistent backup of Gemini Hub persistent data (SQLite hub.db, LMDB, media/, cookies/)
tagged with an explicit gemini-hub-data-v1 backup manifest.
By default, keeps secrets/master.key separate from the data archive for defense-in-depth.

Options:
  --dir PATH              Deployment directory containing compose.yaml and data/ (default: current dir)
  --out-dir PATH          Backup output directory (default: <dir>/backups)
  --with-master-key       Also copy secrets/master.key as a separate 0600 file + checksum
  --quiesce               Temporarily stop gemini-hub container during backup, then start it again
  --allow-empty           Allow creating an explicit empty-db backup before hub.db exists
  -h, --help              Show this help
EOF
}

DEPLOY_DIR="$(pwd)"
OUT_DIR=""
WITH_MASTER_KEY=false
QUIESCE=false
ALLOW_EMPTY=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DEPLOY_DIR="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --with-master-key) WITH_MASTER_KEY=true; shift ;;
    --quiesce) QUIESCE=true; shift ;;
    --allow-empty) ALLOW_EMPTY=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

DEPLOY_DIR="$(cd -- "$DEPLOY_DIR" && pwd)"
OUT_DIR="${OUT_DIR:-$DEPLOY_DIR/backups}"

umask 077
mkdir -p "$OUT_DIR"
chmod 700 "$OUT_DIR"

if [[ ! -d "$DEPLOY_DIR/data" ]]; then
  echo "ERROR: Data directory not found: $DEPLOY_DIR/data" >&2
  exit 1
fi

if [[ ! -f "$DEPLOY_DIR/data/hub.db" && "$ALLOW_EMPTY" != "true" ]]; then
  echo "ERROR: $DEPLOY_DIR/data/hub.db not found. Cannot back up uninitialized database (pass --allow-empty for explicit pre-init backup)." >&2
  exit 1
fi

sha256_cmd() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$@"
  else
    shasum -a 256 "$@"
  fi
}

TS="$(date -u +%Y%m%dT%H%M%SZ)"
ARCHIVE_NAME="gemini-hub-data-${TS}.tar.gz"
ARCHIVE_PATH="$OUT_DIR/$ARCHIVE_NAME"
CHECKSUM_PATH="$OUT_DIR/${ARCHIVE_NAME}.sha256"

STAGE_IN_DATA="$DEPLOY_DIR/data/.backup-stage-${TS}-$$"
STAGE_LOCAL="$OUT_DIR/.backup-stage-${TS}-$$"
RESTART_AFTER=false

cleanup() {
  rm -rf "$STAGE_IN_DATA" "$STAGE_LOCAL" >/dev/null 2>&1 || true
  if [[ "$RESTART_AFTER" == "true" ]]; then
    (cd "$DEPLOY_DIR" && docker compose up -d --no-build --pull never gemini-hub >/dev/null 2>&1) || true
  fi
}
trap cleanup EXIT

CONTAINER_RUNNING=false
if [[ -f "$DEPLOY_DIR/compose.yaml" ]] && command -v docker >/dev/null 2>&1; then
  CID="$(cd "$DEPLOY_DIR" && docker compose ps -q gemini-hub 2>/dev/null || true)"
  if [[ -n "$CID" ]] && [[ "$(docker inspect -f '{{.State.Running}}' "$CID" 2>/dev/null || echo false)" == "true" ]]; then
    CONTAINER_RUNNING=true
  fi
fi

if [[ "$CONTAINER_RUNNING" == "true" && "$QUIESCE" == "true" ]]; then
  echo "[info] Stopping gemini-hub cleanly for quiesced backup (other services untouched)..."
  (cd "$DEPLOY_DIR" && docker compose stop gemini-hub)
  RESTART_AFTER=true
  CONTAINER_RUNNING=false
fi

if [[ "$CONTAINER_RUNNING" == "true" ]]; then
  echo "[info] Performing online consistent SQLite + LMDB snapshot inside running container..."
  CONTAINER_STAGE="/app/data/.backup-stage-${TS}-$$"
  (
    cd "$DEPLOY_DIR"
    docker compose exec -T gemini-hub python - "$CONTAINER_STAGE" "$ALLOW_EMPTY" "$TS" <<'PY'
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import lmdb

stage = Path(sys.argv[1])
allow_empty = sys.argv[2] == "true"
ts = sys.argv[3]
stage.mkdir(parents=True, exist_ok=True)
data_dir = Path("/app/data")

db_src = data_dir / "hub.db"
has_hub_db = False
if db_src.is_file():
    src = sqlite3.connect(str(db_src), timeout=15.0)
    dst = sqlite3.connect(str(stage / "hub.db"))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    has_hub_db = True
elif not allow_empty:
    raise SystemExit("ERROR: /app/data/hub.db missing inside container.")

lmdb_src = data_dir / "lmdb"
if (lmdb_src / "data.mdb").is_file():
    lmdb_dst = stage / "lmdb"
    lmdb_dst.mkdir(parents=True, exist_ok=True)
    env = lmdb.open(str(lmdb_src), readonly=True, lock=True, subdir=True)
    try:
        env.copy(str(lmdb_dst), compact=True)
    finally:
        env.close()
else:
    (stage / "lmdb").mkdir(parents=True, exist_ok=True)

for sub in ("media", "cookies"):
    src_sub = data_dir / sub
    dst_sub = stage / sub
    if src_sub.is_dir():
        shutil.copytree(src_sub, dst_sub, symlinks=False, dirs_exist_ok=True)
    else:
        dst_sub.mkdir(parents=True, exist_ok=True)

manifest = {
    "format": "gemini-hub-data-v1",
    "has_hub_db": has_hub_db,
    "created_at": ts,
    "contents": ["hub.db", "lmdb", "media", "cookies"] if has_hub_db else ["lmdb", "media", "cookies"],
}
(stage / "backup-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY
  )
  COPYFILE_DISABLE=1 tar -C "$STAGE_IN_DATA" -czf "$ARCHIVE_PATH" .
  rm -rf "$STAGE_IN_DATA"
else
  echo "[info] Performing offline consistent backup from $DEPLOY_DIR/data..."
  mkdir -p "$STAGE_LOCAL"
  HAS_HUB_DB=false
  if command -v python3 >/dev/null 2>&1 && [[ -f "$DEPLOY_DIR/data/hub.db" ]]; then
    python3 - "$DEPLOY_DIR/data/hub.db" "$STAGE_LOCAL/hub.db" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1], timeout=15.0)
dst = sqlite3.connect(sys.argv[2])
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()
PY
    HAS_HUB_DB=true
  elif [[ -f "$DEPLOY_DIR/data/hub.db" ]]; then
    cp -p "$DEPLOY_DIR/data/hub.db" "$STAGE_LOCAL/hub.db"
    HAS_HUB_DB=true
  fi

  if [[ -d "$DEPLOY_DIR/data/lmdb" ]]; then
    mkdir -p "$STAGE_LOCAL/lmdb"
    if [[ -f "$DEPLOY_DIR/data/lmdb/data.mdb" ]]; then
      cp -p "$DEPLOY_DIR/data/lmdb/data.mdb" "$STAGE_LOCAL/lmdb/data.mdb"
    fi
  else
    mkdir -p "$STAGE_LOCAL/lmdb"
  fi

  for sub in media cookies; do
    if [[ -d "$DEPLOY_DIR/data/$sub" ]]; then
      cp -Rp "$DEPLOY_DIR/data/$sub" "$STAGE_LOCAL/$sub"
    else
      mkdir -p "$STAGE_LOCAL/$sub"
    fi
  done

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$STAGE_LOCAL/backup-manifest.json" "$HAS_HUB_DB" "$TS" <<'PY'
import json
import sys
from pathlib import Path

has_db = sys.argv[2] == "true"
manifest = {
    "format": "gemini-hub-data-v1",
    "has_hub_db": has_db,
    "created_at": sys.argv[3],
    "contents": ["hub.db", "lmdb", "media", "cookies"] if has_db else ["lmdb", "media", "cookies"],
}
Path(sys.argv[1]).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
PY
  else
    cat > "$STAGE_LOCAL/backup-manifest.json" <<EOF
{
  "format": "gemini-hub-data-v1",
  "has_hub_db": ${HAS_HUB_DB},
  "created_at": "${TS}"
}
EOF
  fi

  COPYFILE_DISABLE=1 tar -C "$STAGE_LOCAL" -czf "$ARCHIVE_PATH" .
  rm -rf "$STAGE_LOCAL"
fi

chmod 600 "$ARCHIVE_PATH"
(cd "$OUT_DIR" && sha256_cmd "$ARCHIVE_NAME" > "$(basename "$CHECKSUM_PATH")")
chmod 600 "$CHECKSUM_PATH"

if [[ "$RESTART_AFTER" == "true" ]]; then
  echo "[info] Restarting gemini-hub..."
  (cd "$DEPLOY_DIR" && docker compose up -d --no-build --pull never gemini-hub)
  RESTART_AFTER=false
fi

echo "[ok] Data backup created: $ARCHIVE_PATH"
echo "[ok] Checksum file:      $CHECKSUM_PATH"

if [[ "$WITH_MASTER_KEY" == "true" ]]; then
  KEY_SRC="$DEPLOY_DIR/secrets/master.key"
  if [[ ! -f "$KEY_SRC" ]]; then
    echo "WARN: --with-master-key set, but $KEY_SRC does not exist." >&2
  else
    KEY_OUT="$OUT_DIR/secrets-master-${TS}.key"
    KEY_SHA="$OUT_DIR/secrets-master-${TS}.key.sha256"
    cp "$KEY_SRC" "$KEY_OUT"
    chmod 600 "$KEY_OUT"
    (cd "$OUT_DIR" && sha256_cmd "$(basename "$KEY_OUT")" > "$(basename "$KEY_SHA")")
    chmod 600 "$KEY_SHA"
    echo "[ok] Separate master key backup: $KEY_OUT (store offline separately from data tarball!)"
  fi
else
  echo "[note] Master key was NOT bundled into data tarball; back up $DEPLOY_DIR/secrets/master.key separately."
fi
