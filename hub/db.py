"""SQLite persistence layer for Gemini Hub management, keys, chats, and logs."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .crypto import MasterKeyManager
from .redaction import mask_cookie_summary, mask_proxy_url, redact_secrets
from .security import AdminSession, PAIRING_TOKEN_TTL_SECONDS, generate_api_key, generate_pairing_token, hash_token


class PairingTokenError(ValueError):
    """Raised when an extension pairing token is invalid, expired, or already redeemed."""


@dataclass(slots=True)
class AccountRecord:
    id: str
    label: str
    encrypted_cookies: str
    cookie_preview: str
    cookie_fingerprint: str
    proxy: str | None
    impersonate: str | None
    enabled: bool
    weight: int
    max_concurrency: int
    status: str
    account_status_code: int | None
    last_error: str | None
    cooldown_until: float
    consecutive_failures: int
    success_count: int
    failure_count: int
    available_models: list[str]
    usage_info: dict[str, Any]
    last_probed_at: float | None
    created_at: float
    updated_at: float

    def to_public(self, *, inflight: int = 0, draining: bool = False, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        cooldown_remaining = max(0.0, self.cooldown_until - ts)
        return {
            "id": self.id,
            "label": self.label,
            "cookie_preview": self.cookie_preview,
            "cookie_fingerprint": self.cookie_fingerprint,
            "proxy_masked": mask_proxy_url(self.proxy),
            "impersonate": self.impersonate,
            "enabled": self.enabled,
            "weight": self.weight,
            "max_concurrency": self.max_concurrency,
            "status": self.status,
            "account_status_code": self.account_status_code,
            "last_error": self.last_error,
            "cooldown_until": self.cooldown_until if cooldown_remaining > 0 else 0.0,
            "cooldown_remaining_s": round(cooldown_remaining, 2),
            "inflight": inflight,
            "draining": draining,
            "consecutive_failures": self.consecutive_failures,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "available_models": list(self.available_models),
            "usage_info": dict(self.usage_info),
            "last_probed_at": self.last_probed_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class ApiKeyRecord:
    id: str
    name: str
    key_prefix: str
    key_hash: str
    scopes: list[str]
    revoked_at: float | None
    last_used_at: float | None
    created_at: float

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "key_prefix": self.key_prefix,
            "scopes": list(self.scopes),
            "revoked_at": self.revoked_at,
            "active": self.revoked_at is None,
            "last_used_at": self.last_used_at,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class ConversationRecord:
    id: str
    title: str
    model: str | None
    account_id: str | None
    gemini_metadata: list[str | None] | None
    pinned: bool
    created_at: float
    updated_at: float
    message_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "model": self.model,
            "account_id": self.account_id,
            "has_gemini_session": bool(self.gemini_metadata and self.gemini_metadata[0]),
            "pinned": self.pinned,
            "message_count": self.message_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class MessageRecord:
    id: str
    conversation_id: str
    role: str
    content: str
    thoughts: str | None
    model: str | None
    account_id: str | None
    status: str
    error_message: str | None
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "role": self.role,
            "content": self.content,
            "thoughts": self.thoughts,
            "model": self.model,
            "account_id": self.account_id,
            "status": self.status,
            "error_message": self.error_message,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class PairingTokenRecord:
    id: str
    account_id: str | None
    label: str
    created_at: float
    expires_at: float
    redeemed_at: float | None
    redeemed_account_id: str | None

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "account_id": self.account_id,
            "mode": "refresh_existing" if self.account_id else "create_disabled",
            "label": self.label,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "redeemed_at": self.redeemed_at,
            "redeemed_account_id": self.redeemed_account_id,
        }


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS admin_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    ip TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS login_attempts (
    ip TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL,
    window_started_at REAL NOT NULL,
    locked_until REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    encrypted_cookies TEXT NOT NULL,
    cookie_preview TEXT NOT NULL,
    cookie_fingerprint TEXT NOT NULL,
    proxy TEXT,
    impersonate TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    weight INTEGER NOT NULL DEFAULT 1,
    max_concurrency INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unknown',
    account_status_code INTEGER,
    last_error TEXT,
    cooldown_until REAL NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    available_models_json TEXT NOT NULL DEFAULT '[]',
    usage_info_json TEXT NOT NULL DEFAULT '{}',
    last_probed_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_prefix TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    scopes_json TEXT NOT NULL DEFAULT '["chat","models"]',
    revoked_at REAL,
    last_used_at REAL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    model TEXT,
    account_id TEXT,
    gemini_metadata_json TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    thoughts TEXT,
    model TEXT,
    account_id TEXT,
    status TEXT NOT NULL DEFAULT 'completed',
    error_message TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_conv_created ON messages(conversation_id, created_at);

CREATE TABLE IF NOT EXISTS request_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    surface TEXT NOT NULL,
    api_key_id TEXT,
    conversation_id TEXT,
    account_id TEXT,
    model TEXT,
    stream INTEGER NOT NULL DEFAULT 0,
    status_code INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    error_code TEXT,
    error_summary TEXT,
    prompt_chars INTEGER NOT NULL DEFAULT 0,
    response_chars INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_request_logs_created ON request_logs(created_at DESC);

CREATE TABLE IF NOT EXISTS extension_pairing_tokens (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    account_id TEXT REFERENCES accounts(id) ON DELETE CASCADE,
    label TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    redeemed_at REAL,
    redeemed_account_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_pairing_tokens_expires ON extension_pairing_tokens(expires_at);
"""


