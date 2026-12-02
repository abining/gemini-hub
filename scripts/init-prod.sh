#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/init-prod.sh [OPTIONS]

Safely initialize a Gemini Hub deployment directory (data/, separate secrets/master.key,
.env with 0600 permissions, and optional scrypt HUB_ADMIN_PASSWORD_HASH).
Never prints master key material, passwords, or password hashes.

Options:
  --dir PATH                Target deployment directory (default: current directory)
  --set-admin-password      Prompt interactively (no echo) for initial admin password
  --admin-password-stdin    Read initial admin password (one line) from stdin
  --skip-admin              Skip admin password setup (use HTTPS /api/auth/setup later)
  --cookie-secure true|false Override HUB_COOKIE_SECURE in .env (default: keep/true)
  -h, --help                Show this help
EOF
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

TARGET_DIR="$(pwd)"
ADMIN_MODE="auto"
COOKIE_SECURE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir)
      TARGET_DIR="$2"
      shift 2
      ;;
    --set-admin-password)
      ADMIN_MODE="prompt"
      shift
      ;;
    --admin-password-stdin)
      ADMIN_MODE="stdin"
      shift
      ;;
    --skip-admin)
      ADMIN_MODE="skip"
      shift
      ;;
    --cookie-secure)
      case "$2" in
        true|false) COOKIE_SECURE="$2" ;;
        *) echo "ERROR: --cookie-secure must be 'true' or 'false'" >&2; exit 2 ;;
      esac
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

umask 077
mkdir -p "$TARGET_DIR"
TARGET_DIR="$(cd -- "$TARGET_DIR" && pwd)"

mkdir -p \
  "$TARGET_DIR/data" \
  "$TARGET_DIR/data/lmdb" \
  "$TARGET_DIR/data/media" \
  "$TARGET_DIR/data/cookies" \
  "$TARGET_DIR/secrets" \
  "$TARGET_DIR/backups" \
  "$TARGET_DIR/.rollback"

chmod 755 "$TARGET_DIR/data" "$TARGET_DIR/data/lmdb" "$TARGET_DIR/data/media"
chmod 700 "$TARGET_DIR/data/cookies" "$TARGET_DIR/secrets" "$TARGET_DIR/backups" "$TARGET_DIR/.rollback"

# 1. Generate separate master key only if missing (never overwrite existing key)
MASTER_KEY_FILE="$TARGET_DIR/secrets/master.key"
if [[ -f "$MASTER_KEY_FILE" ]]; then
  if [[ ! -s "$MASTER_KEY_FILE" ]]; then
    echo "ERROR: Existing $MASTER_KEY_FILE is empty. Refusing to overwrite; inspect manually." >&2
    exit 1
  fi
  chmod 600 "$MASTER_KEY_FILE"
  echo "[ok] Preserved existing master key at $MASTER_KEY_FILE"
else
  TMP_KEY="$(mktemp "$TARGET_DIR/secrets/.master.key.XXXXXX")"
  trap 'rm -f "$TMP_KEY"' EXIT
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import base64, secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"))' > "$TMP_KEY"
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32 | tr '+/' '-_' > "$TMP_KEY"
  else
    echo "ERROR: Neither python3 nor openssl is available to generate a secure master key." >&2
    exit 1
  fi
  chmod 600 "$TMP_KEY"
  mv -f "$TMP_KEY" "$MASTER_KEY_FILE"
  echo "[ok] Generated new separate master key at $MASTER_KEY_FILE (value not printed)"
fi

# 2. Initialize .env without overwriting existing configuration
ENV_FILE="$TARGET_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  if [[ -f "$TARGET_DIR/.env.example" ]]; then
    cp "$TARGET_DIR/.env.example" "$ENV_FILE"
  elif [[ -f "$REPO_ROOT/.env.example" ]]; then
    cp "$REPO_ROOT/.env.example" "$ENV_FILE"
  else
    cat > "$ENV_FILE" <<'EOF'
APP_IMAGE=ghcr.io/your-org/gemini-hub:<commit-sha>-gemini-hub
COMPOSE_PROJECT_NAME=gemini-hub
HUB_ENV=production
HUB_REQUIRE_MASTER_KEY=true
HUB_MASTER_KEY_FILE=/app/secrets/master.key
HUB_COOKIE_SECURE=true
HUB_TRUST_PROXY=true
HUB_LOG_LEVEL=INFO
HUB_ADMIN_PASSWORD_HASH=
HUB_ADMIN_PASSWORD_SYNC=false
EOF
  fi
  chmod 600 "$ENV_FILE"
  echo "[ok] Created $ENV_FILE (chmod 600). Remember to set APP_IMAGE before starting."
