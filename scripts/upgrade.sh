#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/upgrade.sh --artifact-dir PATH [OPTIONS]

Verify downloaded CI image artifact, record rollback state, take pre-upgrade data backup,
load the linux/amd64 image on server (no build / no pull), and restart gemini-hub.

Options:
  --dir PATH              Deployment directory containing compose.yaml, .env, secrets/ (default: current dir)
  --artifact-dir PATH     Directory containing gemini-hub-linux-amd64.tar.gz, SHA256SUMS,
                          image-ref.txt, image-id.txt, source-commit.txt (required)
  --skip-backup           Skip pre-upgrade data backup (not recommended)
  --auto-rollback         Automatically roll back if health check fails after upgrade
  -h, --help              Show this help
EOF
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(pwd)"
ARTIFACT_DIR=""
SKIP_BACKUP=false
AUTO_ROLLBACK=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DEPLOY_DIR="$2"; shift 2 ;;
    --artifact-dir) ARTIFACT_DIR="$2"; shift 2 ;;
    --skip-backup) SKIP_BACKUP=true; shift ;;
    --auto-rollback) AUTO_ROLLBACK=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$ARTIFACT_DIR" ]]; then
  echo "ERROR: --artifact-dir is required." >&2
  usage >&2
  exit 2
fi

DEPLOY_DIR="$(cd -- "$DEPLOY_DIR" && pwd)"
ARTIFACT_DIR="$(cd -- "$ARTIFACT_DIR" && pwd)"

for req in compose.yaml .env secrets/master.key; do
  if [[ ! -e "$DEPLOY_DIR/$req" ]]; then
    echo "ERROR: Missing $DEPLOY_DIR/$req. Run scripts/init-prod.sh first." >&2
    exit 1
  fi
done

for art in gemini-hub-linux-amd64.tar.gz image-ref.txt image-id.txt source-commit.txt SHA256SUMS; do
  if [[ ! -f "$ARTIFACT_DIR/$art" ]]; then
    echo "ERROR: Missing artifact file: $ARTIFACT_DIR/$art" >&2
    exit 1
  fi
done

echo "[info] Verifying artifact SHA256SUMS..."
if command -v sha256sum >/dev/null 2>&1; then
  (cd "$ARTIFACT_DIR" && sha256sum -c SHA256SUMS)
else
  (cd "$ARTIFACT_DIR" && shasum -a 256 -c SHA256SUMS)
fi

NEW_IMAGE_REF="$(tr -d '\r\n' < "$ARTIFACT_DIR/image-ref.txt")"
NEW_CI_IMAGE_ID="$(tr -d '\r\n' < "$ARTIFACT_DIR/image-id.txt")"
NEW_COMMIT="$(tr -d '\r\n' < "$ARTIFACT_DIR/source-commit.txt")"
EXPECTED_IMAGE_ID="$NEW_CI_IMAGE_ID"

if [[ ! "$NEW_IMAGE_REF" =~ ^.+:[0-9a-f]{7,64}-gemini-hub$ ]]; then
  echo "ERROR: Refusing non-conforming image tag '$NEW_IMAGE_REF' (must end with -gemini-hub and include commit SHA)." >&2
  exit 1
fi

if [[ -f "$ARTIFACT_DIR/runtime-image-id.txt" ]]; then
  if [[ ! -f "$ARTIFACT_DIR/SHA256SUMS.runtime" ]]; then
    echo "ERROR: runtime-image-id.txt present without SHA256SUMS.runtime; refusing unverified runtime override." >&2
    exit 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$ARTIFACT_DIR" && sha256sum -c SHA256SUMS.runtime)
  else
    (cd "$ARTIFACT_DIR" && shasum -a 256 -c SHA256SUMS.runtime)
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required to verify runtime-image-id.txt against the OCI archive chain." >&2
    exit 1
  fi
  python3 "$SCRIPT_DIR/verify-oci-archive.py" "$ARTIFACT_DIR" --verify-runtime-id
  EXPECTED_IMAGE_ID="$(tr -d '\r\n' < "$ARTIFACT_DIR/runtime-image-id.txt")"
  echo "[info] Using verified runtime-image-id.txt for server ID comparison (CI ID preserved in image-id.txt)"
elif command -v python3 >/dev/null 2>&1; then
  python3 "$SCRIPT_DIR/verify-oci-archive.py" "$ARTIFACT_DIR"
fi

# Save current deployment state for rollback before any changes
umask 077
ROLLBACK_DIR="$DEPLOY_DIR/.rollback"
mkdir -p "$ROLLBACK_DIR"
chmod 700 "$ROLLBACK_DIR"

PREV_IMAGE_REF="$(grep -E '^APP_IMAGE=' "$DEPLOY_DIR/.env" | head -n1 | cut -d= -f2- | tr -d '\r'\''" ' || true)"
if [[ -n "$PREV_IMAGE_REF" && "$PREV_IMAGE_REF" != *"<commit-sha>"* ]]; then
  printf '%s\n' "$PREV_IMAGE_REF" > "$ROLLBACK_DIR/prev-image-ref.txt"
  if docker image inspect "$PREV_IMAGE_REF" --format '{{.Id}}' > "$ROLLBACK_DIR/prev-image-id.txt" 2>/dev/null; then
    :
  else
    rm -f "$ROLLBACK_DIR/prev-image-id.txt"
  fi
fi
cp "$DEPLOY_DIR/.env" "$ROLLBACK_DIR/prev.env"
chmod 600 "$ROLLBACK_DIR/prev.env"
cp "$DEPLOY_DIR/compose.yaml" "$ROLLBACK_DIR/prev-compose.yaml"

