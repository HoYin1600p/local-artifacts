"""Browser-facing HTML, static/vendor, state/event mutation, and SSE routes."""

from __future__ import annotations

import asyncio
import html
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlsplit

from fastapi import APIRouter, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from local_artifacts.core.config import is_loopback_host, origin_of
from local_artifacts.core.constants import (
    MAX_PAYLOAD_BYTES,
    AuthMode,
    ErrorCode,
    LifecycleStatus,
)
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BrowserArchiveRequest,
    BrowserEventCreateRequest,
    BrowserRetryDeliveryRequest,
    BrowserStatePatchRequest,
    BrowserStatePutRequest,
    ChangeLogEntry,
)
from local_artifacts.core.protocol import (
    SSE_BRIDGE_PRESENCE,
    SSE_HEARTBEAT,
    SSE_STREAM_RESET,
)
from local_artifacts.core.security import (
    constant_time_equals,
    escape_script_json,
    generate_nonce,
)
from local_artifacts.server.auth import (
    BROWSER_SESSION_COOKIE_NAME,
    BROWSER_SESSION_SUBJECT,
    SlidingWindowRateLimiter,
    authenticate_browser_request,
    issue_browser_session_cookie,
    issue_csrf_token,
    verify_browser_csrf,
)
from local_artifacts.server.sandbox import (
    assemble_srcdoc,
    load_vendor_manifest,
    parent_csp_header,
)

_SERVER_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _SERVER_DIR / "templates"
_STATIC_DIR = _SERVER_DIR / "static"
_SESSION_TTL_SEC = 86_400 * 7
_SSE_CATCHUP_PAGE_SIZE = 200
_SSE_CATCHUP_MAX_ENTRIES = 5_000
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


