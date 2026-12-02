"""Dedicated pairing-bearer cookie import route for the MV3 browser extension."""

from __future__ import annotations

import json
import re

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from loguru import logger

from .crypto import normalize_extension_cookies
from .db import PairingTokenError
from .security import extract_bearer_token

router = APIRouter(prefix="/api/extension", tags=["Extension"])

_EXTENSION_ORIGIN_RE = re.compile(r"^chrome-extension://[a-p]{32}$")


def _extension_cors_headers(request: Request) -> dict[str, str]:
    """Allow CORS preflight/response ONLY for Chromium extension origins without credentials."""
    origin = request.headers.get("origin", "").strip()
    if origin and _EXTENSION_ORIGIN_RE.match(origin):
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
        }
    return {}


@router.options("/import", include_in_schema=False)
async def extension_import_preflight(request: Request) -> Response:
    cors = _extension_cors_headers(request)
    if not cors:
        return Response(status_code=status.HTTP_403_FORBIDDEN)
    headers = {
        **cors,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
        "Access-Control-Max-Age": "600",
    }
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)


@router.post("/import")
async def import_extension_cookies(request: Request):
    """Import allowlisted Gemini cookies authenticated solely by a one-use pairing bearer token."""
    cors = _extension_cors_headers(request)
    db = request.app.state.db
    crypto = request.app.state.crypto
    scheduler = request.app.state.scheduler

    # Accept ONLY pairing bearer tokens; ignore admin session cookies and ordinary API keys.
    raw_token = extract_bearer_token(request)
    if not raw_token or db.verify_pairing_token_active(raw_token) is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or already used pairing token.",
            headers=cors,
        )

    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid import payload.",
            headers=cors,
        ) from None

    if not isinstance(payload, dict) or not set(payload.keys()).issubset({"cookies", "label"}):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid import payload.",
            headers=cors,
        )

    raw_label = payload.get("label")
    if raw_label is not None and (not isinstance(raw_label, str) or len(raw_label) > 120):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Invalid account label.",
            headers=cors,
        )

    try:
        cookie_header, psid, psidts, fingerprint = normalize_extension_cookies(payload.get("cookies"))
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
            headers=cors,
        ) from None

    try:
        account, mode = db.redeem_pairing_token_and_upsert_account(
            raw_token=raw_token,
            cookie_header=cookie_header,
            psid=psid,
            has_psidts=bool(psidts),
            fingerprint=fingerprint,
            crypto=crypto,
            label=raw_label,
        )
    except PairingTokenError:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or already used pairing token.",
            headers=cors,
        ) from None

    # Refresh runtime scheduler strictly after DB commit.
    await scheduler.sync_account(account.id, credentials_changed=True)
    logger.info(
        f"Extension cookie import completed: account={account.id}, mode={mode}, psidts={'yes' if psidts else 'no'}"
    )

    notice = (
        "已保存 Cookie（仅表示已保存，尚未验证有效性）。请到管理后台「账号池管理」点击「探测」，确认可用后手动启用账号。"
        if mode == "created_disabled"
        else "已刷新账号 Cookie 并保留原有配置（仅表示已保存，尚未验证有效性）。请到管理后台执行「探测」确认登录态。"
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        headers={**cors, "Cache-Control": "no-store"},
        content={
            "imported": True,
            "mode": mode,
            "account": {
                "id": account.id,
                "label": account.label,
                "enabled": account.enabled,
                "status": account.status,
            },
            "notice": notice,
        },
    )
