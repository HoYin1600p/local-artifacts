"""Browser JSON API routes (session login, reads, and CSRF-protected mutations)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from local_artifacts.core.config import is_loopback_host, origin_of
from local_artifacts.core.constants import (
    DEFAULT_LIVE_STATE_WRITE_LIMIT_PER_MIN,
    DEFAULT_MEDIA_TOKEN_BUCKET_SEC,
    MAX_PAYLOAD_BYTES,
    AuthMode,
    ErrorCode,
    LifecycleStatus,
    PushMode,
)
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BrowserArchiveRequest,
    BrowserEventCreateRequest,
    BrowserRetryDeliveryRequest,
    BrowserStatePatchRequest,
    BrowserStatePutRequest,
)
from local_artifacts.core.security import (
    constant_time_equals,
    generate_nonce,
    media_token_bucket_expiry,
    sign_media_token,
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
from local_artifacts.server.sandbox import assemble_srcdoc

_API_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}
_DEFAULT_STATE_WRITE_LIMIT_PER_MIN = DEFAULT_LIVE_STATE_WRITE_LIMIT_PER_MIN


def _mint_media_token(config: Any, artifact_id: str, clock: Any) -> tuple[str, int | None]:
    """Mint a bucketed per-artifact media capability token in ``bearer_only`` mode only."""
    if config.auth_mode != AuthMode.BEARER_ONLY:
        return "", None
    now_sec = int(clock.now_ms() // 1000) if clock is not None else int(time.time())
    exp = media_token_bucket_expiry(
        now_sec,
        config.media_token_ttl_sec,
        DEFAULT_MEDIA_TOKEN_BUCKET_SEC,
    )
    token = sign_media_token(
        config.csrf_secret,
        artifact_id,
        expires_at_sec=exp,
        extra_secret=config.browser_token,
    )
    return token, exp


def _make_browser_auth_route_class(config: Any, clock: Any) -> type[APIRoute]:
    class BrowserAuthAPIRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Any]:
            original = super().get_route_handler()

            async def custom_handler(request: Request) -> Any:
                # Reject unauthenticated browser mutation requests BEFORE FastAPI buffers/parses body.
                subject = authenticate_browser_request(request, config, clock=clock)
                request.state.browser_subject = subject
                return await original(request)

            return custom_handler

    return BrowserAuthAPIRoute


def _json_response(payload: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers=_API_SECURITY_HEADERS)


def _is_cookie_secure(public_origin: str) -> bool:
    parsed = urlparse(public_origin)
    if parsed.scheme.lower() == "https":
        return True
    host = (parsed.hostname or "").lower()
    return not is_loopback_host(host)


def _is_json_content_type(request: Request) -> bool:
    raw = request.headers.get("content-type", "")
    media_type = raw.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


def _check_origin_headers(request: Request, public_origin: str) -> None:
    """Origin + Sec-Fetch-Site check for pre-CSRF endpoints (login, csrf/refresh)."""
    raw_origin = (request.headers.get("origin") or "").strip()
    try:
        norm_origin = origin_of(raw_origin) if raw_origin else ""
    except ValueError:
        norm_origin = ""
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


def _enrich_summary(summary: Any, bridges: Any) -> dict[str, Any]:
    data = summary.model_dump(mode="json")
    client_id = data.get("origin_client_id") or ""
    data["bridge_online"] = bool(client_id and bridges.is_client_online(client_id))
    return data


def _dump_delivery_for_browser(delivery: Any) -> dict[str, Any] | None:
    """Strip host workstation fallback_target paths/usernames from browser DTOs."""
    if delivery is None:
        return None
    return delivery.model_dump(mode="json", exclude={"fallback_target"})


def _build_browser_media_payload(full: Any, config: Any, clock: Any) -> dict[str, Any]:
    """Build browser media listing payload with bearer-only capability token."""
    items = [m.model_dump(mode="json") for m in full.media]
    payload: dict[str, Any] = {
        "artifact_id": full.artifact.artifact_id,
        "total_bytes": sum(m.size_bytes for m in full.media),
        "items": items,
        "stream_cursor": full.stream_cursor,
    }
    if config.auth_mode == AuthMode.BEARER_ONLY:
        media_token, media_token_exp = _mint_media_token(
            config, full.artifact.artifact_id, clock
        )
        payload["media_token"] = media_token
        payload["media_token_expires_at"] = media_token_exp
    return payload


async def _read_bounded_bytes(request: Request, max_bytes: int = MAX_PAYLOAD_BYTES) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length and content_length.strip().isdigit() and int(content_length.strip()) > max_bytes:
        raise LocalArtifactsError(
            ErrorCode.PAYLOAD_TOO_LARGE,
            f"Request body exceeds {max_bytes} bytes.",
        )
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise LocalArtifactsError(
                ErrorCode.PAYLOAD_TOO_LARGE,
                f"Request body exceeds {max_bytes} bytes.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def create_browser_api_router(
    deps: BrowserDeps,
    *,
    wake_rate_limiter: SlidingWindowRateLimiter | Any,
    login_rate_limiter: SlidingWindowRateLimiter,
    state_write_rate_limiter: SlidingWindowRateLimiter | Any = None,
) -> APIRouter:
    """Create browser session, read, and CSRF-protected mutation JSON routes."""
    router = APIRouter()
    config = deps.config
    public_origin = config.public_origin
    mutation_router = APIRouter(route_class=_make_browser_auth_route_class(config, deps.clock))
    live_state_limiter = state_write_rate_limiter or SlidingWindowRateLimiter(
        max_events=_DEFAULT_STATE_WRITE_LIMIT_PER_MIN,
        window_ms=60_000,
        clock=deps.clock,
    )

    def _resolve_browser_user(request: Request) -> str:
        cached = getattr(request.state, "browser_subject", None)
        if isinstance(cached, str) and cached:
            return cached
        return authenticate_browser_request(request, config, clock=deps.clock)

    def _verify_csrf(request: Request, subject: str, *, require_json: bool = True) -> None:
        verify_browser_csrf(request, config, subject, clock=deps.clock)
        if require_json and not _is_json_content_type(request):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )

    def _check_wake_rate_limit(subject: str, artifact_id: str) -> None:
        wake_rate_limiter.check(f"{subject}:{artifact_id}")

    async def _require_artifact(artifact_id: str) -> Any:
        return await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=False,
            include_events=False,
        )

    # ------------------------------------------------------------------
    # Unauthenticated session bootstrap (bearer_only auth mode)
    # ------------------------------------------------------------------
    @router.post("/api/v1/browser/auth/session")
    async def create_browser_session(request: Request) -> JSONResponse:
        if config.auth_mode != AuthMode.BEARER_ONLY:
            raise LocalArtifactsError(
                ErrorCode.INVALID_REQUEST,
                "Browser session login is enabled only in bearer_only auth mode.",
                status_code=404,
            )
        _check_origin_headers(request, public_origin)
        if not _is_json_content_type(request):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )
        # Rate-limit BEFORE reading or parsing request body.
        client_ip = request.client.host if request.client else "unknown"
        login_rate_limiter.check(f"login:{client_ip}")

        raw = await _read_bounded_bytes(request, max_bytes=4096)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "JSON body must be an object.")
        token = str(data.get("token", ""))
        if not config.browser_token or not constant_time_equals(token, config.browser_token):
            raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Invalid browser token.")

        cookie_val = issue_browser_session_cookie(config, clock=deps.clock)
        csrf_tok = issue_csrf_token(config, f"bearer:{BROWSER_SESSION_SUBJECT}", clock=deps.clock)
        resp = _json_response({"ok": True, "csrf_token": csrf_tok})
        resp.set_cookie(
            key=BROWSER_SESSION_COOKIE_NAME,
            value=cookie_val,
            httponly=True,
            secure=_is_cookie_secure(public_origin),
            samesite="strict",
            max_age=config.csrf_ttl_sec * 7,
            path="/",
        )
        return resp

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
        items = [_enrich_summary(item, deps.bridges) for item in listed.items]
        return _json_response(
            {
                "items": items,
                "next_cursor": listed.next_cursor,
                "stream_cursor": listed.stream_cursor,
            }
        )

    @router.get("/api/v1/browser/artifacts/{artifact_id}/media")
    async def get_artifact_media(request: Request, artifact_id: str) -> JSONResponse:
        _resolve_browser_user(request)
        full = await _require_artifact(artifact_id)
        return _json_response(_build_browser_media_payload(full, config, deps.clock))

    @router.get("/api/v1/browser/artifacts/{artifact_id}/meta")
    async def get_artifact_meta(request: Request, artifact_id: str) -> JSONResponse:
        _resolve_browser_user(request)
        full = await deps.repo.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=False,
            include_events=False,
        )
        meta_body: dict[str, Any] = {
            "artifact": _enrich_summary(full.artifact, deps.bridges),
            "state_revision": full.state_revision,
            "draft_state": full.draft_state,
            "latest_delivery": _dump_delivery_for_browser(full.latest_delivery),
            "versions": full.versions,
            "media": [m.model_dump(mode="json") for m in full.media],
            "stream_cursor": full.stream_cursor,
        }
        if config.auth_mode == AuthMode.BEARER_ONLY:
            media_token, media_token_exp = _mint_media_token(
                config, full.artifact.artifact_id, deps.clock
            )
            meta_body["media_token"] = media_token
            meta_body["media_token_expires_at"] = media_token_exp
        return _json_response(meta_body)

    @router.get("/api/v1/browser/artifacts/{artifact_id}/state")
    async def get_artifact_state(request: Request, artifact_id: str) -> JSONResponse:
        _resolve_browser_user(request)
        full = await _require_artifact(artifact_id)
        return _json_response(
            {
                "state": full.draft_state,
                "draft_state": full.draft_state,
                "state_revision": full.state_revision,
                "version": full.artifact.version,
            }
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
        initial_media = [m.model_dump(mode="json") for m in full.media]
        media_token, media_token_exp = _mint_media_token(config, full.artifact.artifact_id, deps.clock)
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
            initial_media=initial_media,
            state_revision=full.state_revision,
            push_mode=full.artifact.push_mode.value,
            debounce_ms=full.artifact.debounce_ms,
            state_schema_version=full.state_schema_version,
            theme=theme if theme in {"light", "dark"} else "dark",
            media_token=media_token,
            media_token_expires_at=media_token_exp if config.auth_mode == AuthMode.BEARER_ONLY else None,
        )
        body: dict[str, Any] = {
            "artifact": _enrich_summary(full.artifact, deps.bridges),
            "rendered_version": rendered_version,
            "srcdoc": srcdoc,
            "frame_nonce": frame_nonce,
            "host_nonce": host_nonce,
            "state_revision": full.state_revision,
            "draft_state": full.draft_state,
            "last_submitted_state": full.last_submitted_state,
            "latest_delivery": _dump_delivery_for_browser(full.latest_delivery),
            "versions": full.versions,
            "media": initial_media,
            "stream_cursor": full.stream_cursor,
        }
        if media_token:
            body["media_token"] = media_token
            body["media_token_expires_at"] = media_token_exp
        return _json_response(body)

    # ------------------------------------------------------------------
    # Browser JSON API (pre-body authenticated, CSRF-protected mutations)
    # ------------------------------------------------------------------
    @mutation_router.post("/api/v1/browser/artifacts/{artifact_id}/media-token")
    async def refresh_media_token(request: Request, artifact_id: str) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=False)
        existing = await _require_artifact(artifact_id)
        token, exp = _mint_media_token(config, existing.artifact.artifact_id, deps.clock)
        return _json_response(
            {
                "artifact_id": existing.artifact.artifact_id,
                "media_token": token,
                "media_token_expires_at": exp,
            }
        )

    @mutation_router.post("/api/v1/browser/csrf/refresh")
    async def refresh_csrf(request: Request) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _check_origin_headers(request, public_origin)
        if not _is_json_content_type(request):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                "Content-Type must be application/json.",
            )
        token = issue_csrf_token(config, subject, clock=deps.clock)
        return _json_response({"ok": True, "csrf_token": token})

    @mutation_router.put("/api/v1/browser/artifacts/{artifact_id}/state")
    async def put_artifact_state(
        request: Request,
        artifact_id: str,
        payload: BrowserStatePutRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        existing = await _require_artifact(artifact_id)
        if existing.artifact.push_mode == PushMode.DEBOUNCED_LIVE:
            live_state_limiter.check(f"{subject}:{artifact_id}")
        result = await deps.repo.replace_draft_state(
            artifact_id,
            state=payload.state,
            expected_revision=payload.expected_revision,
            artifact_version=payload.artifact_version,
            mutation_id=payload.mutation_id,
            actor=subject,
        )
        return _json_response(result)

    @mutation_router.patch("/api/v1/browser/artifacts/{artifact_id}/state")
    async def patch_artifact_state(
        request: Request,
        artifact_id: str,
        payload: BrowserStatePatchRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        existing = await _require_artifact(artifact_id)
        if existing.artifact.push_mode == PushMode.DEBOUNCED_LIVE:
            live_state_limiter.check(f"{subject}:{artifact_id}")
        result = await deps.repo.patch_draft_state(
            artifact_id,
            patch=payload.patch,
            expected_revision=payload.expected_revision,
            artifact_version=payload.artifact_version,
            mutation_id=payload.mutation_id,
            actor=subject,
        )
        return _json_response(result)

    @mutation_router.delete("/api/v1/browser/artifacts/{artifact_id}/state")
    async def delete_artifact_state(request: Request, artifact_id: str) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=False)
        hard = False
        raw = await _read_bounded_bytes(request, max_bytes=4096)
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
        return _json_response(result)

    @mutation_router.post("/api/v1/browser/artifacts/{artifact_id}/events")
    async def create_browser_event(
        request: Request,
        artifact_id: str,
        payload: BrowserEventCreateRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        # Verify artifact exists before allocating a per-artifact rate-limit bucket.
        await _require_artifact(artifact_id)
        _check_wake_rate_limit(subject, artifact_id)
        resp = await deps.repo.submit_browser_event(artifact_id, payload, actor=subject)
        return _json_response(resp.model_dump(mode="json"))

    @mutation_router.post("/api/v1/browser/artifacts/{artifact_id}/retry-delivery")
    async def retry_browser_delivery(
        request: Request,
        artifact_id: str,
        payload: BrowserRetryDeliveryRequest,
    ) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=True)
        # Verify artifact exists before allocating a per-artifact rate-limit bucket.
        await _require_artifact(artifact_id)
        _check_wake_rate_limit(subject, artifact_id)
        delivery = await deps.repo.retry_delivery(artifact_id, payload, actor=subject)
        return _json_response(_dump_delivery_for_browser(delivery))

    @mutation_router.post("/api/v1/browser/artifacts/{artifact_id}/archive")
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
        return _json_response(_enrich_summary(summary, deps.bridges))

    @mutation_router.delete("/api/v1/browser/artifacts/{artifact_id}")
    async def delete_browser_artifact(request: Request, artifact_id: str) -> JSONResponse:
        subject = _resolve_browser_user(request)
        _verify_csrf(request, subject, require_json=False)
        await deps.repo.delete_artifact(artifact_id, actor=subject)
        return _json_response({"ok": True, "artifact_id": artifact_id})

    router.include_router(mutation_router)
    return router