def _format_sse(event_name: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


def _is_cookie_secure(public_origin: str) -> bool:
    parsed = urlparse(public_origin)
    if parsed.scheme.lower() == "https":
        return True
    host = (parsed.hostname or "").lower()
    return not is_loopback_host(host)


def _normalize_origin_header(raw_origin: str) -> str | None:
    if not raw_origin:
        return None
    try:
        return origin_of(raw_origin.strip())
    except ValueError:
        return None


def _is_json_content_type(request: Request) -> bool:
    raw = request.headers.get("content-type", "")
    media_type = raw.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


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


def _parse_last_event_id(request: Request) -> int:
    raw = (request.headers.get("last-event-id") or "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _security_headers_for_html(public_origin: str) -> dict[str, str]:
    return {
        "Content-Security-Policy": parent_csp_header(public_origin),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


def _enrich_summary(summary: Any, bridges: Any) -> dict[str, Any]:
    data = summary.model_dump(mode="json")
    client_id = data.get("origin_client_id") or ""
    data["bridge_online"] = bool(client_id and bridges.is_client_online(client_id))
    return data


def _subscribe_pubsub(pubsub: Any, artifact_id: str | None) -> asyncio.Queue[ChangeLogEntry]:
    try:
        return pubsub.subscribe_queue(artifact_id=artifact_id)
    except TypeError:
        return pubsub.subscribe_queue()


def _format_presence_payload(
    *,
    bridges: Any,
    stream_cursor: int,
    entry_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connected_clients = list(bridges.connected_clients())
    out: dict[str, Any] = {
        "online": len(connected_clients) > 0,
        "connected_clients": connected_clients,
        "stream_cursor": stream_cursor,
    }
    if isinstance(entry_payload, dict):
        client_id = entry_payload.get("client_id")
        if client_id is not None:
            out["client_id"] = str(client_id)
        if "online" in entry_payload:
            out["online"] = bool(entry_payload["online"])
    return out


def create_browser_router(deps: BrowserDeps) -> APIRouter:
    """Create the browser/UI/SSE FastAPI router wired to WP-1's ``BrowserDeps``."""
    router = APIRouter()
    config = deps.config
    public_origin = config.public_origin
    wake_rate_limiter = deps.rate_limiter or SlidingWindowRateLimiter(
        config.wake_rate_limit_per_min,
        clock=deps.clock,
    )
    login_rate_limiter = SlidingWindowRateLimiter(
        max_events=10,
        window_ms=60_000,
        clock=deps.clock,
    )

    def _resolve_browser_user(request: Request) -> str:
        return authenticate_browser_request(request, config, clock=deps.clock)

    def _verify_same_origin(request: Request) -> None:
        raw_origin = request.headers.get("origin", "")
        norm_origin = _normalize_origin_header(raw_origin)
        if not norm_origin or norm_origin != public_origin:
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Origin header missing or does not match public origin.",
            )
        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site != "same-origin":
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Cross-site request rejected.",
            )

    def _verify_csrf(request: Request, subject: str, *, require_json: bool = True) -> None:
        if require_json and not _is_json_content_type(request):
            _verify_same_origin(request)
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )
        verify_browser_csrf(request, config, subject, clock=deps.clock)

    def _check_wake_rate_limit(subject: str, artifact_id: str) -> None:
        wake_rate_limiter.check(f"{subject}:{artifact_id}")

    async def _read_bounded_bytes(request: Request, max_bytes: int = MAX_PAYLOAD_BYTES) -> bytes:
        body = await request.body()
        if len(body) > max_bytes:
            raise LocalArtifactsError(
                ErrorCode.PAYLOAD_TOO_LARGE,
                f"Request body exceeds {max_bytes} bytes.",
            )
        return body

    # ------------------------------------------------------------------
    # Unauthenticated login & session bootstrap
    # ------------------------------------------------------------------
    @router.get("/login", response_class=HTMLResponse)
    async def login_page(next: str = Query(default="/")) -> HTMLResponse:
        safe_next = _safe_next_path(next)
        tpl = _read_template("login.html")
        rendered = _render_template(tpl, {"NEXT_URL_JSON": escape_script_json(safe_next)})
        return HTMLResponse(rendered, headers=_security_headers_for_html(public_origin))

    @router.post("/api/v1/browser/auth/session")
    async def create_browser_session(request: Request) -> JSONResponse:
        if config.auth_mode != AuthMode.BEARER_ONLY:
            raise LocalArtifactsError(
                ErrorCode.INVALID_REQUEST,
                "Browser session login is enabled only in bearer_only auth mode.",
                status_code=404,
            )
        _verify_same_origin(request)
        if not _is_json_content_type(request):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )
        raw = await _read_bounded_bytes(request, max_bytes=4096)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "JSON body must be an object.")
        token = str(data.get("token", ""))
        if not config.browser_token or not constant_time_equals(token, config.browser_token):
            client_ip = request.client.host if request.client else "unknown"
            login_rate_limiter.check(f"login_fail:{client_ip}")
            raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Invalid browser token.")

        cookie_val = issue_browser_session_cookie(config, clock=deps.clock)
        csrf_tok = issue_csrf_token(config, f"bearer:{BROWSER_SESSION_SUBJECT}", clock=deps.clock)
        resp = JSONResponse({"ok": True, "csrf_token": csrf_tok})
        resp.set_cookie(
            key=BROWSER_SESSION_COOKIE_NAME,
            value=cookie_val,
            httponly=True,
            secure=_is_cookie_secure(public_origin),
            samesite="strict",
            max_age=_SESSION_TTL_SEC,
            path="/",
        )
        return resp

    # ------------------------------------------------------------------
    # Unauthenticated allowlisted vendor & static assets
    # ------------------------------------------------------------------
    @router.get("/vendor/{filename}")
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

    @router.get("/static/{path:path}")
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

    # ------------------------------------------------------------------
    # Authenticated HTML shell pages
    # ------------------------------------------------------------------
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
            "publicOrigin": public_origin,
            "streamCursor": stream_cursor,
        }
        tpl = _read_template("hub.html")
        rendered = _render_template(
            tpl,
            {
                "USER_LABEL": html.escape(subject),
                "HOST_CONFIG_JSON": escape_script_json(host_cfg),
            },
        )
        return HTMLResponse(rendered, headers=_security_headers_for_html(public_origin))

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
        stream_cursor = await deps.changelog.current_cursor()
        csrf_tok = issue_csrf_token(config, subject, clock=deps.clock)
        host_cfg = {
            "mode": "viewer",
            "artifactId": artifact_id,
            "csrfToken": csrf_tok,
            "publicOrigin": public_origin,
            "streamCursor": stream_cursor,
        }
        tpl = _read_template("artifact.html")
        rendered = _render_template(
            tpl,
            {
                "ARTIFACT_TITLE": html.escape(full.artifact.title),
                "HOST_CONFIG_JSON": escape_script_json(host_cfg),
            },
        )
        return HTMLResponse(rendered, headers=_security_headers_for_html(public_origin))

    # ------------------------------------------------------------------
    # Browser JSON API (reads)
    # ------------------------------------------------------------------
    @router.get("/api/v1/browser/artifacts")
    async def list_browser_artifacts(
        request: Request,
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        cursor: str | None = Query(default=None),
    ) -> JSONResponse:
        _resolve_browser_user(request)
        lifecycle: LifecycleStatus | None = None
        if status in {LifecycleStatus.ACTIVE.value, LifecycleStatus.ARCHIVED.value}:
            lifecycle = LifecycleStatus(status)
        listed = await deps.repo.list_artifacts(
            public_base_url=config.public_base_url,
            lifecycle_status=lifecycle,
            limit=limit,
            cursor=cursor,
        )
        stream_cursor = await deps.changelog.current_cursor()
        items = [_enrich_summary(item, deps.bridges) for item in listed.items]
        return JSONResponse(
            {
                "items": items,
                "next_cursor": listed.next_cursor,
                "stream_cursor": stream_cursor,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/v1/browser/artifacts/{artifact_id}/meta")
    async def get_artifact_meta(request: Request, artifact_id: str) -> JSONResponse:
        _resolve_browser_user(request)
        full = await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=False,
            include_events=True,
            events_limit=20,
        )
        stream_cursor = await deps.changelog.current_cursor()
        return JSONResponse(
            {
                "artifact": _enrich_summary(full.artifact, deps.bridges),
                "state_revision": full.state_revision,
                "draft_state": full.draft_state,
                "latest_delivery": (
                    full.latest_delivery.model_dump(mode="json") if full.latest_delivery else None
                ),
                "versions": full.versions,
                "stream_cursor": stream_cursor,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/v1/browser/artifacts/{artifact_id}/state")
    async def get_artifact_state(request: Request, artifact_id: str) -> JSONResponse:
        _resolve_browser_user(request)
        full = await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=False,
            include_events=False,
        )
        return JSONResponse(
            {
                "state": full.draft_state,
                "draft_state": full.draft_state,
                "state_revision": full.state_revision,
                "version": full.artifact.version,
            },
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api/v1/browser/artifacts/{artifact_id}/render")
    async def render_artifact(
        request: Request,
        artifact_id: str,
        version: str = Query(default="latest"),
        theme: str = Query(default="dark"),
    ) -> JSONResponse:
        _resolve_browser_user(request)
        parsed_version: int | None = None
        if version and version.strip().lower() != "latest":
            if not version.strip().isdigit():
                raise LocalArtifactsError(
                    ErrorCode.INVALID_REQUEST,
                    "version must be 'latest' or a positive integer.",
                )
            parsed_version = int(version.strip())
            if parsed_version < 1:
                raise LocalArtifactsError(
                    ErrorCode.INVALID_REQUEST,
                    "version must be >= 1.",
                )
        full = await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=True,
            version=parsed_version,
            include_events=False,
        )
        frame_nonce = generate_nonce(32)
        host_nonce = generate_nonce(32)
        rendered_version = parsed_version if parsed_version is not None else full.artifact.version
        srcdoc = assemble_srcdoc(
            full.html or "",
            public_origin=public_origin,
            artifact_id=full.artifact.artifact_id,
            version=rendered_version,
            frame_nonce=frame_nonce,
            host_nonce=host_nonce,
            title=full.artifact.title,
            libraries=full.libraries,
            initial_state=full.draft_state,
            state_revision=full.state_revision,
            push_mode=full.artifact.push_mode.value,
            debounce_ms=full.artifact.debounce_ms,
            state_schema_version=full.state_schema_version,
            theme=theme if theme in {"light", "dark"} else "dark",
        )
        stream_cursor = await deps.changelog.current_cursor()
        return JSONResponse(
            {
                "artifact": _enrich_summary(full.artifact, deps.bridges),
                "srcdoc": srcdoc,
                "frame_nonce": frame_nonce,
                "host_nonce": host_nonce,
                "state_revision": full.state_revision,
                "draft_state": full.draft_state,
                "last_submitted_state": full.last_submitted_state,
                "latest_delivery": (
                    full.latest_delivery.model_dump(mode="json") if full.latest_delivery else None
                ),
                "versions": full.versions,
                "stream_cursor": stream_cursor,
            },
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------
    # Browser JSON API (CSRF-protected mutations)
    # ------------------------------------------------------------------
    @router.post("/api/v1/browser/csrf/refresh")
    async def refresh_csrf(request: Request) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_same_origin(request)
        if not _is_json_content_type(request):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )
        token = issue_csrf_token(config, subject, clock=deps.clock)
        return JSONResponse({"ok": True, "csrf_token": token})

    @router.put("/api/v1/browser/artifacts/{artifact_id}/state")
    async def put_artifact_state(
        request: Request,
        artifact_id: str,
        payload: BrowserStatePutRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        result = await deps.repo.replace_draft_state(
            artifact_id,
            state=payload.state,
            expected_revision=payload.expected_revision,
            artifact_version=payload.artifact_version,
            mutation_id=payload.mutation_id,
            actor=subject,
        )
        return JSONResponse(result)

    @router.patch("/api/v1/browser/artifacts/{artifact_id}/state")
    async def patch_artifact_state(
        request: Request,
        artifact_id: str,
        payload: BrowserStatePatchRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        result = await deps.repo.patch_draft_state(
            artifact_id,
            patch=payload.patch,
            expected_revision=payload.expected_revision,
            artifact_version=payload.artifact_version,
            mutation_id=payload.mutation_id,
            actor=subject,
        )
        return JSONResponse(result)

    @router.delete("/api/v1/browser/artifacts/{artifact_id}/state")
    async def delete_artifact_state(request: Request, artifact_id: str) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=False)
        hard = False
        raw = await request.body()
        if raw.strip():
            if not _is_json_content_type(request):
                raise LocalArtifactsError(
                    ErrorCode.FORBIDDEN_CSRF,
                    "Non-empty DELETE body must use Content-Type: application/json.",
                )
            try:
                parsed = json.loads(raw.decode("utf-8"))
                hard = bool(parsed.get("hard", False)) if isinstance(parsed, dict) else False
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "Invalid JSON body.") from exc
        result = await deps.repo.reset_draft_state(artifact_id, hard=hard, actor=subject)
        return JSONResponse(result)

    @router.post("/api/v1/browser/artifacts/{artifact_id}/events")
    async def create_browser_event(
        request: Request,
        artifact_id: str,
        payload: BrowserEventCreateRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        _check_wake_rate_limit(subject, artifact_id)
        resp = await deps.repo.submit_browser_event(artifact_id, payload, actor=subject)
        return JSONResponse(resp.model_dump(mode="json"))

    @router.post("/api/v1/browser/artifacts/{artifact_id}/retry-delivery")
    async def retry_browser_delivery(
        request: Request,
        artifact_id: str,
        payload: BrowserRetryDeliveryRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        _check_wake_rate_limit(subject, artifact_id)
        delivery = await deps.repo.retry_delivery(artifact_id, payload, actor=subject)
        return JSONResponse(delivery.model_dump(mode="json"))

    @router.post("/api/v1/browser/artifacts/{artifact_id}/archive")
    async def archive_browser_artifact(
        request: Request,
        artifact_id: str,
        payload: BrowserArchiveRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        summary, _ = await deps.repo.archive_artifact(
            artifact_id,
            archived=payload.archived,
            public_base_url=config.public_base_url,
            actor=subject,
        )
        return JSONResponse(_enrich_summary(summary, deps.bridges))

    @router.delete("/api/v1/browser/artifacts/{artifact_id}")
    async def delete_browser_artifact(request: Request, artifact_id: str) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=False)
        await deps.repo.delete_artifact(artifact_id, actor=subject)
        return JSONResponse({"ok": True, "artifact_id": artifact_id})

    # ------------------------------------------------------------------
    # Zero-gap Server-Sent Events stream
    # ------------------------------------------------------------------
    @router.get("/api/v1/browser/stream")
    async def browser_sse_stream(
        request: Request,
        after: int = Query(default=0, ge=0),
        artifact_id: str | None = Query(default=None),
    ) -> StreamingResponse:
        _resolve_browser_user(request)
        effective_after = max(after, _parse_last_event_id(request))
        heartbeat_interval = max(0.05, float(config.sse_heartbeat_interval_sec))

        async def event_generator():
            # CRITICAL zero-gap ordering: subscribe BEFORE querying catch-up changelog.
            queue = _subscribe_pubsub(deps.pubsub, artifact_id)
            last_seq = effective_after
            try:
                current_cursor = await deps.changelog.current_cursor()
                catchup_cursor = effective_after
                catchup_entries: list[ChangeLogEntry] = []
                cursor_expired = False
                truncated = False

                while True:
                    batch, expired = await deps.changelog.read_changes_after(
                        catchup_cursor,
                        artifact_id=artifact_id,
                        limit=_SSE_CATCHUP_PAGE_SIZE,
                    )
                    if expired:
                        cursor_expired = True
                        break
                    if not batch:
                        break
                    catchup_entries.extend(batch)
                    catchup_cursor = batch[-1].change_seq
                    if len(batch) < _SSE_CATCHUP_PAGE_SIZE:
                        break
                    if len(catchup_entries) >= _SSE_CATCHUP_MAX_ENTRIES:
                        truncated = True
                        break

                yield _format_sse(
                    SSE_BRIDGE_PRESENCE,
                    _format_presence_payload(bridges=deps.bridges, stream_cursor=current_cursor),
                )

                if cursor_expired or truncated:
                    last_seq = max(current_cursor, catchup_cursor)
                    yield _format_sse(
                        SSE_STREAM_RESET,
                        {
                            "reason": "cursor_expired" if cursor_expired else "catchup_truncated",
                            "requested_after": effective_after,
                            "stream_cursor": last_seq,
                        },
                        event_id=last_seq,
                    )
                else:
                    for entry in catchup_entries:
                        if entry.change_seq <= last_seq:
                            continue
                        if artifact_id and entry.artifact_id and entry.artifact_id != artifact_id:
                            continue
                        last_seq = entry.change_seq
                        yield _format_sse(
                            entry.change_type,
                            entry.model_dump(mode="json"),
                            event_id=entry.change_seq,
                        )

                last_heartbeat_at = time.monotonic()
                while True:
                    if await request.is_disconnected():
                        break
                    if getattr(queue, "_overflowed", False):
                        try:
                            queue._overflowed = False  # type: ignore[attr-defined]
                        except AttributeError:
                            pass
                        current_cursor = await deps.changelog.current_cursor()
                        last_seq = max(last_seq, current_cursor)
                        yield _format_sse(
                            SSE_STREAM_RESET,
                            {"reason": "queue_overflow", "stream_cursor": last_seq},
                            event_id=last_seq,
                        )
                        continue

                    remaining = max(0.01, heartbeat_interval - (time.monotonic() - last_heartbeat_at))
                    try:
                        entry = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except TimeoutError:
                        last_heartbeat_at = time.monotonic()
                        yield _format_sse(
                            SSE_HEARTBEAT,
                            {
                                "ts_ms": deps.clock.now_ms(),
                                "stream_cursor": last_seq,
                            },
                        )
                        continue

                    if entry.change_type == SSE_STREAM_RESET:
                        current_cursor = await deps.changelog.current_cursor()
                        last_seq = max(last_seq, current_cursor)
                        yield _format_sse(
                            SSE_STREAM_RESET,
                            {"reason": "queue_overflow", "stream_cursor": last_seq},
                            event_id=last_seq,
                        )
                        continue

                    # Ephemeral live bridge presence bypasses change_seq monotonicity & omits id:.
                    if entry.change_type == SSE_BRIDGE_PRESENCE and entry.change_seq == 0:
                        yield _format_sse(
                            SSE_BRIDGE_PRESENCE,
                            _format_presence_payload(
                                bridges=deps.bridges,
                                stream_cursor=last_seq,
                                entry_payload=entry.payload,
                            ),
                        )
                        continue

                    if entry.change_seq <= last_seq:
                        continue
                    if artifact_id and entry.artifact_id and entry.artifact_id != artifact_id:
                        continue
                    last_seq = entry.change_seq
                    yield _format_sse(
                        entry.change_type,
                        entry.model_dump(mode="json"),
                        event_id=entry.change_seq,
                    )

                    if time.monotonic() - last_heartbeat_at >= heartbeat_interval:
                        last_heartbeat_at = time.monotonic()
                        yield _format_sse(
                            SSE_HEARTBEAT,
                            {
                                "ts_ms": deps.clock.now_ms(),
                                "stream_cursor": last_seq,
                            },
                        )
            finally:
                deps.pubsub.unsubscribe_queue(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
