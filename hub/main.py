"""FastAPI application factory for Gemini Hub."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.server.middleware import RequestBodyLimitMiddleware, error_response
from app.services.lmdb import LMDBConversationStore
from app.utils import g_config

from . import __version__
from .chat_service import ChatService
from .config import HubSettings
from .crypto import MasterKeyManager
from .db import HubDatabase
from .frontend import mount_frontend
from .provider import ProviderFactory, RealProviderFactory
from .redaction import configure_logging, redact_secrets
from .routes_admin import router as admin_router
from .routes_auth import router as auth_router
from .routes_chats import router as chats_router
from .routes_extension import router as extension_router
from .routes_health import router as health_router
from .routes_openai import router as openai_router
from .scheduler import AccountPoolScheduler
from .security import hash_password


def _bootstrap_admin_password(db: HubDatabase, settings: HubSettings) -> None:
    existing = db.get_admin_password_hash()
    if settings.admin_password_hash and (existing is None or settings.admin_password_sync):
        db.set_admin_password_hash(settings.admin_password_hash.strip())
        return
    if settings.admin_password and (existing is None or settings.admin_password_sync):
        db.set_admin_password_hash(hash_password(settings.admin_password))


def _hub_error_response(path: str, status_code: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    safe_msg = redact_secrets(message)
    if path.startswith("/v1/"):
        resp = error_response(path, status_code, safe_msg)
    else:
        resp = JSONResponse(
            status_code=status_code,
            content={"error": {"code": status_code, "message": safe_msg}},
        )
    if headers:
        resp.headers.update(headers)
    return resp


def _safe_validation_message(exc: RequestValidationError) -> str:
    """Format validation errors with location/type/message only, never echoing raw input or body."""
    errors = exc.errors()
    if not errors:
        return "Invalid request."
    parts: list[str] = []
    for err in errors:
        loc = ".".join(str(part) for part in err.get("loc", ())) or "request"
        err_type = str(err.get("type", "validation_error"))
        msg = redact_secrets(str(err.get("msg", "Invalid value")))
        parts.append(f"{loc} [{err_type}]: {msg}")
    return f"Invalid request: {'; '.join(parts)}"


def _register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        return _hub_error_response(
            request.url.path, exc.status_code, str(exc.detail), dict(exc.headers or {})
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        return _hub_error_response(request.url.path, 400, _safe_validation_message(exc))

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception):
        logger.error(f"Unhandled error on {request.url.path}: {redact_secrets(str(exc))}")
        return _hub_error_response(request.url.path, 500, "Internal server error.")


def create_hub_app(
    settings: HubSettings | None = None,
    *,
    provider_factory: ProviderFactory | None = None,
    configure_logs: bool = False,
    extension_dir: Path | None = None,
) -> FastAPI:
    """Create the Gemini Hub FastAPI application.

    Production callers must not pass a custom `provider_factory`; by default,
    `RealProviderFactory` (backed by gemini-webapi==2.1.1) is always used.
    """
    cfg = settings or HubSettings()
    cfg.prepare_directories()
    if configure_logs:
        configure_logging(cfg.log_level)

    g_config.storage.path = str(cfg.resolved_lmdb_path)
    g_config.storage.media_path = str(cfg.resolved_media_path)
    import app.server.media as upstream_media

    upstream_media.MEDIA_STORE_DIR = cfg.resolved_media_path

    crypto = MasterKeyManager.from_settings(cfg)
    db = HubDatabase(cfg.resolved_db_path)
    _bootstrap_admin_password(db, cfg)

    # Never fall back to a fake provider or guest mode in production.
    factory: ProviderFactory = provider_factory if provider_factory is not None else RealProviderFactory(cfg)
    scheduler = AccountPoolScheduler(
        db=db,
        crypto=crypto,
        settings=cfg,
        provider_factory=factory,
    )
    lmdb_store = LMDBConversationStore.open_isolated(
        db_path=str(cfg.resolved_lmdb_path),
        max_db_size=cfg.lmdb_max_size,
    )
    lmdb_store.prune_stale_indexes()
    chat_service = ChatService(
        db=db,
        scheduler=scheduler,
        lmdb_store=lmdb_store,
        settings=cfg,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            await scheduler.close()
            lmdb_store.close()
            db.close()

    app = FastAPI(
        title="Gemini Hub",
        description="Self-hosted multi-account Gemini APP gateway and Chinese chat API",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.crypto = crypto
    app.state.db = db
    app.state.scheduler = scheduler
    app.state.lmdb_store = lmdb_store
    app.state.chat_service = chat_service
    app.state.provider_factory = factory
    app.state.extension_dir = (
        extension_dir or (Path(__file__).resolve().parent.parent / "extension")
    ).resolve()

    app.add_middleware(RequestBodyLimitMiddleware, max_body_bytes=cfg.max_request_body_bytes)
    _register_exception_handlers(app)

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(extension_router)
    app.include_router(chats_router)
    app.include_router(openai_router)

    mount_frontend(app)

    return app
