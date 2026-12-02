"""Operational health, readiness, and service info endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status

from . import __version__

router = APIRouter(tags=["Health"])


@router.get("/health")
async def health_check(request: Request, response: Response):
    """Liveness and management availability check (200 even in empty-pool mode)."""
    db = request.app.state.db
    scheduler = request.app.state.scheduler
    db_ok = False
    try:
        db_ok = db.ping()
    except Exception:
        db_ok = False

    pool_summary = scheduler.summary()
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "error",
            "ready": False,
            "db": "error",
            "pool": pool_summary,
        }

    return {
        "status": "ok",
        "ready": pool_summary["ready"],
        "db": "ok",
        "pool": pool_summary,
    }


@router.get("/ready")
async def readiness_check(request: Request, response: Response):
    """Traffic readiness check (503 when pool is empty or no healthy accounts exist)."""
    db = request.app.state.db
    scheduler = request.app.state.scheduler
    try:
        db_ok = db.ping()
    except Exception:
        db_ok = False

    pool_summary = scheduler.summary()
    if not db_ok or not pool_summary["ready"]:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "ready": False,
            "reason": "database_unavailable" if not db_ok else pool_summary["reason"],
            "pool": pool_summary,
        }

    return {
        "ready": True,
        "reason": "ready",
        "pool": pool_summary,
    }


@router.get("/api/info")
async def service_info():
    """Public non-sensitive service metadata and capability boundaries."""
    return {
        "name": "Gemini Hub",
        "version": __version__,
        "capabilities": {
            "streaming": True,
            "attachments": False,
            "image_generation": False,
        },
        "notices": "THIRD_PARTY_NOTICES.md",
        "license": "AGPL-3.0 (includes MIT components from Nativu5/Gemini-FastAPI)",
    }