else
  chmod 600 "$ENV_FILE"
  echo "[ok] Preserved existing $ENV_FILE (ensured chmod 600)"
fi

if [[ -n "$COOKIE_SECURE" ]]; then
  python3 - "$ENV_FILE" "$COOKIE_SECURE" <<'PY'
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
val = sys.argv[2]
lines = env_path.read_text(encoding="utf-8").splitlines()
out = []
found = False
for line in lines:
    if line.startswith("HUB_COOKIE_SECURE="):
        out.append(f"HUB_COOKIE_SECURE={val}")
        found = True
    else:
        out.append(line)
if not found:
    out.append(f"HUB_COOKIE_SECURE={val}")
env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY
  chmod 600 "$ENV_FILE"
  echo "[ok] Set HUB_COOKIE_SECURE=$COOKIE_SECURE in $ENV_FILE"
fi

# 3. Optional initial admin password hash (scrypt, single-quoted for Compose)
if [[ "$ADMIN_MODE" == "auto" ]]; then
  if [[ -t 0 && -r /dev/tty ]]; then
    read -r -p "Set initial admin password hash into .env now? [y/N]: " REPLY < /dev/tty || REPLY="n"
    if [[ "$REPLY" =~ ^[Yy]$ ]]; then
      ADMIN_MODE="prompt"
    else
      ADMIN_MODE="skip"
    fi
  else
    ADMIN_MODE="skip"
  fi
fi

if [[ "$ADMIN_MODE" == "prompt" || "$ADMIN_MODE" == "stdin" ]]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is required to hash admin password with scrypt." >&2
    exit 1
  fi
  python3 -c '
import getpass
import hashlib
import os
import secrets
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
mode = sys.argv[2]

if mode == "stdin":
    raw = sys.stdin.readline()
    if not raw:
        raise SystemExit("ERROR: Expected password on stdin.")
    pw = raw.rstrip("\r\n")
else:
    if not sys.stdin.isatty():
        raise SystemExit("ERROR: Interactive TTY required for --set-admin-password.")
    pw = getpass.getpass("Enter initial admin password (>= 8 chars): ")
    confirm = getpass.getpass("Confirm initial admin password: ")
    if pw != confirm:
        raise SystemExit("ERROR: Passwords do not match.")

if len(pw) < 8 or len(pw) > 256:
    raise SystemExit("ERROR: Password length must be between 8 and 256 characters.")

salt = secrets.token_hex(16)
digest = hashlib.scrypt(
    pw.encode("utf-8"),
    salt=bytes.fromhex(salt),
    n=2**14,
    r=8,
    p=1,
    dklen=32,
).hex()
pw_hash = f"scrypt$16384$8$1${salt}${digest}"

lines = env_path.read_text(encoding="utf-8").splitlines()
out = []
replaced = False
for line in lines:
    if line.startswith("HUB_ADMIN_PASSWORD="):
        continue
    if line.startswith("HUB_ADMIN_PASSWORD_HASH="):
        out.append(f"HUB_ADMIN_PASSWORD_HASH=\x27{pw_hash}\x27")
        replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(f"HUB_ADMIN_PASSWORD_HASH=\x27{pw_hash}\x27")

env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
os.chmod(env_path, 0o600)
print("[ok] Wrote single-quoted scrypt HUB_ADMIN_PASSWORD_HASH into .env (secret not printed)")
' "$ENV_FILE" "$ADMIN_MODE"
else
  echo "[info] Skipped admin password hash generation (initialize via HTTPS /api/auth/setup on first boot)"
fi

# 4. Enforce container UID/GID 10001 ownership when running as root
if [[ "$(id -u)" -eq 0 ]]; then
  chown -R 10001:10001 "$TARGET_DIR/data" "$TARGET_DIR/secrets"
  chmod 700 "$TARGET_DIR/secrets" "$TARGET_DIR/data/cookies"
  chmod 600 "$TARGET_DIR/secrets/master.key"
  echo "[ok] Set ownership 10001:10001 on $TARGET_DIR/data and $TARGET_DIR/secrets"
else
  echo "[note] Not running as root; on Linux deployment host run: sudo chown -R 10001:10001 '$TARGET_DIR/data' '$TARGET_DIR/secrets'"
fi

echo "[done] Initialization complete in $TARGET_DIR"
