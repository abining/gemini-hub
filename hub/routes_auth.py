"""Admin authentication, session management, CSRF token issuance, and login rate limiting."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from .security import (
    SESSION_COOKIE_NAME,
    AdminSession,
    generate_session_tokens,
    get_client_ip,
    hash_password,
    require_admin_session,
    require_csrf,
    verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["Auth"])


class PasswordPayload(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


class ChangePasswordPayload(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=8, max_length=256)


def _set_session_cookie(response: Response, raw_token: str, request: Request) -> None:
    settings = request.app.state.settings
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


@router.get("/status")
async def auth_status(request: Request):
    """Return whether admin password is initialized and if caller has a valid session."""
    db = request.app.state.db
    initialized = db.get_admin_password_hash() is not None
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    session = None
    if raw_token:
        from .security import hash_token

        session = db.get_admin_session(hash_token(raw_token), now=time.time())
    return {
        "initialized": initialized,
        "authenticated": session is not None,
        "csrf_token": session.csrf_token if session is not None else None,
    }


@router.post("/setup", status_code=status.HTTP_201_CREATED)
async def setup_admin_password(payload: PasswordPayload, request: Request, response: Response):
    """One-time initial admin password setup when no password is configured yet."""
    db = request.app.state.db
    settings = request.app.state.settings
    if db.get_admin_password_hash() is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Admin password is already initialized.",
        )
    try:
        pw_hash = hash_password(payload.password)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    db.set_admin_password_hash(pw_hash)
    raw_token, token_hash, csrf_token = generate_session_tokens()
    ip = get_client_ip(request, settings)
    db.create_admin_session(token_hash, csrf_token, settings.session_ttl_seconds, ip)
    _set_session_cookie(response, raw_token, request)
    return {
        "initialized": True,
        "authenticated": True,
        "csrf_token": csrf_token,
    }


@router.post("/login")
async def login(payload: PasswordPayload, request: Request, response: Response):
    """Authenticate admin password with per-IP rate limiting and issue HttpOnly session cookie."""
    db = request.app.state.db
    settings = request.app.state.settings
    ip = get_client_ip(request, settings)
    now = time.time()

    remaining_lock = db.check_login_lockout(ip, now=now)
    if remaining_lock > 0:
        retry_s = max(1, int(remaining_lock) + 1)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed login attempts. Try again in {retry_s} seconds.",
            headers={"Retry-After": str(retry_s)},
        )

    stored_hash = db.get_admin_password_hash()
    if stored_hash is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Admin password has not been initialized yet.",
        )

    if not verify_password(payload.password, stored_hash):
        fail_count, lock_s = db.record_login_failure(
            ip,
            max_attempts=settings.login_max_attempts,
            window_seconds=settings.login_window_seconds,
            lockout_seconds=settings.login_lockout_seconds,
            now=now,
        )
        if lock_s > 0:
            retry_s = max(1, int(lock_s) + 1)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed login attempts. Locked for {retry_s} seconds.",
                headers={"Retry-After": str(retry_s)},
            )
        remaining = max(0, settings.login_max_attempts - fail_count)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid password ({remaining} attempts remaining before lockout).",
        )

    db.clear_login_failures(ip)
    raw_token, token_hash, csrf_token = generate_session_tokens()
    db.create_admin_session(token_hash, csrf_token, settings.session_ttl_seconds, ip)
    _set_session_cookie(response, raw_token, request)
    return {
        "authenticated": True,
        "csrf_token": csrf_token,
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    session: AdminSession = Depends(require_csrf),
):
    """Invalidate current admin session and clear cookie."""
    request.app.state.db.delete_admin_session(session.token_hash)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/me")
async def session_info(session: AdminSession = Depends(require_admin_session)):
    """Verify current session and return active CSRF token."""
    return {
        "authenticated": True,
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at,
    }


@router.post("/password")
async def change_password(
    payload: ChangePasswordPayload,
    request: Request,
    session: AdminSession = Depends(require_csrf),
):
    """Update admin password after verifying current password, revoking other sessions."""
    db = request.app.state.db
    stored_hash = db.get_admin_password_hash()
    if stored_hash is None or not verify_password(payload.current_password, stored_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Current password is incorrect.")
    try:
        new_hash = hash_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    db.set_admin_password_hash(new_hash)
    db.revoke_other_sessions(keep_token_hash=session.token_hash)
    return {"updated": True}
