"""Hub runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class HubSettings(BaseSettings):
    """Configuration for the Gemini Hub gateway and management layer."""

    model_config = SettingsConfigDict(
        env_prefix="HUB_",
        case_sensitive=False,
        extra="ignore",
    )

    env: str = Field(default="development")
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=18620, ge=1, le=65535)

    data_dir: Path = Field(default=Path("data"))
    db_path: Path | None = Field(default=None)
    lmdb_path: Path | None = Field(default=None)
    media_path: Path | None = Field(default=None)
    cookie_cache_dir: Path | None = Field(default=None)

    master_key: str | None = Field(default=None)
    master_key_file: Path | None = Field(default=None)
    require_master_key: bool = Field(default=False)

    admin_password: str | None = Field(default=None)
    admin_password_hash: str | None = Field(default=None)
    admin_password_sync: bool = Field(default=False)

    cookie_secure: bool = Field(default=False)
    trust_proxy: bool = Field(default=False)
    session_ttl_seconds: int = Field(default=7 * 24 * 60 * 60, ge=60)

    login_max_attempts: int = Field(default=5, ge=1)
    login_window_seconds: int = Field(default=300, ge=10)
    login_lockout_seconds: int = Field(default=300, ge=10)

    account_timeout_seconds: float = Field(default=45.0, ge=1.0)
    stream_timeout_seconds: float = Field(default=450.0, ge=5.0)
    max_failover_attempts: int = Field(default=3, ge=1)
    cooldown_base_seconds: float = Field(default=15.0, ge=1.0)
    cooldown_max_seconds: float = Field(default=300.0, ge=1.0)
    cooldown_auth_seconds: float = Field(default=1800.0, ge=1.0)
    cooldown_quota_seconds: float = Field(default=600.0, ge=1.0)
    degrade_after: int = Field(default=3, ge=1)
    strict_affinity: bool = Field(default=True)

    max_request_body_bytes: int = Field(default=16 * 1024 * 1024, ge=0)
    log_level: str = Field(default="INFO")
    lmdb_max_size: int = Field(default=256 * 1024 * 1024, ge=1024 * 1024)

    @property
    def resolved_db_path(self) -> Path:
        return self.db_path or (self.data_dir / "hub.db")

    @property
    def resolved_lmdb_path(self) -> Path:
        return self.lmdb_path or (self.data_dir / "lmdb")

    @property
    def resolved_media_path(self) -> Path:
        return self.media_path or (self.data_dir / "media")

    @property
    def resolved_cookie_cache_dir(self) -> Path:
        return self.cookie_cache_dir or (self.data_dir / "cookies")

    @property
    def resolved_master_key_file(self) -> Path:
        return self.master_key_file or (self.data_dir / "master.key")

    def prepare_directories(self) -> None:
        """Ensure runtime storage directories exist with safe permissions."""
        for directory in (
            self.data_dir,
            self.resolved_db_path.parent,
            self.resolved_lmdb_path.parent,
            self.resolved_media_path,
            self.resolved_cookie_cache_dir,
            self.resolved_master_key_file.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.resolved_cookie_cache_dir, 0o700)
        except OSError:
            pass
        os.environ["GEMINI_COOKIE_PATH"] = str(self.resolved_cookie_cache_dir)
