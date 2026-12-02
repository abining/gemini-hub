"""Admin API for accounts CRUD/probe, API keys, dashboard metrics, logs, and settings."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from .crypto import normalize_cookie_input
from .extension_archive import build_extension_zip_bytes, list_extension_files
from .security import PAIRING_TOKEN_TTL_SECONDS, AdminSession, require_admin_session, require_csrf

router = APIRouter(prefix="/api/admin", tags=["Admin"])


class AccountCreatePayload(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    label: str = Field(..., min_length=1, max_length=120)
    cookies: str | None = Field(default=None)
    secure_1psid: str | None = Field(default=None)
    secure_1psidts: str | None = Field(default=None)
    proxy: str | None = Field(default=None, max_length=512)
    impersonate: str | None = Field(default=None, max_length=64)
    enabled: bool = Field(default=True)
    weight: int = Field(default=1, ge=1, le=100)
    max_concurrency: int = Field(default=1, ge=1, le=20)


class AccountUpdatePayload(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    cookies: str | None = Field(default=None)
    secure_1psid: str | None = Field(default=None)
    secure_1psidts: str | None = Field(default=None)
    proxy: str | None = Field(default=None, max_length=512)
    impersonate: str | None = Field(default=None, max_length=64)
    enabled: bool | None = Field(default=None)
    weight: int | None = Field(default=None, ge=1, le=100)
    max_concurrency: int | None = Field(default=None, ge=1, le=20)


class ApiKeyCreatePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    scopes: list[str] | None = Field(default=None)


class RuntimeSettingsUpdatePayload(BaseModel):
    default_model: str | None = Field(default=None, max_length=120)
    cooldown_base_s: float | None = Field(default=None, ge=1.0, le=3600.0)
    cooldown_max_s: float | None = Field(default=None, ge=1.0, le=86400.0)
    cooldown_auth_s: float | None = Field(default=None, ge=10.0, le=86400.0)
    cooldown_quota_s: float | None = Field(default=None, ge=10.0, le=86400.0)
    degrade_after: int | None = Field(default=None, ge=1, le=20)
    max_failover_attempts: int | None = Field(default=None, ge=1, le=10)
    account_timeout_s: float | None = Field(default=None, ge=1.0, le=300.0)
    strict_affinity: bool | None = Field(default=None)


class PairingTokenCreatePayload(BaseModel):
    account_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    label: str | None = Field(default=None, max_length=120)


# --- Accounts ---


@router.get("/accounts")
async def list_accounts(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    scheduler = request.app.state.scheduler
    return {"accounts": scheduler.list_public_accounts()}


@router.post("/accounts", status_code=status.HTTP_201_CREATED)
async def create_account(
    payload: AccountCreatePayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    crypto = request.app.state.crypto
    scheduler = request.app.state.scheduler

    try:
        cookie_header, psid, psidts, fingerprint = normalize_cookie_input(
            cookies=payload.cookies,
            secure_1psid=payload.secure_1psid,
            secure_1psidts=payload.secure_1psidts,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        acc = db.create_account(
            account_id=payload.id,
            label=payload.label,
            cookie_header=cookie_header,
            psid=psid,
            has_psidts=bool(psidts),
            fingerprint=fingerprint,
            crypto=crypto,
            proxy=payload.proxy,
            impersonate=payload.impersonate,
            enabled=payload.enabled,
            weight=payload.weight,
            max_concurrency=payload.max_concurrency,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail=f"Account '{payload.id}' already exists."
        ) from exc

    await scheduler.sync_account(acc.id, credentials_changed=True)
    return {"account": acc.to_public()}


@router.get("/accounts/{account_id}")
async def get_account(
    account_id: str,
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    items = {a["id"]: a for a in request.app.state.scheduler.list_public_accounts()}
    if account_id not in items:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.")
    return {"account": items[account_id]}


@router.patch("/accounts/{account_id}")
async def update_account(
    account_id: str,
    payload: AccountUpdatePayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    crypto = request.app.state.crypto
    scheduler = request.app.state.scheduler

    fields = payload.model_fields_set
    cookie_payload = None
    credentials_changed = False

    if any(f in fields for f in ("cookies", "secure_1psid", "secure_1psidts")):
        try:
            cookie_header, psid, psidts, fingerprint = normalize_cookie_input(
                cookies=payload.cookies,
                secure_1psid=payload.secure_1psid,
                secure_1psidts=payload.secure_1psidts,
            )
            cookie_payload = (cookie_header, psid, bool(psidts), fingerprint)
            credentials_changed = True
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    proxy_arg = (True, payload.proxy) if "proxy" in fields else None
    impersonate_arg = (True, payload.impersonate) if "impersonate" in fields else None
    if proxy_arg is not None or impersonate_arg is not None:
        credentials_changed = True

    updated = db.update_account(
        account_id,
        label=payload.label if "label" in fields else None,
        cookie_payload=cookie_payload,
        crypto=crypto,
        proxy=proxy_arg,
        impersonate=impersonate_arg,
        enabled=payload.enabled if "enabled" in fields else None,
        weight=payload.weight if "weight" in fields else None,
        max_concurrency=payload.max_concurrency if "max_concurrency" in fields else None,
    )
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.")

    await scheduler.sync_account(account_id, credentials_changed=credentials_changed)
    items = {a["id"]: a for a in scheduler.list_public_accounts()}
    return {"account": items[account_id]}


@router.delete("/accounts/{account_id}")
async def delete_account(
    account_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    scheduler = request.app.state.scheduler
    deleted = db.delete_account(account_id)
    if not deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.")
    await scheduler.remove_account(account_id)
    return {"deleted": True, "id": account_id}


@router.post("/accounts/{account_id}/probe")
async def probe_account(
    account_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    scheduler = request.app.state.scheduler
    try:
        updated, result = await scheduler.probe_account(account_id)
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.") from None

    items = {a["id"]: a for a in scheduler.list_public_accounts()}
    return {
        "account": items.get(account_id, updated.to_public()),
        "probe": {
            "healthy": result.healthy,
            "status_label": result.status_label,
            "account_status_code": result.account_status_code,
            "models": result.models,
            "error_kind": result.error_kind.value if result.error_kind else None,
            "error_message": result.error_message,
        },
    }


@router.post("/accounts/{account_id}/cooldown/clear")
async def clear_account_cooldown(
    account_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    scheduler = request.app.state.scheduler
    updated = db.clear_account_cooldown(account_id)
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.")
    await scheduler.sync_account(account_id, credentials_changed=False)
    items = {a["id"]: a for a in scheduler.list_public_accounts()}
    return {"account": items.get(account_id, updated.to_public())}


# --- API Keys ---


@router.get("/keys")
async def list_api_keys(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    keys = [k.to_public() for k in request.app.state.db.list_api_keys()]
    return {"keys": keys}


@router.post("/keys", status_code=status.HTTP_201_CREATED)
async def create_api_key(
    payload: ApiKeyCreatePayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    raw_key, record = request.app.state.db.create_api_key(
        name=payload.name,
        scopes=payload.scopes,
    )
    return {
        "key": raw_key,
        "record": record.to_public(),
    }


@router.post("/keys/{key_id}/revoke")
async def revoke_api_key(
    key_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    record = request.app.state.db.revoke_api_key(key_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="API key not found.")
    return {"record": record.to_public()}


@router.delete("/keys/{key_id}")
async def delete_api_key(
    key_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    record = request.app.state.db.revoke_api_key(key_id)
    if record is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="API key not found.")
    return {"record": record.to_public()}


# --- Dashboard, Logs & Settings ---


@router.get("/dashboard")
async def get_dashboard(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    db = request.app.state.db
    scheduler = request.app.state.scheduler
    return {
        "pool": scheduler.summary(),
        "metrics": db.get_request_metrics(),
        "accounts": scheduler.list_public_accounts(),
        "api_keys": {
            "total": len(db.list_api_keys()),
            "active": sum(1 for k in db.list_api_keys() if k.revoked_at is None),
        },
    }


@router.get("/logs")
async def get_logs(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: AdminSession = Depends(require_admin_session),
):
    logs = request.app.state.db.list_request_logs(limit=limit, offset=offset)
    return {"logs": logs, "limit": limit, "offset": offset}


@router.get("/settings")
async def get_settings(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    settings = request.app.state.settings
    overrides = request.app.state.db.get_runtime_settings()
    effective: dict[str, Any] = {
        "default_model": overrides.get("default_model"),
        "cooldown_base_s": float(overrides.get("cooldown_base_s", settings.cooldown_base_seconds)),
        "cooldown_max_s": float(overrides.get("cooldown_max_s", settings.cooldown_max_seconds)),
        "cooldown_auth_s": float(overrides.get("cooldown_auth_s", settings.cooldown_auth_seconds)),
        "cooldown_quota_s": float(overrides.get("cooldown_quota_s", settings.cooldown_quota_seconds)),
        "degrade_after": int(overrides.get("degrade_after", settings.degrade_after)),
        "max_failover_attempts": int(overrides.get("max_failover_attempts", settings.max_failover_attempts)),
        "account_timeout_s": float(overrides.get("account_timeout_s", settings.account_timeout_seconds)),
        "strict_affinity": bool(overrides.get("strict_affinity", settings.strict_affinity)),
    }
    return {"settings": effective}


@router.patch("/settings")
async def update_settings(
    payload: RuntimeSettingsUpdatePayload,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    updates = {k: getattr(payload, k) for k in payload.model_fields_set}
    request.app.state.db.update_runtime_settings(updates)
    return await get_settings(request, _)


# --- Browser Extension Download & Pairing Tokens ---


@router.get("/extension/download")
async def download_extension_zip(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    ext_dir = request.app.state.extension_dir
    try:
        zip_bytes = build_extension_zip_bytes(ext_dir)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Extension package not found.") from None
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="gemini-hub-extension.zip"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )


@router.get("/extension/files")
async def list_extension_package_files(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    ext_dir = request.app.state.extension_dir
    try:
        files = list_extension_files(ext_dir)
    except (FileNotFoundError, ValueError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Extension package not found.") from None
    return {"files": files}


@router.get("/extension/pairing-tokens")
async def list_pairing_tokens(
    request: Request,
    _: AdminSession = Depends(require_admin_session),
):
    tokens = [t.to_public() for t in request.app.state.db.list_active_pairing_tokens()]
    return {"tokens": tokens}


@router.post("/extension/pairing-tokens", status_code=status.HTTP_201_CREATED)
async def create_pairing_token(
    payload: PairingTokenCreatePayload,
    request: Request,
    response: Response,
    _: AdminSession = Depends(require_csrf),
):
    db = request.app.state.db
    try:
        raw_token, record = db.create_pairing_token(
            account_id=payload.account_id,
            label="" if payload.account_id else (payload.label or ""),
            ttl_seconds=PAIRING_TOKEN_TTL_SECONDS,
        )
    except KeyError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Account not found.") from None
    response.headers["Cache-Control"] = "no-store"
    return {
        "pairing_token": raw_token,
        "ttl_seconds": PAIRING_TOKEN_TTL_SECONDS,
        "token": record.to_public(),
    }


@router.delete("/extension/pairing-tokens/{token_id}")
async def revoke_pairing_token(
    token_id: str,
    request: Request,
    _: AdminSession = Depends(require_csrf),
):
    revoked = request.app.state.db.revoke_pairing_token(token_id)
    if not revoked:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Pairing token not found.")
    return {"revoked": True, "id": token_id}
