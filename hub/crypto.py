"""Master-key encryption for stored Gemini cookies and cookie header validation."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import HubSettings

_TOKEN_PREFIX = "v1:"


class MasterKeyError(RuntimeError):
    """Raised when the master encryption key is missing or invalid."""


class MasterKeyManager:
    """Encrypts and decrypts account credentials using AES-256-GCM."""

    def __init__(self, key_bytes: bytes) -> None:
        if len(key_bytes) < 16:
            raise MasterKeyError("Master key material must be at least 16 bytes.")
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"gemini-hub-salt-v1",
            info=b"gemini-hub-cookie-aead-v1",
        )
        self._aes_key = hkdf.derive(key_bytes)
        self._aead = AESGCM(self._aes_key)

    @classmethod
    def from_settings(cls, settings: HubSettings) -> "MasterKeyManager":
        """Load master key from HUB_MASTER_KEY or HUB_MASTER_KEY_FILE."""
        if settings.master_key:
            raw = settings.master_key.strip().encode("utf-8")
            return cls(raw)

        key_file: Path = settings.resolved_master_key_file
        if key_file.is_file():
            content = key_file.read_text(encoding="utf-8").strip()
            if not content:
                raise MasterKeyError(f"Master key file {key_file} is empty.")
            return cls(content.encode("utf-8"))

        if settings.require_master_key or settings.env.lower() == "production":
            raise MasterKeyError(
                "HUB_MASTER_KEY (or an existing HUB_MASTER_KEY_FILE) is required in production."
            )

        key_file.parent.mkdir(parents=True, exist_ok=True)
        generated = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        fd = os.open(str(key_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(generated + "\n")
        except Exception:
            if key_file.is_file():
                generated = key_file.read_text(encoding="utf-8").strip()
            else:
                raise
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass
        return cls(generated.encode("utf-8"))

    def encrypt(self, plaintext: str, aad: str) -> str:
        """Encrypt UTF-8 plaintext bound to row-level AAD."""
        nonce = secrets.token_bytes(12)
        ciphertext = self._aead.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
        blob = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
        return f"{_TOKEN_PREFIX}{blob}"

    def decrypt(self, token: str, aad: str) -> str:
        """Decrypt an encrypted token bound to row-level AAD."""
        if not token.startswith(_TOKEN_PREFIX):
            raise ValueError("Unsupported ciphertext format.")
        raw = base64.urlsafe_b64decode(token.removeprefix(_TOKEN_PREFIX).encode("ascii"))
        if len(raw) < 13:
            raise ValueError("Truncated ciphertext.")
        nonce, ciphertext = raw[:12], raw[12:]
        plaintext = self._aead.decrypt(nonce, ciphertext, aad.encode("utf-8"))
        return plaintext.decode("utf-8")


def normalize_cookie_input(
    cookies: str | None = None,
    secure_1psid: str | None = None,
    secure_1psidts: str | None = None,
) -> tuple[str, str, str | None, str]:
    """Validate and normalize Gemini session cookies without echoing secrets.

    Returns (normalized_cookie_header, secure_1psid, secure_1psidts, psid_fingerprint).
    """
    pairs: dict[str, str] = {}

    if cookies is not None:
        cleaned = cookies.strip()
        if cleaned.lower().startswith("cookie:"):
            cleaned = cleaned.split(":", 1)[1].strip()
        for segment in cleaned.split(";"):
            part = segment.strip()
            if not part or "=" not in part:
                continue
            name, val = part.split("=", 1)
            name = name.strip()
            val = val.strip()
            if name and val:
                pairs[name] = val

    if secure_1psid and secure_1psid.strip():
        pairs["__Secure-1PSID"] = secure_1psid.strip()
    if secure_1psidts and secure_1psidts.strip():
        pairs["__Secure-1PSIDTS"] = secure_1psidts.strip()

    psid = pairs.get("__Secure-1PSID", "").strip()
    if not psid:
        raise ValueError("Cookie payload must contain a non-empty __Secure-1PSID value.")

    psidts = pairs.get("__Secure-1PSIDTS", "").strip() or None
    header = "; ".join(f"{k}={v}" for k, v in pairs.items())
    fingerprint = hashlib.sha256(psid.encode("utf-8")).hexdigest()[:16]
    return header, psid, psidts, fingerprint


EXTENSION_COOKIE_WHITELIST: frozenset[str] = frozenset({"__Secure-1PSID", "__Secure-1PSIDTS"})


def normalize_extension_cookies(cookies: object) -> tuple[str, str, str | None, str]:
    """Strictly validate extension-imported cookies against the explicit whitelist.

    Only `__Secure-1PSID` (required) and `__Secure-1PSIDTS` (optional) are permitted.
    Error messages are intentionally generic and never echo cookie names or values.
    """
    if not isinstance(cookies, dict) or not cookies:
        raise ValueError("Cookie payload must be a non-empty object.")

    for key in cookies:
        if not isinstance(key, str) or key not in EXTENSION_COOKIE_WHITELIST:
            raise ValueError("Only __Secure-1PSID and optional __Secure-1PSIDTS cookies are permitted.")

    def _clean_cookie_value(raw: object) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError("Invalid cookie value format.")
        cleaned = raw.strip()
        if not cleaned:
            return None
        if ";" in cleaned or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
            raise ValueError("Invalid cookie value format.")
        return cleaned

    psid = _clean_cookie_value(cookies.get("__Secure-1PSID"))
    if not psid:
        raise ValueError("Cookie payload must contain a valid __Secure-1PSID value.")

    psidts = _clean_cookie_value(cookies.get("__Secure-1PSIDTS")) if "__Secure-1PSIDTS" in cookies else None

    pairs: dict[str, str] = {"__Secure-1PSID": psid}
    if psidts:
        pairs["__Secure-1PSIDTS"] = psidts

    header = "; ".join(f"{k}={v}" for k, v in pairs.items())
    fingerprint = hashlib.sha256(psid.encode("utf-8")).hexdigest()[:16]
    return header, psid, psidts, fingerprint
