"""Same-origin static frontend mounting with strict file allowlist and CSP headers."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
import re
import threading

from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import FileResponse

_DEFAULT_WEB_DIR = Path(__file__).resolve().parent.parent / "web"
_DEFAULT_SOURCE_ARCHIVE = (
    Path(__file__).resolve().parent.parent / "source" / "gemini-hub-source.tar.gz"
)
_ASSET_VERSION_RE = re.compile(r"^[0-9a-f]{12}$")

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


@dataclass(frozen=True, slots=True)
class _FrontendBundle:
    signature: tuple[tuple[str, int, int], ...]
    version: str
    index_html: str


def _security_headers(
    *,
    is_html: bool,
    cache_control: str | None = None,
) -> dict[str, str]:
    effective_cache = cache_control or "no-store"
    headers = {
        "Content-Security-Policy": FRONTEND_CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Cache-Control": effective_cache,
    }
    if "no-store" in effective_cache:
        headers["CDN-Cache-Control"] = "no-store"
    return headers


def _no_store_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "CDN-Cache-Control": "no-store",
    }


def _resolve_safe_file(root: Path, rel_path: str) -> Path:
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Asset not found.") from None
    if not candidate.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Asset not found.")
    return candidate


def _build_frontend_bundle(root: Path, cached: _FrontendBundle | None) -> _FrontendBundle:
    """Compute a content-hashed asset version and rewrite `index.html` asset URLs atomically."""
    index_file = _resolve_safe_file(root, "index.html")
    idx_stat = index_file.stat()
    signature: list[tuple[str, int, int]] = [
        ("index.html", idx_stat.st_mtime_ns, idx_stat.st_size),
    ]
    resolved_assets: list[tuple[str, Path | None]] = []
    for asset_key, (rel_path, _media_type) in sorted(_ALLOWED_ASSETS.items()):
        try:
            asset_file = _resolve_safe_file(root, rel_path)
            st = asset_file.stat()
            signature.append((asset_key, st.st_mtime_ns, st.st_size))
            resolved_assets.append((asset_key, asset_file))
        except HTTPException:
            signature.append((asset_key, -1, -1))
            resolved_assets.append((asset_key, None))

    sig_tuple = tuple(signature)
    if cached is not None and cached.signature == sig_tuple:
        return cached

    hasher = hashlib.sha256()
    index_bytes = index_file.read_bytes()
    hasher.update(b"index.html\0" + index_bytes + b"\0")
    for asset_key, asset_file in resolved_assets:
        if asset_file is None:
            hasher.update(asset_key.encode("utf-8") + b"\0MISSING\0")
        else:
            hasher.update(asset_key.encode("utf-8") + b"\0" + asset_file.read_bytes() + b"\0")
    version = hasher.hexdigest()[:12]

    rendered_html = index_bytes.decode("utf-8")
    for asset_key in _ALLOWED_ASSETS:
        rendered_html = rendered_html.replace(
            f'href="/assets/{asset_key}"',
            f'href="/assets/v/{version}/{asset_key}"',
        ).replace(
            f'src="/assets/{asset_key}"',
            f'src="/assets/v/{version}/{asset_key}"',
        )

    return _FrontendBundle(signature=sig_tuple, version=version, index_html=rendered_html)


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
    bundle_lock = threading.Lock()
    cached_bundle: _FrontendBundle | None = None

    def _get_bundle() -> _FrontendBundle:
        nonlocal cached_bundle
        with bundle_lock:
            cached_bundle = _build_frontend_bundle(root, cached_bundle)
            return cached_bundle

    @app.get("/", include_in_schema=False)
    async def serve_index() -> Response:
        bundle = _get_bundle()
        return Response(
            content=bundle.index_html,
            media_type="text/html; charset=utf-8",
            headers=_security_headers(is_html=True, cache_control="no-store"),
        )

    @app.get("/source", include_in_schema=False)
    async def download_source_archive() -> FileResponse:
        if raw_archive_path.is_symlink() or not raw_archive_path.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Source archive not found.")
        archive_path = raw_archive_path.resolve()
        headers = _security_headers(is_html=False, cache_control="no-store")
        headers["Content-Disposition"] = 'attachment; filename="gemini-hub-source.tar.gz"'
        return FileResponse(
            archive_path,
            media_type="application/gzip",
            headers=headers,
        )

    @app.get("/assets/v/{asset_version}/{asset_path:path}", include_in_schema=False)
    async def serve_versioned_asset(asset_version: str, asset_path: str) -> FileResponse:
        if not _ASSET_VERSION_RE.fullmatch(asset_version):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail="Asset not found.",
                headers=_no_store_headers(),
            )
        bundle = _get_bundle()
        if not hmac.compare_digest(asset_version, bundle.version):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail="Asset not found.",
                headers=_no_store_headers(),
            )
        spec = _ALLOWED_ASSETS.get(asset_path)
        if spec is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail="Asset not found.",
                headers=_no_store_headers(),
            )
        rel_path, media_type = spec
        asset_file = _resolve_safe_file(root, rel_path)
        return FileResponse(
            asset_file,
            media_type=media_type,
            headers=_security_headers(
                is_html=False,
                cache_control="public, max-age=31536000, immutable",
            ),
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
            headers=_security_headers(is_html=False, cache_control="no-store"),
        )

    app.state._frontend_mounted = True
