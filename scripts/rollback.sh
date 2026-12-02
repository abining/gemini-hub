#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/rollback.sh [OPTIONS]

Roll back gemini-hub to the previously recorded verified image reference (no build / no pull).
When --restore-archive is supplied, strictly executes:
  validate archive -> stop gemini-hub -> restore data (--no-start) -> switch APP_IMAGE -> start target image.
Never starts the failing/current image on restored data, never touches Muse, and never runs docker system prune.

Options:
  --dir PATH              Deployment directory (default: current directory)
  --to-image-ref REF      Explicit previous image reference to roll back to
  --restore-archive PATH  Optional data backup tarball to restore alongside rollback
  --checksums PATH        Optional SHA256 file for --restore-archive
  --master-key-file PATH  Optional separate master key file to restore alongside data
  --allow-empty-db        Pass through to restore.sh when restoring an explicit pre-init snapshot
  --yes                   Confirm data restoration when --restore-archive is provided
  -h, --help              Show this help
EOF
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(pwd)"
TARGET_IMAGE_REF=""
RESTORE_ARCHIVE=""
RESTORE_CHECKSUMS=""
MASTER_KEY_FILE=""
ALLOW_EMPTY_DB=false
CONFIRMED=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DEPLOY_DIR="$2"; shift 2 ;;
    --to-image-ref) TARGET_IMAGE_REF="$2"; shift 2 ;;
    --restore-archive) RESTORE_ARCHIVE="$2"; shift 2 ;;
    --checksums) RESTORE_CHECKSUMS="$2"; shift 2 ;;
    --master-key-file) MASTER_KEY_FILE="$2"; shift 2 ;;
    --allow-empty-db) ALLOW_EMPTY_DB=true; shift ;;
    --yes) CONFIRMED=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

DEPLOY_DIR="$(cd -- "$DEPLOY_DIR" && pwd)"
ROLLBACK_DIR="$DEPLOY_DIR/.rollback"

if [[ ! -f "$DEPLOY_DIR/.env" ]]; then
  echo "ERROR: Missing $DEPLOY_DIR/.env" >&2
  exit 1
fi

if [[ -z "$TARGET_IMAGE_REF" ]]; then
  if [[ ! -f "$ROLLBACK_DIR/prev-image-ref.txt" ]]; then
    echo "ERROR: No previous image recorded at $ROLLBACK_DIR/prev-image-ref.txt; pass --to-image-ref." >&2
    exit 1
  fi
  TARGET_IMAGE_REF="$(tr -d '\r\n' < "$ROLLBACK_DIR/prev-image-ref.txt")"
fi

if [[ -z "$TARGET_IMAGE_REF" ]]; then
  echo "ERROR: Target rollback image reference is empty." >&2
  exit 1
fi

if ! docker image inspect "$TARGET_IMAGE_REF" >/dev/null 2>&1; then
  echo "ERROR: Rollback image '$TARGET_IMAGE_REF' is not present in local Docker store." >&2
  exit 1
fi

ACTUAL_ID="$(docker image inspect "$TARGET_IMAGE_REF" --format '{{.Id}}')"
if [[ -f "$ROLLBACK_DIR/prev-image-id.txt" ]] && [[ -f "$ROLLBACK_DIR/prev-image-ref.txt" ]] && [[ "$TARGET_IMAGE_REF" == "$(tr -d '\r\n' < "$ROLLBACK_DIR/prev-image-ref.txt" 2>/dev/null || true)" ]]; then
  EXPECTED_ID="$(tr -d '\r\n' < "$ROLLBACK_DIR/prev-image-id.txt")"
  if [[ "$ACTUAL_ID" != "$EXPECTED_ID" ]]; then
    echo "ERROR: Local image ID '$ACTUAL_ID' mismatches recorded rollback ID '$EXPECTED_ID'." >&2
    exit 1
  fi
fi

