"""Browser HTML shell, static assets, vendor assets, and favicon routes."""

from __future__ import annotations

import hashlib
import html
import mimetypes
import re
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from local_artifacts.core.constants import AuthMode, ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import escape_script_json
from local_artifacts.server.auth import authenticate_browser_request, issue_csrf_token
from local_artifacts.server.sandbox import parent_csp_header, strict_host_csp_header
from local_artifacts.server.vendor_manifest import load_vendor_manifest

_SERVER_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _SERVER_DIR / "templates"
_STATIC_DIR = _SERVER_DIR / "static"
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

_STATIC_MIME_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".map": "application/json; charset=utf-8",
}

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="7" fill="#2563eb"/>'
    '<path d="M9 11h14v3H9zm0 6h10v3H9z" fill="#ffffff"/>'
    "</svg>"
)

_ASSET_VERSION_SUFFIXES = frozenset({".css", ".js", ".mjs"})


def _compute_static_asset_version() -> str:
    """Compute a deterministic short SHA-256 hash over static CSS/JS files."""
    digest = hashlib.sha256()
    if _STATIC_DIR.is_dir():
        assets = sorted(
            (p for p in _STATIC_DIR.rglob("*") if p.is_file() and p.suffix.lower() in _ASSET_VERSION_SUFFIXES),
            key=lambda p: p.relative_to(_STATIC_DIR).as_posix(),
        )
        for asset in assets:
            rel = asset.relative_to(_STATIC_DIR).as_posix().encode("utf-8")
            digest.update(rel)
            digest.update(b"\0")
            digest.update(asset.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()[:10]


def _stale_heartbeat_ms(heartbeat_interval_sec: float) -> int:
    return max(10000, int(round(heartbeat_interval_sec * 2000 + 5000)))


ASSET_V = _compute_static_asset_version()


def _read_template(name: str) -> str:
    return (_TEMPLATES_DIR / name).read_text(encoding="utf-8")


def _render_template(template_text: str, values: dict[str, str]) -> str:
    """Single-pass token substitution so substituted data can never re-expand tokens."""
    return _TEMPLATE_TOKEN_RE.sub(
        lambda match: values.get(match.group(1), match.group(0)),
        template_text,
    )


def _safe_next_path(raw: str | None) -> str:
    if not raw:
        return "/"
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return "/"
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return "/"
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    return raw


def _resolve_theme_cookie(request: Request) -> str:
    raw = (request.cookies.get("la_theme") or "").strip().lower()
    return "light" if raw == "light" else "dark"


def _security_headers_for_strict_html(public_origin: str) -> dict[str, str]:
    return {
        "Content-Security-Policy": strict_host_csp_header(public_origin),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


def _security_headers_for_viewer_html(public_origin: str, artifact_id: str | None = None) -> dict[str, str]:
    return {
        "Content-Security-Policy": parent_csp_header(public_origin, artifact_id=artifact_id),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


def create_browser_assets_router(deps: BrowserDeps) -> APIRouter:
    """Create routes serving HTML shells, static JS/CSS, vendor JS, and favicon."""
    router = APIRouter()
    config = deps.config
    public_origin = config.public_origin

    def _resolve_browser_user(request: Request) -> str:
        return authenticate_browser_request(request, config, clock=deps.clock)

    @router.api_route("/favicon.ico", methods=["GET", "HEAD"])
    async def favicon() -> Response:
        return Response(
            content=_FAVICON_SVG,
            media_type="image/svg+xml",
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.api_route("/vendor/{filename}", methods=["GET", "HEAD"])
    async def serve_vendor_asset(filename: str) -> Response:
        manifest = load_vendor_manifest()
        asset_path = manifest.get_filename(filename)
        if asset_path is None:
            raise LocalArtifactsError(
                ErrorCode.INVALID_REQUEST,
                "Unknown or disallowed vendor asset.",
                status_code=404,
            )
        return FileResponse(
            path=asset_path,
            media_type="application/javascript; charset=utf-8",
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cross-Origin-Resource-Policy": "cross-origin",
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.api_route("/static/{path:path}", methods=["GET", "HEAD"])
    async def serve_static_asset(path: str) -> Response:
        if not path or "\\" in path or ".." in path.split("/"):
            raise LocalArtifactsError(
                ErrorCode.INVALID_REQUEST,
                "Invalid static path.",
                status_code=404,
            )
        base = _STATIC_DIR.resolve()
        candidate = (base / path).resolve()
        if not candidate.is_relative_to(base) or not candidate.is_file():
            raise LocalArtifactsError(
                ErrorCode.INVALID_REQUEST,
                "Static asset not found.",
                status_code=404,
            )
        media_type = _STATIC_MIME_TYPES.get(candidate.suffix.lower())
        if not media_type:
            guessed, _ = mimetypes.guess_type(candidate.name)
            media_type = guessed or "application/octet-stream"
        return FileResponse(
            path=candidate,
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request, next_url: str = Query(default="/", alias="next")) -> HTMLResponse:
        safe_next = _safe_next_path(next_url)
        tpl = _read_template("login.html")
        rendered = _render_template(
            tpl,
            {
                "NEXT_URL_ATTR": html.escape(safe_next, quote=True),
                "THEME": _resolve_theme_cookie(request),
            },
        )
        return HTMLResponse(rendered, headers=_security_headers_for_strict_html(public_origin))

    @router.get("/", response_class=HTMLResponse)
    async def hub_page(request: Request) -> Response:
        try:
            subject = _resolve_browser_user(request)
        except LocalArtifactsError as exc:
            if config.auth_mode == AuthMode.BEARER_ONLY and exc.code == ErrorCode.UNAUTHORIZED:
                return RedirectResponse(url="/login?next=/", status_code=303)
            raise
        stream_cursor = await deps.changelog.current_cursor()
        csrf_tok = issue_csrf_token(config, subject, clock=deps.clock)
        host_cfg = {
            "mode": "hub",
            "csrfToken": csrf_tok,
            "streamCursor": stream_cursor,
            "staleHeartbeatMs": _stale_heartbeat_ms(config.sse_heartbeat_interval_sec),
        }
        tpl = _read_template("hub.html")
        rendered = _render_template(
            tpl,
            {
                "USER_LABEL": html.escape(subject),
                "HOST_CONFIG_JSON": escape_script_json(host_cfg),
                "THEME": _resolve_theme_cookie(request),
                "ASSET_V": ASSET_V,
            },
        )
        return HTMLResponse(rendered, headers=_security_headers_for_strict_html(public_origin))

    @router.get("/a/{artifact_id}", response_class=HTMLResponse)
    async def artifact_page(request: Request, artifact_id: str) -> Response:
        try:
            subject = _resolve_browser_user(request)
        except LocalArtifactsError as exc:
            if config.auth_mode == AuthMode.BEARER_ONLY and exc.code == ErrorCode.UNAUTHORIZED:
                target = quote(f"/a/{artifact_id}", safe="/")
                return RedirectResponse(url=f"/login?next={target}", status_code=303)
            raise
        full = await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=False,
            include_events=False,
        )
        csrf_tok = issue_csrf_token(config, subject, clock=deps.clock)
        host_cfg = {
            "mode": "viewer",
            "artifactId": artifact_id,
            "csrfToken": csrf_tok,
            "streamCursor": full.stream_cursor,
            "staleHeartbeatMs": _stale_heartbeat_ms(config.sse_heartbeat_interval_sec),
        }
        tpl = _read_template("artifact.html")
        rendered = _render_template(
            tpl,
            {
                "ARTIFACT_TITLE": html.escape(full.artifact.title),
                "HOST_CONFIG_JSON": escape_script_json(host_cfg),
                "THEME": _resolve_theme_cookie(request),
                "ASSET_V": ASSET_V,
            },
        )
        return HTMLResponse(
            rendered,
            headers=_security_headers_for_viewer_html(public_origin, artifact_id=full.artifact.artifact_id),
        )

    return router
