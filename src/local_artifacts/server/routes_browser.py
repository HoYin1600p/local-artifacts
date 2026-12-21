"""Thin composer combining browser asset, JSON API, and SSE routers."""

from __future__ import annotations

from fastapi import APIRouter

from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.server.auth import SlidingWindowRateLimiter
from local_artifacts.server.browser_api import create_browser_api_router
from local_artifacts.server.browser_assets import create_browser_assets_router
from local_artifacts.server.browser_sse import create_browser_sse_router


def create_browser_router(deps: BrowserDeps) -> APIRouter:
    """Create the browser/UI/SSE FastAPI router wired to ``BrowserDeps``."""
    config = deps.config
    wake_rate_limiter = deps.rate_limiter or SlidingWindowRateLimiter(
        config.wake_rate_limit_per_min,
        clock=deps.clock,
    )
    login_rate_limiter = SlidingWindowRateLimiter(
        max_events=10,
        window_ms=60_000,
        clock=deps.clock,
    )
    router = APIRouter()
    router.include_router(create_browser_assets_router(deps))
    router.include_router(
        create_browser_api_router(
            deps,
            wake_rate_limiter=wake_rate_limiter,
            login_rate_limiter=login_rate_limiter,
        )
    )
    router.include_router(create_browser_sse_router(deps))
    return router
