"""Password hashing, API key hashing, admin sessions, CSRF, and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request, status

from .config import HubSettings

SESSION_COOKIE_NAME = "ghub_session"
CSRF_HEADER_NAME = "x-csrf-token"
PAIRING_TOKEN_PREFIX = "ghub_pair_"
PAIRING_TOKEN_TTL_SECONDS = 300

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(password: str) -> str:
    """Hash a password with scrypt and a random 16-byte salt."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    salt = secrets.token_hex(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt),
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    ).hex()
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a password against a stored scrypt hash in constant time."""
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def hash_token(token: str) -> str:
    """Hash an opaque high-entropy bearer/session token with SHA-256."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key: returns (raw_key, key_prefix, key_hash)."""
    raw = f"ghub_{secrets.token_urlsafe(32)}"
    prefix = f"{raw[:12]}...{raw[-4:]}"
    return raw, prefix, hash_token(raw)


def generate_pairing_token() -> tuple[str, str]:
    """Generate a short-lived one-use extension pairing token: (raw_token, token_hash)."""
    raw = f"{PAIRING_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    return raw, hash_token(raw)


def generate_session_tokens() -> tuple[str, str, str]:
    """Generate (raw_session_token, session_token_hash, csrf_token)."""
    raw = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    return raw, hash_token(raw), csrf


def get_client_ip(request: Request, settings: HubSettings) -> str:
    """Extract client IP, trusting X-Forwarded-For only when configured."""
    if settings.trust_proxy:
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@dataclass(slots=True)
class AdminSession:
    token_hash: str
    csrf_token: str
    created_at: float
    expires_at: float
    ip: str


def extract_bearer_token(request: Request) -> str | None:
    """Extract token from Authorization: Bearer <token> header."""
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer":
        return None
    stripped = token.strip()
    return stripped or None


def require_admin_session(request: Request) -> AdminSession:
    """Validate HttpOnly admin session cookie against SQLite session store."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")
    db = request.app.state.db
    session = db.get_admin_session(hash_token(raw_token), now=time.time())
    if session is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Session expired or invalid.")
    db.touch_admin_session(session.token_hash, now=time.time())
    return session


def require_csrf(
    request: Request,
    session: AdminSession = Depends(require_admin_session),
) -> AdminSession:
    """Verify X-CSRF-Token on state-changing requests authenticated via session cookie."""
    header_token = request.headers.get(CSRF_HEADER_NAME, "")
    if not header_token or not hmac.compare_digest(header_token, session.csrf_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Invalid or missing CSRF token.")
    return session