if [[ -n "$RESTORE_ARCHIVE" ]]; then
  if [[ "$CONFIRMED" != "true" ]]; then
    if [[ -t 0 && -r /dev/tty ]]; then
      read -r -p "Rollback will stop gemini-hub, restore data/, and switch APP_IMAGE to '$TARGET_IMAGE_REF'. Continue? [y/N]: " ANS < /dev/tty || ANS="n"
      if [[ ! "$ANS" =~ ^[Yy]$ ]]; then
        echo "Aborted."
        exit 1
      fi
      CONFIRMED=true
    else
      echo "ERROR: Non-interactive rollback with --restore-archive requires --yes." >&2
      exit 2
    fi
  fi

  RESTORE_BASE_ARGS=(--dir "$DEPLOY_DIR" --archive "$RESTORE_ARCHIVE")
  if [[ -n "$RESTORE_CHECKSUMS" ]]; then
    RESTORE_BASE_ARGS+=(--checksums "$RESTORE_CHECKSUMS")
  fi
  if [[ -n "$MASTER_KEY_FILE" ]]; then
    RESTORE_BASE_ARGS+=(--master-key-file "$MASTER_KEY_FILE")
  fi
  if [[ "$ALLOW_EMPTY_DB" == "true" ]]; then
    RESTORE_BASE_ARGS+=(--allow-empty-db)
  fi

  # 1. Validate archive BEFORE stopping service or modifying data/ or .env
  "$SCRIPT_DIR/restore.sh" "${RESTORE_BASE_ARGS[@]}" --validate-only

  # 2. Explicitly stop gemini-hub (including crash-looping/restarting containers) before restore
  if [[ -f "$DEPLOY_DIR/compose.yaml" ]] && command -v docker >/dev/null 2>&1; then
    CID="$(cd "$DEPLOY_DIR" && docker compose ps -a -q gemini-hub 2>/dev/null || true)"
    if [[ -n "$CID" ]]; then
      echo "[info] Stopping gemini-hub before restoring data (other services untouched)..."
      (cd "$DEPLOY_DIR" && docker compose stop gemini-hub)
    fi
  fi

  # 3. Restore data WITHOUT starting current bad image
  "$SCRIPT_DIR/restore.sh" "${RESTORE_BASE_ARGS[@]}" --no-start --yes
fi

# 3. Switch APP_IMAGE in .env BEFORE starting container (if this fails, service stays stopped)
TMP_ENV="$(mktemp "$DEPLOY_DIR/.env.XXXXXX")"
trap 'rm -f "$TMP_ENV"' EXIT
awk -v new_img="APP_IMAGE=${TARGET_IMAGE_REF}" '
  BEGIN { updated=0 }
  /^APP_IMAGE=/ { print new_img; updated=1; next }
  { print }
  END { if (!updated) print new_img }
' "$DEPLOY_DIR/.env" > "$TMP_ENV"
chmod 600 "$TMP_ENV"
mv -f "$TMP_ENV" "$DEPLOY_DIR/.env"

# 4. Start ONLY the verified rollback target image
echo "[info] Rolling back gemini-hub to $TARGET_IMAGE_REF (--no-build --pull never)..."
(cd "$DEPLOY_DIR" && docker compose up -d --no-build --pull never gemini-hub)

HEALTH_URL="${HUB_HEALTH_URL:-http://127.0.0.1:18620/health}"
HEALTH_OK=false
for _ in $(seq 1 45); do
  STATUS="$(docker inspect gemini-hub --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' 2>/dev/null || echo unknown)"
  if [[ "$STATUS" == "exited" || "$STATUS" == "dead" ]]; then
    break
  fi
  if [[ "$STATUS" == "healthy" ]]; then
    if [[ "$HEALTH_URL" == "none" ]]; then
      HEALTH_OK=true
      break
    elif command -v curl >/dev/null 2>&1; then
      if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
        HEALTH_OK=true
        break
      fi
    else
      HEALTH_OK=true
      break
    fi
  fi
  sleep 1
done

if [[ "$HEALTH_OK" != "true" ]]; then
  STATUS="$(docker inspect gemini-hub --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' 2>/dev/null || echo unknown)"
  echo "ERROR: Rollback container did not become healthy (status=$STATUS)." >&2
  (cd "$DEPLOY_DIR" && docker compose logs --tail=60 gemini-hub >&2) || true
  exit 1
fi

mkdir -p "$ROLLBACK_DIR"
chmod 700 "$ROLLBACK_DIR"
printf '%s\n' "$TARGET_IMAGE_REF" > "$ROLLBACK_DIR/current-image-ref.txt"
printf '%s\n' "$ACTUAL_ID" > "$ROLLBACK_DIR/current-image-id.txt"
echo "[ok] Rollback succeeded: $TARGET_IMAGE_REF (id=$ACTUAL_ID)"
