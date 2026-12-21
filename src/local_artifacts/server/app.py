"""FastAPI application factory, streaming body limits, exception handlers, and lifespan."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import APIRouter, FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from local_artifacts import __version__
from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import DEFAULT_MAX_MEDIA_BYTES, AuthMode, ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError, error_envelope
from local_artifacts.server.auth import SlidingWindowRateLimiter
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.media_store import MediaLifecycleCoordinator, MediaStore
from local_artifacts.server.pubsub import InMemoryEventBus
from local_artifacts.server.routes_api import create_api_router
from local_artifacts.server.routes_bridge import (
    LiveBridgeRegistry,
    create_bridge_router,
)
from local_artifacts.server.routes_media import create_media_router
from local_artifacts.server.scheduler import DeliveryScheduler

logger = logging.getLogger(__name__)

DEFAULT_MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB (accommodates 2 MiB JSON-escaped HTML)
AUTH_SESSION_MAX_BODY_BYTES = 4 * 1024  # 4 KiB
_AUTH_SESSION_PATH = "/api/v1/browser/auth/session"
_MEDIA_UPLOAD_PATH_RE = re.compile(r"^/api/v1/artifacts/[^/]+/media$")


def _is_unspecified_bind_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _http_status_to_code(status_code: int) -> ErrorCode:
    if status_code == 400:
        return ErrorCode.INVALID_REQUEST
    if status_code == 401:
        return ErrorCode.UNAUTHORIZED
    if status_code == 403:
        return ErrorCode.FORBIDDEN_USER
    if status_code == 404:
        return ErrorCode.INVALID_REQUEST
    if status_code == 409:
        return ErrorCode.STATE_CONFLICT
    if status_code == 413:
        return ErrorCode.PAYLOAD_TOO_LARGE
    if status_code == 422:
        return ErrorCode.INVALID_REQUEST
    if status_code == 429:
        return ErrorCode.RATE_LIMITED
    return ErrorCode.INTERNAL_ERROR


def _normalize_allowed_host(host: str) -> set[str]:
    """Return lowercase host patterns including bracketed form for IPv6 literals."""
    cleaned = (host or "").strip().lower()
    if not cleaned:
        return set()
    bare = cleaned.strip("[]")
    if ":" in bare:
        return {bare, f"[{bare}]"}
    return {cleaned}


class BodySizeLimitMiddleware:
    """Pure ASGI streaming body-size limiter (rejects oversized/chunked bodies before buffering)."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_max_bytes: int = DEFAULT_MAX_BODY_BYTES,
        path_limits: dict[str, int] | None = None,
        media_upload_max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> None:
        self.app = app
        self.default_max_bytes = int(default_max_bytes)
        self.path_limits = dict(path_limits or {_AUTH_SESSION_PATH: AUTH_SESSION_MAX_BODY_BYTES})
        self.media_upload_max_bytes = int(media_upload_max_bytes)

    def _limit_for_path(self, path: str, method: str = "") -> int:
        if method.upper() == "POST" and _MEDIA_UPLOAD_PATH_RE.fullmatch(path):
            return self.media_upload_max_bytes
        return self.path_limits.get(path, self.default_max_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for_path(scope.get("path", ""), scope.get("method", ""))
        headers = scope.get("headers") or []
        for k, v in headers:
            if k.lower() == b"content-length":
                try:
                    content_length = int(v.decode("latin-1").strip())
                except ValueError:
                    break
                if content_length > limit:
                    resp = JSONResponse(
                        status_code=413,
                        content=error_envelope(
                            ErrorCode.PAYLOAD_TOO_LARGE,
                            f"Request body exceeds maximum allowed size of {limit} bytes.",
                        ),
                    )
                    await resp(scope, receive, send)
                    return
                break

        total_bytes = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal total_bytes, exceeded
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                total_bytes += len(chunk)
                if total_bytes > limit:
                    exceeded = True
                    raise LocalArtifactsError(
                        ErrorCode.PAYLOAD_TOO_LARGE,
                        f"Request body exceeds maximum allowed size of {limit} bytes.",
                    )
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if exceeded:
                # Suppress downstream 400/500 responses caused by aborting the oversized stream.
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except LocalArtifactsError as exc:
            if not exceeded or exc.code != ErrorCode.PAYLOAD_TOO_LARGE:
                raise
        if exceeded and not response_started:
            resp = JSONResponse(
                status_code=413,
                content=error_envelope(
                    ErrorCode.PAYLOAD_TOO_LARGE,
                    f"Request body exceeds maximum allowed size of {limit} bytes.",
                ),
            )
            await resp(scope, receive, send)


def create_app(
    config: ServerConfig,
    *,
    clock: Clock | None = None,
    browser_router_factory: Callable[[BrowserDeps], APIRouter] | None = None,
    extra_allowed_hosts: list[str] | None = None,
) -> FastAPI:
    """Construct the local-artifacts FastAPI application."""
    cfg = config
    clk: Clock = clock or SystemClock()

    if cfg.auth_mode == AuthMode.TAILSCALE_HEADER and any(
        u.strip() == "*" for u in cfg.allowed_tailscale_users
    ):
        logger.warning(
            "LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS contains wildcard '*'; "
            "every user on the tailnet can access this server."
        )

    pubsub = InMemoryEventBus()
    registry = LiveBridgeRegistry(event_bus=pubsub, clock=clk)
    media_coordinator = MediaLifecycleCoordinator(cfg.media_dir)
    media_store = MediaStore(cfg.media_dir, media_coordinator)
    db = ArtifactDatabase(
        cfg.db_path,
        clock=clk,
        sqlite_synchronous=cfg.sqlite_synchronous,
        lease_ttl_ms=cfg.lease_ttl_ms,
        lease_max_duration_ms=cfg.lease_max_duration_ms,
        max_delivery_attempts=cfg.max_delivery_attempts,
        retention_deliveries_days=cfg.retention_deliveries_days,
        retention_changelog_days=cfg.retention_changelog_days,
        retention_live_events_days=cfg.retention_live_events_days,
        public_base_url=cfg.public_base_url,
        event_bus=pubsub,
        media_coordinator=media_coordinator,
    )
    db.set_bridge_online_fn(registry.is_client_online)

    scheduler = DeliveryScheduler(
        db=db,
        registry=registry,
        event_bus=pubsub,
        clock=clk,
        tick_interval_sec=cfg.scheduler_tick_sec,
    )
    rate_limiter = SlidingWindowRateLimiter(cfg.wake_rate_limit_per_min, clock=clk)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await db.open()
        await db.bootstrap_bridge_clients(
            cfg.bridge_tokens,
            agent_tokens=cfg.client_agent_tokens,
        )
        scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            await registry.close_all()
            await db.close()

    app = FastAPI(
        title="local-artifacts",
        version=__version__,
        lifespan=lifespan,
    )

    allowed_hosts: set[str] = {"127.0.0.1", "localhost", "::1", "[::1]"}
    public_host = urlparse(cfg.public_base_url).hostname or ""
    allowed_hosts.update(_normalize_allowed_host(public_host))
    bind_host = (cfg.bind_host or "").strip().lower().strip("[]")
    if bind_host and not _is_unspecified_bind_host(bind_host):
        allowed_hosts.update(_normalize_allowed_host(bind_host))
    if extra_allowed_hosts:
        for h in extra_allowed_hosts:
            allowed_hosts.update(_normalize_allowed_host(h))

    app.add_middleware(
        BodySizeLimitMiddleware,
        media_upload_max_bytes=cfg.max_media_bytes,
    )
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=sorted(allowed_hosts),
        www_redirect=False,
    )

    # Expose internals on app.state for tests and diagnostics.
    app.state.config = cfg
    app.state.clock = clk
    app.state.db = db
    app.state.pubsub = pubsub
    app.state.bridges = registry
    app.state.scheduler = scheduler
    app.state.rate_limiter = rate_limiter
    app.state.media_coordinator = media_coordinator
    app.state.media_store = media_store

    @app.exception_handler(LocalArtifactsError)
    async def handle_domain_error(_request: Request, exc: LocalArtifactsError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        # Strip non-JSON-serializable Pydantic ctx objects (e.g. ValueError instances) before encoding.
        raw_errors = [
            {k: v for k, v in err.items() if k != "ctx"} if isinstance(err, dict) else err
            for err in exc.errors()
        ]
        safe_errors = jsonable_encoder(raw_errors)
        is_unsupported_lib = any(
            "unsupported library" in str(err.get("msg", "")).lower()
            for err in safe_errors
            if isinstance(err, dict)
        )
        if is_unsupported_lib:
            return JSONResponse(
                status_code=422,
                content=error_envelope(
                    ErrorCode.UNSUPPORTED_LIBRARY,
                    "Unsupported library requested.",
                    {"errors": safe_errors},
                ),
            )
        return JSONResponse(
            status_code=400,
            content=error_envelope(
                ErrorCode.INVALID_REQUEST,
                "Request validation failed.",
                {"errors": safe_errors},
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(_http_status_to_code(exc.status_code), detail),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception: %s", exc)
        return JSONResponse(
            status_code=500,
            content=error_envelope(ErrorCode.INTERNAL_ERROR, "Internal server error."),
        )

    app.include_router(
        create_api_router(
            config=cfg,
            clock=clk,
            db=db,
            registry=registry,
            media_store=media_store,
        )
    )
    app.include_router(
        create_media_router(
            config=cfg,
            clock=clk,
            db=db,
            media_store=media_store,
        )
    )
    app.include_router(
        create_bridge_router(
            db=db,
            clock=clk,
            registry=registry,
            event_bus=pubsub,
            lease_ttl_ms=cfg.lease_ttl_ms,
        )
    )

    deps = BrowserDeps(
        config=cfg,
        clock=clk,
        repo=db,
        changelog=db,
        bridges=registry,
        pubsub=pubsub,
        rate_limiter=rate_limiter,
    )
    if browser_router_factory is not None:
        app.include_router(browser_router_factory(deps))
    else:
        try:
            from local_artifacts.server.routes_browser import create_browser_router  # noqa: PLC0415
        except ModuleNotFoundError as exc:
            if exc.name == "local_artifacts.server.routes_browser":
                logger.info("Browser router module not installed yet; running API+Bridge only.")
            else:
                raise
        else:
            app.include_router(create_browser_router(deps))

    return app
