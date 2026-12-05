"""Pure thin-shell FastAPI router hosting the zero-build `/console` governance UI.

Boundary invariant (AGENTS.md §1.4 & v1.0-M4):
- Imports strictly Python stdlib + `fastapi` (zero `memohub.core`, `memohub.storage`,
  DB drivers, `redis`, `jieba`, or `.repo` access).
- Serves static HTML/CSS/JS/WOFF2 assets from `src/memohub/console/static/` via an
  explicit allowlist and strict security response headers.
- All governance reads/writes occur client-side via pure HTTP `/v1/*` and `/metrics` APIs.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse, Response

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_INDEX_HTML_PATH = _STATIC_DIR / "index.html"

_ALLOWED_ASSETS: dict[str, str] = {
    "console.css": "text/css; charset=utf-8",
    "console.js": "application/javascript; charset=utf-8",
    "fonts/inter-latin-var.woff2": "font/woff2",
    "fonts/jetbrains-mono-latin-var.woff2": "font/woff2",
}

_EMBED_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes"})
_ALLOWED_THEMES: frozenset[str] = frozenset({"dark", "light"})
_DEFAULT_THEME = "light"

_CSP_BASE = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
)
_CSP_NORMAL = f"{_CSP_BASE}frame-ancestors 'none'"
_CSP_EMBED = f"{_CSP_BASE}frame-ancestors 'self'"


def _security_headers(*, embed: bool) -> dict[str, str]:
    """Return strict security headers for `/console` HTML and static asset responses."""
    headers: dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
        "Content-Security-Policy": _CSP_EMBED if embed else _CSP_NORMAL,
    }
    if not embed:
        headers["X-Frame-Options"] = "DENY"
    return headers


def _render_console_html(*, embed: str, theme: str) -> tuple[str, bool]:
    """Render `index.html` with strictly clamped `data-embed` and `data-theme` attributes."""
    is_embed = embed.strip().lower() in _EMBED_TRUTHY
    normalized_theme = theme.strip().lower()
    resolved_theme = normalized_theme if normalized_theme in _ALLOWED_THEMES else _DEFAULT_THEME
    template = _INDEX_HTML_PATH.read_text(encoding="utf-8")
    rendered = template.replace("__MEMOHUB_EMBED__", "1" if is_embed else "0").replace(
        "__MEMOHUB_THEME__", resolved_theme
    )
    return rendered, is_embed


def build_console_router() -> APIRouter:
    """Build the FastAPI APIRouter serving `/console`, `/console/`, and allowlisted assets."""
    router = APIRouter()

    @router.get("/console", include_in_schema=False)
    @router.get("/console/", include_in_schema=False)
    async def console_index(
        embed: str = Query(default="0"),
        theme: str = Query(default=""),
    ) -> HTMLResponse:
        html, is_embed = _render_console_html(embed=embed, theme=theme)
        return HTMLResponse(
            content=html,
            media_type="text/html; charset=utf-8",
            headers=_security_headers(embed=is_embed),
        )

    @router.get("/console/assets/{asset_name:path}", include_in_schema=False)
    async def console_asset(asset_name: str) -> Response:
        media_type = _ALLOWED_ASSETS.get(asset_name)
        if media_type is None:
            raise HTTPException(status_code=404, detail="Console asset not found")
        asset_path = _STATIC_DIR / asset_name
        if not asset_path.is_file():
            raise HTTPException(status_code=404, detail="Console asset not found")
        content = asset_path.read_bytes()
        return Response(
            content=content,
            media_type=media_type,
            headers=_security_headers(embed=False),
        )

    return router
