"""Same-origin static frontend mounting with strict file allowlist and CSP headers."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse

_DEFAULT_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_DEFAULT_SOURCE_ARCHIVE = (
    Path(__file__).resolve().parent.parent / "source" / "gemini-hub-source.tar.gz"
)

# Explicit allowlist mapping URL paths under `/assets/` to relative paths inside `web/`.
_ALLOWED_ASSETS: dict[str, tuple[str, str]] = {
    "styles.css": ("assets/styles.css", "text/css; charset=utf-8"),
    "favicon.svg": ("assets/favicon.svg", "image/svg+xml"),
    "api.js": ("assets/api.js", "application/javascript; charset=utf-8"),
    "sse.js": ("assets/sse.js", "application/javascript; charset=utf-8"),
    "markdown.js": ("assets/markdown.js", "application/javascript; charset=utf-8"),
    "chat.js": ("assets/chat.js", "application/javascript; charset=utf-8"),
    "admin.js": ("assets/admin.js", "application/javascript; charset=utf-8"),
    "app.js": ("assets/app.js", "application/javascript; charset=utf-8"),
    "vendor/marked.umd.js": (
        "vendor/marked/marked.umd.js",
        "application/javascript; charset=utf-8",
    ),
    "vendor/purify.min.js": (
        "vendor/dompurify/purify.min.js",
        "application/javascript; charset=utf-8",
    ),
}

FRONTEND_CSP = "; ".join(
    [
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self'",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
)


def _security_headers(*, is_html: bool) -> dict[str, str]:
    headers = {
        "Content-Security-Policy": FRONTEND_CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Cache-Control": "no-store" if is_html else "no-cache",
    }
    return headers


def _resolve_safe_file(root: Path, rel_path: str) -> Path:
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Asset not found.") from None
    if not candidate.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Asset not found.")
    return candidate


def mount_frontend(
    app: FastAPI,
    *,
    web_dir: Path | None = None,
    source_archive: Path | None = None,
) -> None:
    """Mount the same-origin Chinese SPA (`/`), `/source` tarball download, and allowlisted `/assets/*`.

    Designed to be called from `hub/main.py` (`create_hub_app`) after API routers are
    registered. Unknown `/api/*`, `/v1/*`, or non-allowlisted paths continue returning 404.
    """
    if getattr(app.state, "_frontend_mounted", False):
        return

    root = (web_dir or _DEFAULT_WEB_DIR).resolve()
    raw_archive_path = source_archive or _DEFAULT_SOURCE_ARCHIVE

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        index_file = _resolve_safe_file(root, "index.html")
        return FileResponse(
            index_file,
            media_type="text/html; charset=utf-8",
            headers=_security_headers(is_html=True),
        )

    @app.get("/source", include_in_schema=False)
    async def download_source_archive() -> FileResponse:
        if raw_archive_path.is_symlink() or not raw_archive_path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Source archive not found.")
        archive_path = raw_archive_path.resolve()
        headers = _security_headers(is_html=False)
        headers["Content-Disposition"] = 'attachment; filename="gemini-hub-source.tar.gz"'
        return FileResponse(
            archive_path,
            media_type="application/gzip",
            headers=headers,
        )

    @app.get("/assets/{asset_path:path}", include_in_schema=False)
    async def serve_asset(asset_path: str) -> FileResponse:
        spec = _ALLOWED_ASSETS.get(asset_path)
        if spec is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Asset not found.")
        rel_path, media_type = spec
        asset_file = _resolve_safe_file(root, rel_path)
        return FileResponse(
            asset_file,
            media_type=media_type,
            headers=_security_headers(is_html=False),
        )

    app.state._frontend_mounted = True