if [[ "$SKIP_BACKUP" != "true" && -f "$DEPLOY_DIR/data/hub.db" ]]; then
  echo "[info] Taking pre-upgrade data backup..."
  "$SCRIPT_DIR/backup.sh" --dir "$DEPLOY_DIR"
fi

echo "[info] Loading image archive..."
docker load -i "$ARTIFACT_DIR/gemini-hub-linux-amd64.tar.gz"

LOADED_ARCH="$(docker image inspect "$NEW_IMAGE_REF" --format '{{.Os}}/{{.Architecture}}')"
if [[ "$LOADED_ARCH" != "linux/amd64" ]]; then
  echo "ERROR: Loaded image architecture is '$LOADED_ARCH', expected 'linux/amd64'." >&2
  exit 1
fi

LOADED_ID="$(docker image inspect "$NEW_IMAGE_REF" --format '{{.Id}}')"
ID_VERIFICATION_MODE="direct-match"
RUNTIME_VERIFIER_OUTPUT=""
if [[ "$LOADED_ID" != "$EXPECTED_IMAGE_ID" ]]; then
  echo "[info] Loaded image ID '$LOADED_ID' differs from expected '$EXPECTED_IMAGE_ID'; verifying against full archive identity chain..."
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: Loaded image ID '$LOADED_ID' differs from expected '$EXPECTED_IMAGE_ID', and python3 is required to verify runtime identity against the archive chain." >&2
    exit 1
  fi
  VERIFY_ARGS=("$ARTIFACT_DIR" --expected-runtime-id "$LOADED_ID")
  if [[ -f "$ARTIFACT_DIR/runtime-image-id.txt" ]]; then
    VERIFY_ARGS+=(--verify-runtime-id)
  fi
  if ! RUNTIME_VERIFIER_OUTPUT="$(python3 "$SCRIPT_DIR/verify-oci-archive.py" "${VERIFY_ARGS[@]}" 2>&1)"; then
    printf '%s\n' "$RUNTIME_VERIFIER_OUTPUT" >&2
    echo "ERROR: Loaded image ID '$LOADED_ID' does not match any cryptographically linked identity in '$ARTIFACT_DIR/gemini-hub-linux-amd64.tar.gz' (expected '$EXPECTED_IMAGE_ID')." >&2
    exit 1
  fi
  printf '%s\n' "$RUNTIME_VERIFIER_OUTPUT"
  ID_VERIFICATION_MODE="verified-chain-override"
  echo "[info] Verified divergent server runtime ID '$LOADED_ID' against full OCI identity chain (original image-id.txt preserved)."
fi

{
  printf 'image_ref=%s\n' "$NEW_IMAGE_REF"
  printf 'commit=%s\n' "$NEW_COMMIT"
  printf 'ci_image_id=%s\n' "$NEW_CI_IMAGE_ID"
  printf 'expected_image_id=%s\n' "$EXPECTED_IMAGE_ID"
  printf 'loaded_runtime_id=%s\n' "$LOADED_ID"
  printf 'verification_mode=%s\n' "$ID_VERIFICATION_MODE"
  if [[ -n "$RUNTIME_VERIFIER_OUTPUT" ]]; then
    printf '%s\n' "$RUNTIME_VERIFIER_OUTPUT"
  fi
} > "$ROLLBACK_DIR/verified-runtime-id-evidence.txt"
chmod 600 "$ROLLBACK_DIR/verified-runtime-id-evidence.txt"

# Update APP_IMAGE in .env cleanly without printing .env
TMP_ENV="$(mktemp "$DEPLOY_DIR/.env.XXXXXX")"
trap 'rm -f "$TMP_ENV"' EXIT
awk -v new_img="APP_IMAGE=${NEW_IMAGE_REF}" '
  BEGIN { updated=0 }
  /^APP_IMAGE=/ { print new_img; updated=1; next }
  { print }
  END { if (!updated) print new_img }
' "$DEPLOY_DIR/.env" > "$TMP_ENV"
chmod 600 "$TMP_ENV"
mv -f "$TMP_ENV" "$DEPLOY_DIR/.env"

echo "[info] Starting gemini-hub with $NEW_IMAGE_REF (--no-build --pull never)..."
(cd "$DEPLOY_DIR" && docker compose up -d --no-build --pull never gemini-hub)

HEALTH_URL="${HUB_HEALTH_URL:-http://127.0.0.1:18620/health}"
HEALTH_OK=false
for _ in $(seq 1 60); do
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
  echo "ERROR: gemini-hub failed health verification after upgrade." >&2
  (cd "$DEPLOY_DIR" && docker compose logs --tail=60 gemini-hub >&2) || true
  if [[ "$AUTO_ROLLBACK" == "true" && -f "$ROLLBACK_DIR/prev-image-ref.txt" ]]; then
    echo "[warn] Triggering automatic rollback..." >&2
    "$SCRIPT_DIR/rollback.sh" --dir "$DEPLOY_DIR"
  fi
  exit 1
fi

printf '%s\n' "$NEW_IMAGE_REF" > "$ROLLBACK_DIR/current-image-ref.txt"
printf '%s\n' "$LOADED_ID" > "$ROLLBACK_DIR/current-image-id.txt"
printf '%s\n' "$NEW_CI_IMAGE_ID" > "$ROLLBACK_DIR/current-ci-image-id.txt"
cp "$ROLLBACK_DIR/verified-runtime-id-evidence.txt" "$ROLLBACK_DIR/current-runtime-id-evidence.txt"
chmod 600 "$ROLLBACK_DIR/current-ci-image-id.txt" "$ROLLBACK_DIR/current-runtime-id-evidence.txt"
printf '%s\n' "$NEW_COMMIT" > "$ROLLBACK_DIR/current-commit.txt"

echo "[ok] Upgrade succeeded: $NEW_IMAGE_REF (id=$LOADED_ID, commit=$NEW_COMMIT)"
