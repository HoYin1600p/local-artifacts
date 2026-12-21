"""FastAPI application factory, exception handlers, and lifespan management."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import SDK_VERSION, ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError, error_envelope
from local_artifacts.server.auth import SlidingWindowRateLimiter
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.pubsub import InMemoryEventBus
from local_artifacts.server.routes_api import create_api_router
from local_artifacts.server.routes_bridge import (
    LiveBridgeRegistry,
    create_bridge_router,
)
from local_artifacts.server.scheduler import DeliveryScheduler

logger = logging.getLogger(__name__)


def _http_status_to_code(status_code: int) -> ErrorCode:
    if status_code == 400:
        return ErrorCode.INVALID_REQUEST
    if status_code == 401:
        return ErrorCode.UNAUTHORIZED
    if status_code == 403:
        return ErrorCode.FORBIDDEN_USER
    if status_code == 404:
        return ErrorCode.ARTIFACT_NOT_FOUND
    if status_code == 409:
        return ErrorCode.STATE_CONFLICT
    if status_code == 413:
        return ErrorCode.PAYLOAD_TOO_LARGE
    if status_code == 429:
        return ErrorCode.RATE_LIMITED
    return ErrorCode.INTERNAL_ERROR


def create_app(
    config: ServerConfig,
    *,
    clock: Clock | None = None,
    browser_router_factory: Callable[[BrowserDeps], APIRouter] | None = None,
) -> FastAPI:
    """Construct the local-artifacts FastAPI application."""
    cfg = config
    clk: Clock = clock or SystemClock()
    pubsub = InMemoryEventBus()
    registry = LiveBridgeRegistry(event_bus=pubsub, clock=clk)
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
        await db.bootstrap_bridge_clients(cfg.bridge_tokens)
        scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            await registry.close_all()
            await db.close()

    app = FastAPI(
        title="local-artifacts",
        version=SDK_VERSION,
        lifespan=lifespan,
    )

    allowed_hosts: set[str] = {"127.0.0.1", "localhost", "::1", "[::1]", "testserver"}
    public_host = (urlparse(cfg.public_base_url).hostname or "").strip().lower()
    if public_host:
        allowed_hosts.add(public_host)
    bind_host = (cfg.bind_host or "").strip().lower().strip("[]")
    if bind_host and bind_host not in {"0.0.0.0", "::"}:
        allowed_hosts.add(bind_host)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(allowed_hosts))

    # Expose internals on app.state for tests and diagnostics.
    app.state.config = cfg
    app.state.clock = clk
    app.state.db = db
    app.state.pubsub = pubsub
    app.state.bridges = registry
    app.state.scheduler = scheduler
    app.state.rate_limiter = rate_limiter

    @app.exception_handler(LocalArtifactsError)
    async def handle_domain_error(_request: Request, exc: LocalArtifactsError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=error_envelope(
                ErrorCode.INVALID_REQUEST,
                "Request validation failed.",
                {"errors": exc.errors()},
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
        create_api_router(config=cfg, clock=clk, db=db, registry=registry)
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
            from local_artifacts.server.routes_browser import create_browser_router
        except ModuleNotFoundError as exc:
            if exc.name == "local_artifacts.server.routes_browser":
                logger.info("Browser router module not installed yet; running API+Bridge only.")
            else:
                raise
        else:
            app.include_router(create_browser_router(deps))

    return app
