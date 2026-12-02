"""Secret redaction and cookie masking utilities."""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

from loguru import logger

_COOKIE_NAMES = (
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSID",
    "__Secure-3PSIDTS",
    "__Secure-OSID",
    "OSID",
    "NID",
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
)

_COOKIE_PAIR_RE = re.compile(
    r"(?i)\b(" + "|".join(re.escape(name) for name in _COOKIE_NAMES) + r")\s*=\s*[^;\s,\"']+"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._\-~+/=]+")
_KEY_TOKEN_RE = re.compile(r"\bghub_[A-Za-z0-9_\-]{8,}\b")
_PROXY_AUTH_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^:/@\s]+):([^/@\s]+)@")
_PASSWORD_KV_RE = re.compile(r'(?i)("?(?:password|master_key|secret|api_key|cookies?)"?\s*[:=]\s*)"([^"]+)"')


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub cookies, tokens, API keys, and proxy credentials from text."""
    if not text:
        return text
    cleaned = _COOKIE_PAIR_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    cleaned = _BEARER_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _KEY_TOKEN_RE.sub("ghub_[REDACTED]", cleaned)
    cleaned = _PROXY_AUTH_RE.sub(r"\1***:***@", cleaned)
    cleaned = _PASSWORD_KV_RE.sub(r'\1"[REDACTED]"', cleaned)
    for secret in extra_secrets:
        if secret and len(secret) >= 6 and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def mask_secret_value(value: str | None) -> str:
    """Return a short non-reversible preview of a secret value."""
    if not value:
        return ""
    stripped = value.strip()
    if len(stripped) <= 12:
        return "****"
    return f"{stripped[:4]}...{stripped[-4:]}"


def mask_cookie_summary(psid: str, has_psidts: bool) -> str:
    """Return a safe display summary of stored Gemini session cookies."""
    ts_note = "1PSIDTS=present" if has_psidts else "1PSIDTS=none"
    return f"__Secure-1PSID={mask_secret_value(psid)}; {ts_note}"


def mask_proxy_url(proxy: str | None) -> str | None:
    """Return a proxy URL with any embedded username/password masked."""
    if not proxy:
        return None
    try:
        parts = urlsplit(proxy)
    except ValueError:
        return "[invalid-proxy]"
    if parts.username or parts.password:
        host_port = parts.hostname or ""
        if parts.port:
            host_port = f"{host_port}:{parts.port}"
        netloc = f"***:***@{host_port}" if host_port else "***:***"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return proxy


def configure_logging(level: str = "INFO") -> None:
    """Configure loguru with diagnose=False and automatic secret redaction."""
    logger.remove()

    def _patcher(record: dict) -> None:
        record["message"] = redact_secrets(str(record["message"]))

    logger.configure(patcher=_patcher)
    logger.add(
        sys.stderr,
        level=level.upper(),
        backtrace=False,
        diagnose=False,
        enqueue=False,
    )

    class _InterceptHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                lvl: str | int = logger.level(record.levelname).name
            except ValueError:
                lvl = record.levelno
            logger.opt(exception=record.exc_info).log(lvl, redact_secrets(record.getMessage()))

    logging.basicConfig(handlers=[_InterceptHandler()], level=logging.INFO, force=True)
