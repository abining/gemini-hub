"""Provider abstraction wrapping upstream gemini-webapi (via app.services.client)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from gemini_webapi.constants import AccountStatus
from gemini_webapi.exceptions import (
    APIError,
    AuthError,
    GeminiError,
    ModelInvalidError,
    TemporarilyBlockedError,
    TimeoutError as GeminiTimeoutError,
    UsageLimitExceededError,
)
from gemini_webapi.types import ModelOutput

from app.services.client import GeminiClientWrapper

from .config import HubSettings
from .redaction import redact_secrets


class ErrorKind(StrEnum):
    AUTH = "auth"
    QUOTA_EXHAUSTED = "quota_exhausted"
    RATE_LIMITED = "rate_limited"
    MODEL_INVALID = "model_invalid"
    TRANSIENT = "transient"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class ProbeResult:
    healthy: bool
    status_label: str
    account_status_code: int | None = None
    models: list[str] = field(default_factory=list)
    usage_info: dict[str, Any] = field(default_factory=dict)
    error_kind: ErrorKind | None = None
    error_message: str | None = None


class ProviderChatSession(Protocol):
    metadata: list[str | None]

    async def send_message(
        self,
        prompt: str,
        files: list[Any] | None = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        **kwargs: Any,
    ) -> ModelOutput: ...

    def send_message_stream(
        self,
        prompt: str,
        files: list[Any] | None = None,
        temporary: bool = False,
        extended_thinking: bool = False,
        **kwargs: Any,
    ) -> AsyncGenerator[ModelOutput, None]: ...


class ProviderClient(Protocol):
    account_id: str

    async def init(self) -> None: ...

    async def close(self) -> None: ...

    def is_running(self) -> bool: ...

    def list_models(self) -> list[str]: ...

    def supports_model(self, model: str) -> bool: ...

    def account_status_code(self) -> int | None: ...

    def usage_info(self) -> dict[str, Any]: ...

    async def probe(self) -> ProbeResult: ...

    def start_chat(
        self,
        metadata: list[str | None] | None = None,
        model: str | None = None,
    ) -> ProviderChatSession: ...


class ProviderFactory(Protocol):
    def create(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
    ) -> ProviderClient: ...


def map_account_status(status: AccountStatus | int | None) -> tuple[bool, str, ErrorKind | None]:
    """Map upstream AccountStatus to (healthy, status_label, error_kind)."""
    if status is None:
        return False, "error", ErrorKind.TRANSIENT
    code = int(status)
    if code == int(AccountStatus.AVAILABLE):
        return True, "healthy", None
    if code in (
        int(AccountStatus.UNAUTHENTICATED),
        int(AccountStatus.ACCOUNT_REJECTED),
        int(AccountStatus.ACCOUNT_UNTRUSTED),
        int(AccountStatus.TOS_PENDING),
        int(AccountStatus.TOS_OUT_OF_DATE),
        int(AccountStatus.ACCOUNT_REJECTED_BY_GUARDIAN),
    ):
        return False, "auth_error", ErrorKind.AUTH
    if code == int(AccountStatus.ACCESS_TEMPORARILY_UNAVAILABLE):
        return False, "blocked", ErrorKind.RATE_LIMITED
    return False, "error", ErrorKind.TRANSIENT


def classify_exception(exc: BaseException) -> tuple[ErrorKind, str]:
    """Classify an upstream/provider exception and scrub any sensitive values."""
    if isinstance(exc, asyncio.CancelledError):
        return ErrorKind.CANCELLED, "Request cancelled."
    if isinstance(exc, AuthError):
        return ErrorKind.AUTH, redact_secrets(str(exc)) or "Authentication rejected by Gemini."
    if isinstance(exc, UsageLimitExceededError):
        return ErrorKind.QUOTA_EXHAUSTED, redact_secrets(str(exc)) or "Account model quota exhausted."
    if isinstance(exc, TemporarilyBlockedError):
        return ErrorKind.RATE_LIMITED, redact_secrets(str(exc)) or "Account temporarily rate-limited."
    if isinstance(exc, ModelInvalidError):
        return ErrorKind.MODEL_INVALID, redact_secrets(str(exc)) or "Requested model or session invalid."
    if isinstance(exc, (GeminiTimeoutError, TimeoutError, asyncio.TimeoutError)):
        return ErrorKind.TRANSIENT, redact_secrets(str(exc)) or "Upstream Gemini request timed out."
    if isinstance(exc, (APIError, GeminiError)):
        msg = redact_secrets(str(exc))
        lowered = msg.lower()
        if "unauthenticated" in lowered or "cookie" in lowered or "401" in lowered or "403" in lowered:
            return ErrorKind.AUTH, msg or "Authentication error from Gemini."
        if "429" in lowered or "temporarily blocked" in lowered:
            return ErrorKind.RATE_LIMITED, msg or "Rate limited by Gemini."
        return ErrorKind.TRANSIENT, msg or "Gemini upstream error."
    msg = redact_secrets(str(exc)) or type(exc).__name__
    return ErrorKind.TRANSIENT, msg


class WebApiProviderClient:
    """Production provider client backed by app.services.client.GeminiClientWrapper (gemini-webapi==2.1.1)."""

    def __init__(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
        settings: HubSettings,
    ) -> None:
        if not cookies or "__Secure-1PSID" not in cookies:
            raise ValueError("Authenticated cookies containing __Secure-1PSID are required.")
        self.account_id = account_id
        self._settings = settings
        self._client = GeminiClientWrapper(
            client_id=account_id,
            cookies=cookies,
            proxy=proxy,
            impersonate=impersonate,
        )

    async def init(self) -> None:
        async with asyncio.timeout(self._settings.account_timeout_seconds):
            await self._client.init()
        healthy, label, err_kind = map_account_status(self._client.account_status)
        if not healthy:
            status_code = int(self._client.account_status)
            desc = getattr(self._client.account_status, "description", label)
            await self.close()
            if err_kind == ErrorKind.RATE_LIMITED:
                raise TemporarilyBlockedError(
                    f"Account status {status_code}: {desc}"
                )
            raise AuthError(f"Account status {status_code}: {desc}")

    async def close(self) -> None:
        try:
            await self._client.close()
        except Exception:
            pass

    def is_running(self) -> bool:
        return bool(self._client.running() and self._client.account_status == AccountStatus.AVAILABLE)

    def list_models(self) -> list[str]:
        discovered = self._client.list_models() or []
        return [m.model_name for m in discovered if getattr(m, "is_available", True)]

    def supports_model(self, model: str) -> bool:
        discovered = self.list_models()
        if not discovered:
            return True
        try:
            resolved = self._client.resolve_model(model)
            return bool(getattr(resolved, "is_available", True))
        except ValueError:
            return False

    def account_status_code(self) -> int | None:
        status = getattr(self._client, "account_status", None)
        return int(status) if status is not None else None

    def usage_info(self) -> dict[str, Any]:
        info = getattr(self._client, "usage_info", None)
        return dict(info) if isinstance(info, dict) else {}

    async def probe(self) -> ProbeResult:
        """Initialize/verify account session and discover models without generating chat messages."""
        try:
            await self.close()
            async with asyncio.timeout(self._settings.account_timeout_seconds):
                await self._client.init()
            status_code = self.account_status_code()
            healthy, label, err_kind = map_account_status(self._client.account_status)
            models = self.list_models()
            usage = self.usage_info()
            if not healthy:
                desc = getattr(self._client.account_status, "description", label)
                await self.close()
                return ProbeResult(
                    healthy=False,
                    status_label=label,
                    account_status_code=status_code,
                    models=models,
                    usage_info=usage,
                    error_kind=err_kind,
                    error_message=redact_secrets(f"Account status {status_code}: {desc}"),
                )
            return ProbeResult(
                healthy=True,
                status_label="healthy",
                account_status_code=status_code,
                models=models,
                usage_info=usage,
            )
        except Exception as exc:
            kind, message = classify_exception(exc)
            status_label = {
                ErrorKind.AUTH: "auth_error",
                ErrorKind.QUOTA_EXHAUSTED: "quota_exhausted",
                ErrorKind.RATE_LIMITED: "blocked",
            }.get(kind, "error")
            await self.close()
            return ProbeResult(
                healthy=False,
                status_label=status_label,
                account_status_code=self.account_status_code(),
                models=[],
                usage_info={},
                error_kind=kind,
                error_message=message,
            )

    def start_chat(
        self,
        metadata: list[str | None] | None = None,
        model: str | None = None,
    ) -> ProviderChatSession:
        if not self._client.running():
            raise AuthError("Provider client is not initialized.")
        resolved_model: Any = model
        if model:
            try:
                resolved_model = self._client.resolve_model(model)
            except ValueError as exc:
                raise ModelInvalidError(str(exc)) from exc
        # Always normal history mode; never auto-delete Google history or switch to guest.
        return self._client.start_chat(metadata=metadata, model=resolved_model)


class RealProviderFactory:
    """Default production factory creating real WebApiProviderClient instances."""

    def __init__(self, settings: HubSettings) -> None:
        self._settings = settings

    def create(
        self,
        *,
        account_id: str,
        cookies: str,
        proxy: str | None,
        impersonate: str | None,
    ) -> WebApiProviderClient:
        return WebApiProviderClient(
            account_id=account_id,
            cookies=cookies,
            proxy=proxy,
            impersonate=impersonate,
            settings=self._settings,
        )