class HubDatabase:
    """Thread-safe SQLite store for Gemini Hub."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def ping(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1").fetchone()
            return row is not None and row[0] == 1

    # --- Admin config & settings ---

    def get_config_value(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM admin_config WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_config_value(self, key: str, value: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO admin_config(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, value, now),
            )
            self._conn.commit()

    def get_admin_password_hash(self) -> str | None:
        return self.get_config_value("admin_password_hash")

    def set_admin_password_hash(self, password_hash: str) -> None:
        self.set_config_value("admin_password_hash", password_hash)

    def get_runtime_settings(self) -> dict[str, Any]:
        raw = self.get_config_value("runtime_settings")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def update_runtime_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        current = self.get_runtime_settings()
        current.update({k: v for k, v in updates.items() if v is not None})
        self.set_config_value("runtime_settings", json.dumps(current))
        return current

    # --- Admin sessions & rate limiting ---

    def create_admin_session(
        self, token_hash: str, csrf_token: str, ttl_seconds: int, ip: str
    ) -> AdminSession:
        now = time.time()
        expires_at = now + ttl_seconds
        with self._lock:
            self._conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
            self._conn.execute(
                """
                INSERT INTO admin_sessions(token_hash, csrf_token, created_at, expires_at, last_seen_at, ip)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token_hash, csrf_token, now, expires_at, now, ip),
            )
            self._conn.commit()
        return AdminSession(
            token_hash=token_hash,
            csrf_token=csrf_token,
            created_at=now,
            expires_at=expires_at,
            ip=ip,
        )

    def get_admin_session(self, token_hash: str, now: float | None = None) -> AdminSession | None:
        ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM admin_sessions WHERE token_hash = ? AND expires_at > ?",
                (token_hash, ts),
            ).fetchone()
            if not row:
                return None
            return AdminSession(
                token_hash=row["token_hash"],
                csrf_token=row["csrf_token"],
                created_at=row["created_at"],
                expires_at=row["expires_at"],
                ip=row["ip"],
            )

    def touch_admin_session(self, token_hash: str, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                "UPDATE admin_sessions SET last_seen_at = ? WHERE token_hash = ?",
                (ts, token_hash),
            )
            self._conn.commit()

    def delete_admin_session(self, token_hash: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))
            self._conn.commit()

    def revoke_other_sessions(self, keep_token_hash: str | None = None) -> None:
        with self._lock:
            if keep_token_hash:
                self._conn.execute(
                    "DELETE FROM admin_sessions WHERE token_hash != ?", (keep_token_hash,)
                )
            else:
                self._conn.execute("DELETE FROM admin_sessions")
            self._conn.commit()

    def check_login_lockout(self, ip: str, now: float | None = None) -> float:
        """Return remaining lockout seconds for IP, or 0.0 if not locked."""
        ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT locked_until FROM login_attempts WHERE ip = ?", (ip,)
            ).fetchone()
            if row and row["locked_until"] > ts:
                return float(row["locked_until"] - ts)
            return 0.0

    def record_login_failure(
        self,
        ip: str,
        *,
        max_attempts: int,
        window_seconds: int,
        lockout_seconds: int,
        now: float | None = None,
    ) -> tuple[int, float]:
        """Record failed login attempt; returns (fail_count, locked_remaining_s)."""
        ts = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT fail_count, window_started_at, locked_until FROM login_attempts WHERE ip = ?",
                (ip,),
            ).fetchone()
            if row is None or (ts - row["window_started_at"] > window_seconds and row["locked_until"] <= ts):
                fail_count = 1
                window_started = ts
                locked_until = 0.0
            else:
                fail_count = int(row["fail_count"]) + 1
                window_started = float(row["window_started_at"])
                locked_until = float(row["locked_until"])

            if fail_count >= max_attempts:
                locked_until = max(locked_until, ts + lockout_seconds)

            self._conn.execute(
                """
                INSERT INTO login_attempts(ip, fail_count, window_started_at, locked_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(ip) DO UPDATE SET
                    fail_count=excluded.fail_count,
                    window_started_at=excluded.window_started_at,
                    locked_until=excluded.locked_until
                """,
                (ip, fail_count, window_started, locked_until),
            )
            self._conn.commit()
            return fail_count, max(0.0, locked_until - ts)

    def clear_login_failures(self, ip: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM login_attempts WHERE ip = ?", (ip,))
            self._conn.commit()

    # --- Accounts ---

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> AccountRecord:
        return AccountRecord(
            id=row["id"],
            label=row["label"],
            encrypted_cookies=row["encrypted_cookies"],
            cookie_preview=row["cookie_preview"],
            cookie_fingerprint=row["cookie_fingerprint"],
            proxy=row["proxy"],
            impersonate=row["impersonate"],
            enabled=bool(row["enabled"]),
            weight=int(row["weight"]),
            max_concurrency=int(row["max_concurrency"]),
            status=row["status"],
            account_status_code=row["account_status_code"],
            last_error=row["last_error"],
            cooldown_until=float(row["cooldown_until"]),
            consecutive_failures=int(row["consecutive_failures"]),
            success_count=int(row["success_count"]),
            failure_count=int(row["failure_count"]),
            available_models=json.loads(row["available_models_json"] or "[]"),
            usage_info=json.loads(row["usage_info_json"] or "{}"),
            last_probed_at=row["last_probed_at"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def create_account(
        self,
        *,
        account_id: str | None,
        label: str,
        cookie_header: str,
        psid: str,
        has_psidts: bool,
        fingerprint: str,
        crypto: MasterKeyManager,
        proxy: str | None = None,
        impersonate: str | None = None,
        enabled: bool = True,
        weight: int = 1,
        max_concurrency: int = 1,
    ) -> AccountRecord:
        aid = account_id.strip() if account_id else f"acc_{uuid.uuid4().hex[:12]}"
        now = time.time()
        encrypted = crypto.encrypt(cookie_header, aad=f"account:{aid}")
        preview = mask_cookie_summary(psid, has_psidts)
        status = "unknown" if enabled else "disabled"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO accounts(
                    id, label, encrypted_cookies, cookie_preview, cookie_fingerprint,
                    proxy, impersonate, enabled, weight, max_concurrency, status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    label.strip(),
                    encrypted,
                    preview,
                    fingerprint,
                    proxy.strip() if proxy else None,
                    impersonate.strip() if impersonate else None,
                    1 if enabled else 0,
                    max(1, int(weight)),
                    max(1, int(max_concurrency)),
                    status,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
            assert row is not None
            return self._row_to_account(row)

    def list_accounts(self) -> list[AccountRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM accounts ORDER BY created_at ASC, id ASC"
            ).fetchall()
            return [self._row_to_account(r) for r in rows]

    def get_account(self, account_id: str) -> AccountRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return self._row_to_account(row) if row else None

    def decrypt_account_cookies(self, account: AccountRecord, crypto: MasterKeyManager) -> str:
        return crypto.decrypt(account.encrypted_cookies, aad=f"account:{account.id}")

    def update_account(
        self,
        account_id: str,
        *,
        label: str | None = None,
        cookie_payload: tuple[str, str, bool, str] | None = None,
        crypto: MasterKeyManager | None = None,
        proxy: tuple[bool, str | None] | None = None,
        impersonate: tuple[bool, str | None] | None = None,
        enabled: bool | None = None,
        weight: int | None = None,
        max_concurrency: int | None = None,
    ) -> AccountRecord | None:
        with self._lock:
            existing = self.get_account(account_id)
            if existing is None:
                return None

            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [time.time()]

            if label is not None:
                sets.append("label = ?")
                params.append(label.strip())
            if cookie_payload is not None:
                assert crypto is not None
                cookie_header, psid, has_psidts, fingerprint = cookie_payload
                sets.extend([
                    "encrypted_cookies = ?",
                    "cookie_preview = ?",
                    "cookie_fingerprint = ?",
                    "cooldown_until = 0",
                    "consecutive_failures = 0",
                    "last_error = NULL",
                    "status = ?",
                ])
                params.extend([
                    crypto.encrypt(cookie_header, aad=f"account:{account_id}"),
                    mask_cookie_summary(psid, has_psidts),
                    fingerprint,
                    "unknown" if (enabled if enabled is not None else existing.enabled) else "disabled",
                ])
            if proxy is not None:
                sets.append("proxy = ?")
                params.append(proxy[1].strip() if proxy[1] else None)
            if impersonate is not None:
                sets.append("impersonate = ?")
                params.append(impersonate[1].strip() if impersonate[1] else None)
            if enabled is not None:
                sets.append("enabled = ?")
                params.append(1 if enabled else 0)
                if not enabled:
                    sets.append("status = 'disabled'")
                elif existing.status == "disabled":
                    sets.append("status = 'unknown'")
            if weight is not None:
                sets.append("weight = ?")
                params.append(max(1, int(weight)))
            if max_concurrency is not None:
                sets.append("max_concurrency = ?")
                params.append(max(1, int(max_concurrency)))

            params.append(account_id)
            self._conn.execute(
                f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
            self._conn.commit()
            return self.get_account(account_id)

    def record_account_probe(
        self,
        account_id: str,
        *,
        status_label: str,
        status_code: int | None,
        models: list[str] | None,
        usage_info: dict[str, Any] | None,
        last_error: str | None,
        cooldown_until: float = 0.0,
        reset_failures: bool = False,
    ) -> AccountRecord | None:
        now = time.time()
        safe_error = redact_secrets(last_error)[:400] if last_error else None
        with self._lock:
            existing = self.get_account(account_id)
            if existing is None:
                return None
            models_json = json.dumps(models if models is not None else existing.available_models)
            usage_json = json.dumps(usage_info if usage_info is not None else existing.usage_info)
            failures = 0 if reset_failures else existing.consecutive_failures
            self._conn.execute(
                """
                UPDATE accounts
                SET status = ?, account_status_code = ?, available_models_json = ?,
                    usage_info_json = ?, last_error = ?, cooldown_until = ?,
                    consecutive_failures = ?, last_probed_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status_label,
                    status_code,
                    models_json,
                    usage_json,
                    safe_error,
                    cooldown_until,
                    failures,
                    now,
                    now,
                    account_id,
                ),
            )
            self._conn.commit()
            return self.get_account(account_id)

    def record_account_success(
        self,
        account_id: str,
        *,
        models: list[str] | None = None,
        usage_info: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            existing = self.get_account(account_id)
            if existing is None:
                return
            models_json = json.dumps(models if models is not None else existing.available_models)
            usage_json = json.dumps(usage_info if usage_info is not None else existing.usage_info)
            new_status = "healthy" if existing.enabled else "disabled"
            self._conn.execute(
                """
                UPDATE accounts
                SET status = ?, last_error = NULL, cooldown_until = 0,
                    consecutive_failures = 0, success_count = success_count + 1,
                    available_models_json = ?, usage_info_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, models_json, usage_json, now, account_id),
            )
            self._conn.commit()

    def record_account_failure(
        self,
        account_id: str,
        *,
        status_label: str,
        last_error: str,
        cooldown_until: float,
        consecutive_failures: int,
        status_code: int | None = None,
    ) -> None:
        now = time.time()
        safe_error = redact_secrets(last_error)[:400]
        with self._lock:
            self._conn.execute(
                """
                UPDATE accounts
                SET status = ?, account_status_code = COALESCE(?, account_status_code),
                    last_error = ?, cooldown_until = ?,
                    consecutive_failures = ?, failure_count = failure_count + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    status_label,
                    status_code,
                    safe_error,
                    cooldown_until,
                    consecutive_failures,
                    now,
                    account_id,
                ),
            )
            self._conn.commit()

    def clear_account_cooldown(self, account_id: str) -> AccountRecord | None:
        now = time.time()
        with self._lock:
            existing = self.get_account(account_id)
            if existing is None:
                return None
            new_status = "unknown" if existing.enabled else "disabled"
            self._conn.execute(
                """
                UPDATE accounts
                SET cooldown_until = 0, consecutive_failures = 0, last_error = NULL,
                    status = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_status, now, account_id),
            )
            self._conn.commit()
            return self.get_account(account_id)

    def delete_account(self, account_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # --- API Keys ---

    @staticmethod
    def _row_to_api_key(row: sqlite3.Row) -> ApiKeyRecord:
        return ApiKeyRecord(
            id=row["id"],
            name=row["name"],
            key_prefix=row["key_prefix"],
            key_hash=row["key_hash"],
            scopes=json.loads(row["scopes_json"] or '["chat","models"]'),
            revoked_at=row["revoked_at"],
            last_used_at=row["last_used_at"],
            created_at=float(row["created_at"]),
        )

    def create_api_key(self, name: str, scopes: list[str] | None = None) -> tuple[str, ApiKeyRecord]:
        raw_key, prefix, key_hash = generate_api_key()
        kid = f"key_{uuid.uuid4().hex[:12]}"
        now = time.time()
        scope_list = scopes or ["chat", "models"]
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO api_keys(id, name, key_prefix, key_hash, scopes_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (kid, name.strip(), prefix, key_hash, json.dumps(scope_list), now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (kid,)).fetchone()
            assert row is not None
            return raw_key, self._row_to_api_key(row)

    def list_api_keys(self) -> list[ApiKeyRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM api_keys ORDER BY created_at DESC").fetchall()
            return [self._row_to_api_key(r) for r in rows]

    def verify_api_key(self, raw_key: str) -> ApiKeyRecord | None:
        key_hash = hash_token(raw_key)
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL",
                (key_hash,),
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, row["id"])
            )
            self._conn.commit()
            return self._row_to_api_key(row)

    def revoke_api_key(self, key_id: str) -> ApiKeyRecord | None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE api_keys SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
                (now, key_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
            return self._row_to_api_key(row) if row else None

    # --- Browser Extension Pairing Tokens ---

    @staticmethod
    def _row_to_pairing_token(row: sqlite3.Row) -> PairingTokenRecord:
        return PairingTokenRecord(
            id=row["id"],
            account_id=row["account_id"],
            label=row["label"],
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            redeemed_at=float(row["redeemed_at"]) if row["redeemed_at"] is not None else None,
            redeemed_account_id=row["redeemed_account_id"],
        )

    def create_pairing_token(
        self,
        *,
        account_id: str | None = None,
        label: str = "",
        ttl_seconds: int = PAIRING_TOKEN_TTL_SECONDS,
        now: float | None = None,
    ) -> tuple[str, PairingTokenRecord]:
        ts = time.time() if now is None else now
        raw_token, token_hash = generate_pairing_token()
        pid = f"pair_{uuid.uuid4().hex[:12]}"
        expires_at = ts + max(1, int(ttl_seconds))
        clean_label = label.strip()[:120]

        with self._lock:
            if account_id is not None and self.get_account(account_id) is None:
                raise KeyError(account_id)
            self._conn.execute(
                "DELETE FROM extension_pairing_tokens WHERE expires_at <= ?",
                (ts - 86400,),
            )
            self._conn.execute(
                """
                INSERT INTO extension_pairing_tokens(
                    id, token_hash, account_id, label, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pid, token_hash, account_id, clean_label, ts, expires_at),
            )
            self._conn.commit()
            row = self._conn.execute(
                """
                SELECT id, account_id, label, created_at, expires_at, redeemed_at, redeemed_account_id
                FROM extension_pairing_tokens WHERE id = ?
                """,
                (pid,),
            ).fetchone()
            assert row is not None
            return raw_token, self._row_to_pairing_token(row)

    def list_active_pairing_tokens(self, now: float | None = None) -> list[PairingTokenRecord]:
        ts = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, account_id, label, created_at, expires_at, redeemed_at, redeemed_account_id
                FROM extension_pairing_tokens
                WHERE redeemed_at IS NULL AND expires_at > ?
                ORDER BY created_at DESC, id DESC
                """,
                (ts,),
            ).fetchall()
            return [self._row_to_pairing_token(r) for r in rows]

    def revoke_pairing_token(self, token_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM extension_pairing_tokens WHERE id = ? AND redeemed_at IS NULL",
                (token_id,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def verify_pairing_token_active(
        self, raw_token: str, now: float | None = None
    ) -> PairingTokenRecord | None:
        """Read-only active-token check; single redemption must still enforce atomicity."""
        if not raw_token:
            return None
        ts = time.time() if now is None else now
        token_hash = hash_token(raw_token)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, account_id, label, created_at, expires_at, redeemed_at, redeemed_account_id
                FROM extension_pairing_tokens
                WHERE token_hash = ? AND redeemed_at IS NULL AND expires_at > ?
                """,
                (token_hash, ts),
            ).fetchone()
            return self._row_to_pairing_token(row) if row else None

    def redeem_pairing_token_and_upsert_account(
        self,
        *,
        raw_token: str,
        cookie_header: str,
        psid: str,
        has_psidts: bool,
        fingerprint: str,
        crypto: MasterKeyManager,
        label: str | None = None,
        now: float | None = None,
    ) -> tuple[AccountRecord, str]:
        """Atomically redeem a one-use pairing token and create or refresh an account."""
        ts = time.time() if now is None else now
        token_hash = hash_token(raw_token)
        preview = mask_cookie_summary(psid, has_psidts)

        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    UPDATE extension_pairing_tokens
                    SET redeemed_at = ?
                    WHERE token_hash = ?
                      AND redeemed_at IS NULL
                      AND expires_at > ?
                    """,
                    (ts, token_hash, ts),
                )
                if cur.rowcount != 1:
                    raise PairingTokenError("Invalid, expired, or already used pairing token.")

                tok_row = self._conn.execute(
                    "SELECT id, account_id, label FROM extension_pairing_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                if tok_row is None:
                    raise PairingTokenError("Invalid, expired, or already used pairing token.")

                token_id: str = tok_row["id"]
                bound_account_id: str | None = tok_row["account_id"]
                token_label: str = (tok_row["label"] or "").strip()

                if bound_account_id is not None:
                    existing_row = self._conn.execute(
                        "SELECT * FROM accounts WHERE id = ?",
                        (bound_account_id,),
                    ).fetchone()
                    if existing_row is None:
                        raise PairingTokenError("Target account no longer exists.")
                    existing = self._row_to_account(existing_row)
                    encrypted = crypto.encrypt(cookie_header, aad=f"account:{existing.id}")
                    next_status = "unknown" if existing.enabled else "disabled"
                    # Preserve existing label, proxy, impersonate, enabled, weight, and max_concurrency.
                    self._conn.execute(
                        """
                        UPDATE accounts
                        SET encrypted_cookies = ?,
                            cookie_preview = ?,
                            cookie_fingerprint = ?,
                            cooldown_until = 0,
                            consecutive_failures = 0,
                            last_error = NULL,
                            status = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (encrypted, preview, fingerprint, next_status, ts, existing.id),
                    )
                    target_account_id = existing.id
                    mode = "refreshed"
                else:
                    aid = f"acc_{uuid.uuid4().hex[:12]}"
                    ext_label = (label or "").strip()
                    final_label = (ext_label or token_label or f"浏览器导入 {aid[-6:]}")[:120]
                    encrypted = crypto.encrypt(cookie_header, aad=f"account:{aid}")
                    self._conn.execute(
                        """
                        INSERT INTO accounts(
                            id, label, encrypted_cookies, cookie_preview, cookie_fingerprint,
                            proxy, impersonate, enabled, weight, max_concurrency, status,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, NULL, NULL, 0, 1, 1, 'disabled', ?, ?)
                        """,
                        (aid, final_label, encrypted, preview, fingerprint, ts, ts),
                    )
                    target_account_id = aid
                    mode = "created_disabled"

                self._conn.execute(
                    "UPDATE extension_pairing_tokens SET redeemed_account_id = ? WHERE id = ?",
                    (target_account_id, token_id),
                )
                self._conn.commit()

                acc_row = self._conn.execute(
                    "SELECT * FROM accounts WHERE id = ?",
                    (target_account_id,),
                ).fetchone()
                assert acc_row is not None
                return self._row_to_account(acc_row), mode
            except BaseException:
                self._conn.rollback()
                raise

    # --- UI Conversations & Messages ---

    @staticmethod
    def _row_to_conversation(row: sqlite3.Row) -> ConversationRecord:
        meta = json.loads(row["gemini_metadata_json"]) if row["gemini_metadata_json"] else None
        msg_count = int(row["message_count"]) if "message_count" in row.keys() else 0
        return ConversationRecord(
            id=row["id"],
            title=row["title"],
            model=row["model"],
            account_id=row["account_id"],
            gemini_metadata=meta,
            pinned=bool(row["pinned"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            message_count=msg_count,
        )

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> MessageRecord:
        return MessageRecord(
            id=row["id"],
            conversation_id=row["conversation_id"],
            role=row["role"],
            content=row["content"],
            thoughts=row["thoughts"],
            model=row["model"],
            account_id=row["account_id"],
            status=row["status"],
            error_message=row["error_message"],
            created_at=float(row["created_at"]),
        )

    def create_conversation(self, title: str = "新对话", model: str | None = None) -> ConversationRecord:
        cid = f"conv_{uuid.uuid4().hex[:16]}"
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversations(id, title, model, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cid, title.strip() or "新对话", model, now, now),
            )
            self._conn.commit()
            conv = self.get_conversation(cid)
            assert conv is not None
            return conv

    def list_conversations(self) -> list[ConversationRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*, COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN messages m ON m.conversation_id = c.id
                GROUP BY c.id
                ORDER BY c.pinned DESC, c.updated_at DESC
                """
            ).fetchall()
            return [self._row_to_conversation(r) for r in rows]

    def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT c.*, COUNT(m.id) AS message_count
                FROM conversations c
                LEFT JOIN messages m ON m.conversation_id = c.id
                WHERE c.id = ?
                GROUP BY c.id
                """,
                (conversation_id,),
            ).fetchone()
            return self._row_to_conversation(row) if row else None

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        model: tuple[bool, str | None] | None = None,
        pinned: bool | None = None,
        account_id: tuple[bool, str | None] | None = None,
        gemini_metadata: tuple[bool, list[str | None] | None] | None = None,
    ) -> ConversationRecord | None:
        with self._lock:
            if self.get_conversation(conversation_id) is None:
                return None
            sets = ["updated_at = ?"]
            params: list[Any] = [time.time()]
            if title is not None:
                sets.append("title = ?")
                params.append(title.strip() or "新对话")
            if model is not None:
                sets.append("model = ?")
                params.append(model[1])
            if pinned is not None:
                sets.append("pinned = ?")
                params.append(1 if pinned else 0)
            if account_id is not None:
                sets.append("account_id = ?")
                params.append(account_id[1])
            if gemini_metadata is not None:
                sets.append("gemini_metadata_json = ?")
                params.append(json.dumps(gemini_metadata[1]) if gemini_metadata[1] is not None else None)
            params.append(conversation_id)
            self._conn.execute(
                f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?",
                tuple(params),
            )
            self._conn.commit()
            return self.get_conversation(conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_messages(self, conversation_id: str) -> list[MessageRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC",
                (conversation_id,),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def add_message(
        self,
        conversation_id: str,
        *,
        role: str,
        content: str,
        thoughts: str | None = None,
        model: str | None = None,
        account_id: str | None = None,
        status: str = "completed",
        error_message: str | None = None,
    ) -> MessageRecord:
        mid = f"msg_{uuid.uuid4().hex[:16]}"
        now = time.time()
        safe_err = redact_secrets(error_message)[:400] if error_message else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages(
                    id, conversation_id, role, content, thoughts, model,
                    account_id, status, error_message, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (mid, conversation_id, role, content, thoughts, model, account_id, status, safe_err, now),
            )
            self._conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (mid,)).fetchone()
            assert row is not None
            return self._row_to_message(row)

    def update_message(
        self,
        message_id: str,
        *,
        content: str | None = None,
        thoughts: str | None = None,
        model: str | None = None,
        account_id: str | None = None,
        status: str | None = None,
        error_message: str | None = None,
    ) -> MessageRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            if not row:
                return None
            sets: list[str] = []
            params: list[Any] = []
            if content is not None:
                sets.append("content = ?")
                params.append(content)
            if thoughts is not None:
                sets.append("thoughts = ?")
                params.append(thoughts)
            if model is not None:
                sets.append("model = ?")
                params.append(model)
            if account_id is not None:
                sets.append("account_id = ?")
                params.append(account_id)
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if error_message is not None:
                sets.append("error_message = ?")
                params.append(redact_secrets(error_message)[:400])
            if not sets:
                return self._row_to_message(row)
            params.append(message_id)
            self._conn.execute(
                f"UPDATE messages SET {', '.join(sets)} WHERE id = ?", tuple(params)
            )
            self._conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (time.time(), row["conversation_id"]),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
            assert updated is not None
            return self._row_to_message(updated)

    # --- Redacted Request Logs & Metrics ---

    def add_request_log(
        self,
        *,
        request_id: str,
        surface: str,
        api_key_id: str | None = None,
        conversation_id: str | None = None,
        account_id: str | None = None,
        model: str | None = None,
        stream: bool = False,
        status_code: int,
        outcome: str,
        error_code: str | None = None,
        error_summary: str | None = None,
        prompt_chars: int = 0,
        response_chars: int = 0,
        latency_ms: int = 0,
    ) -> None:
        safe_summary = redact_secrets(error_summary)[:400] if error_summary else None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO request_logs(
                    request_id, surface, api_key_id, conversation_id, account_id,
                    model, stream, status_code, outcome, error_code, error_summary,
                    prompt_chars, response_chars, latency_ms, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    surface,
                    api_key_id,
                    conversation_id,
                    account_id,
                    model,
                    1 if stream else 0,
                    status_code,
                    outcome,
                    error_code,
                    safe_summary,
                    prompt_chars,
                    response_chars,
                    latency_ms,
                    time.time(),
                ),
            )
            self._conn.commit()

    def list_request_logs(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM request_logs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                (max(1, min(limit, 500)), max(0, offset)),
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "request_id": r["request_id"],
                    "surface": r["surface"],
                    "api_key_id": r["api_key_id"],
                    "conversation_id": r["conversation_id"],
                    "account_id": r["account_id"],
                    "model": r["model"],
                    "stream": bool(r["stream"]),
                    "status_code": r["status_code"],
                    "outcome": r["outcome"],
                    "error_code": r["error_code"],
                    "error_summary": r["error_summary"],
                    "prompt_chars": r["prompt_chars"],
                    "response_chars": r["response_chars"],
                    "latency_ms": r["latency_ms"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def get_request_metrics(self) -> dict[str, Any]:
        since_24h = time.time() - 86400
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN outcome = 'ok' THEN 1 ELSE 0 END) AS ok_count,
                    SUM(CASE WHEN outcome = 'error' THEN 1 ELSE 0 END) AS error_count,
                    SUM(CASE WHEN outcome = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_count,
                    SUM(CASE WHEN outcome = 'exhausted' THEN 1 ELSE 0 END) AS exhausted_count,
                    AVG(latency_ms) AS avg_latency_ms
                FROM request_logs
                WHERE created_at >= ?
                """,
                (since_24h,),
            ).fetchone()
            return {
                "window_hours": 24,
                "total": int(row["total"] or 0),
                "ok": int(row["ok_count"] or 0),
                "error": int(row["error_count"] or 0),
                "cancelled": int(row["cancelled_count"] or 0),
                "exhausted": int(row["exhausted_count"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1),
            }
