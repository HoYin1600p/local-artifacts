"""Authentication, CSRF protection, and rate limiting helpers."""

from __future__ import annotations

import logging
from collections import OrderedDict, deque
from threading import Lock
from typing import TYPE_CHECKING

from fastapi import Request, WebSocket

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import AuthMode, ErrorCode
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import (
    constant_time_equals,
    sign_csrf_token,
    sign_session_cookie,
    verify_csrf_token,
    verify_media_token,
    verify_session_cookie,
)

if TYPE_CHECKING:
    from local_artifacts.server.db import ArtifactDatabase

logger = logging.getLogger(__name__)

BROWSER_SESSION_COOKIE_NAME = "la_session"
BROWSER_SESSION_SUBJECT = "browser_user"
CSRF_HEADER_NAME = "X-Artifact-CSRF"
TAILSCALE_LOGIN_HEADER = "Tailscale-User-Login"
DEFAULT_MAX_RATE_LIMIT_KEYS = 4096


def extract_bearer_token(headers: object) -> str:
    """Extract a Bearer token from HTTP/WebSocket headers mapping."""
    auth_header = ""
    if hasattr(headers, "get"):
        auth_header = headers.get("authorization") or headers.get("Authorization") or ""
    if not auth_header:
        return ""
    scheme, sep, token = auth_header.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return ""
    return token.strip()


def require_agent_auth(request: Request, config: ServerConfig) -> str:
    """Validate global Bearer token for agent REST endpoints."""
    token = extract_bearer_token(request.headers)
    if not config.agent_token or not constant_time_equals(token, config.agent_token):
        raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Valid agent bearer token required.")
    return "agent"


async def resolve_agent_identity(
    request: Request,
    config: ServerConfig,
    db: ArtifactDatabase,
) -> tuple[str, str | None]:
    """Authenticate an agent call, returning ``(actor, scoped_client_id_or_none)``.

    Global ``config.agent_token`` returns ``("agent", None)`` with full single-user access.
    Per-client tokens (from ``config.client_agent_tokens`` or ``bridge_clients.agent_token_hash``)
    return ``(f"agent:{client_id}", client_id)`` scoped strictly to that client's artifacts.
    """
    token = extract_bearer_token(request.headers)
    if not token:
        raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Valid agent bearer token required.")
    if config.agent_token and constant_time_equals(token, config.agent_token):
        return "agent", None
    for cid, client_tok in config.client_agent_tokens.items():
        if client_tok and constant_time_equals(token, client_tok):
            if await db.is_bridge_client_revoked(cid):
                raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Client credential has been revoked.")
            return f"agent:{cid}", cid
    db_cid = await db.authenticate_client_agent_token(token)
    if db_cid:
        return f"agent:{db_cid}", db_cid
    raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Valid agent bearer token required.")


def require_admin_auth(request: Request, config: ServerConfig) -> str:
    """Validate Bearer token for admin REST endpoints."""
    token = extract_bearer_token(request.headers)
    if not config.admin_token or not constant_time_equals(token, config.admin_token):
        raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Valid admin bearer token required.")
    return "admin"


async def require_bridge_auth(request: Request, db: ArtifactDatabase) -> str:
    """Authenticate a bridge HTTP request strictly from its DB-backed bearer token."""
    token = extract_bearer_token(request.headers)
    if not token:
        raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Valid bridge bearer token required.")
    client_id = await db.authenticate_bridge_token(token)
    if not client_id:
        raise LocalArtifactsError(ErrorCode.UNAUTHORIZED, "Invalid or revoked bridge token.")
    header_cid = (
        request.headers.get("X-Bridge-Client-Id")
        or request.headers.get("X-Client-Id")
        or ""
    ).strip()
    if header_cid and header_cid != client_id:
        raise LocalArtifactsError(
            ErrorCode.CLIENT_ID_CONFLICT,
            f"Header client_id {header_cid!r} does not match authenticated credential.",
        )
    return client_id


async def authenticate_bridge_websocket(websocket: WebSocket, db: ArtifactDatabase) -> str | None:
    """Authenticate a bridge WebSocket handshake strictly from its Authorization header."""
    token = extract_bearer_token(websocket.headers)
    if not token:
        return None
    return await db.authenticate_bridge_token(token)


async def is_any_valid_bearer(
    request: Request,
    config: ServerConfig,
    db: ArtifactDatabase,
) -> bool:
    """Return True if the request carries a valid agent, client-agent, admin, or bridge token."""
    token = extract_bearer_token(request.headers)
    if not token:
        return False
    if config.agent_token and constant_time_equals(token, config.agent_token):
        return True
    if config.admin_token and constant_time_equals(token, config.admin_token):
        return True
    for cid, client_tok in config.client_agent_tokens.items():
        if client_tok and constant_time_equals(token, client_tok):
            return not await db.is_bridge_client_revoked(cid)
    if await db.authenticate_bridge_token(token):
        return True
    return bool(await db.authenticate_client_agent_token(token))


def authenticate_browser_request(
    request: Request,
    config: ServerConfig,
    clock: Clock | None = None,
) -> str:
    """Authenticate a browser request and return its stable auth subject string."""
    clk = clock or SystemClock()
    now_sec = clk.now_ms() // 1000

    if config.auth_mode == AuthMode.TAILSCALE_HEADER:
        # Strictly trust Tailscale-User-Login only; NEVER fall back to Tailscale-User-Name.
        login = (request.headers.get(TAILSCALE_LOGIN_HEADER) or "").strip().lower()
        if not login:
            raise LocalArtifactsError(
                ErrorCode.UNAUTHORIZED,
                f"Missing required {TAILSCALE_LOGIN_HEADER} header.",
            )
        allowed = {u.strip().lower() for u in config.allowed_tailscale_users if u.strip()}
        if not allowed:
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_USER,
                "Tailscale user allowlist is empty; access denied.",
            )
        if "*" not in allowed and login not in allowed:
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_USER,
                f"User {login!r} is not permitted to access this server.",
            )
        return f"ts:{login}"

    if config.auth_mode == AuthMode.BEARER_ONLY:
        cookie_val = request.cookies.get(BROWSER_SESSION_COOKIE_NAME, "")
        if cookie_val and verify_session_cookie(
            config.csrf_secret,
            cookie_val,
            BROWSER_SESSION_SUBJECT,
            ttl_sec=config.csrf_ttl_sec * 7,
            now_sec=now_sec,
            extra_secret=config.browser_token,
        ):
            return f"bearer:{BROWSER_SESSION_SUBJECT}"
        # Only accept browser_token — never agent_token or bridge tokens.
        token = extract_bearer_token(request.headers)
        if token and config.browser_token and constant_time_equals(token, config.browser_token):
            return f"bearer:{BROWSER_SESSION_SUBJECT}"
        raise LocalArtifactsError(
            ErrorCode.UNAUTHORIZED,
            "Valid browser session cookie or browser bearer token required.",
        )

    # AuthMode.NONE (validated localhost-only at startup)
    return "local:anon"


def media_token_remaining_ttl_sec(token: str, *, now_sec: int | None = None) -> int | None:
    """Return remaining lifetime in seconds for a ``<exp>.<sig>`` media token, or ``None`` if malformed."""
    if not token or "." not in token:
        return None
    exp_str, _, sig = token.partition(".")
    if not exp_str.isascii() or not exp_str.isdigit() or not sig:
        return None
    current = (SystemClock().now_ms() // 1000) if now_sec is None else int(now_sec)
    return max(0, int(exp_str) - current)


def authenticate_media_request(
    request: Request,
    config: ServerConfig,
    artifact_id: str,
    *,
    clock: Clock | None = None,
) -> str:
    """Authenticate a ``/media/`` request, allowing scoped ``?mt=`` tokens only in ``bearer_only`` mode.

    Agent and bridge bearer tokens are NEVER accepted on media routes.
    """
    clk = clock or SystemClock()
    now_sec = clk.now_ms() // 1000

    if config.auth_mode == AuthMode.BEARER_ONLY:
        try:
            return authenticate_browser_request(request, config, clock=clk)
        except LocalArtifactsError as exc:
            if exc.code != ErrorCode.UNAUTHORIZED:
                raise
        mt = (request.query_params.get("mt") or "").strip()
        if mt and verify_media_token(
            config.csrf_secret,
            artifact_id,
            mt,
            now_sec=now_sec,
            extra_secret=config.browser_token,
        ):
            return "media_token"
        raise LocalArtifactsError(
            ErrorCode.UNAUTHORIZED,
            "Valid browser session cookie, browser bearer token, or media capability token required.",
        )

    return authenticate_browser_request(request, config, clock=clk)


def issue_browser_session_cookie(config: ServerConfig, clock: Clock | None = None) -> str:
    clk = clock or SystemClock()
    return sign_session_cookie(
        config.csrf_secret,
        BROWSER_SESSION_SUBJECT,
        issued_at_sec=clk.now_ms() // 1000,
        extra_secret=config.browser_token,
    )


def issue_csrf_token(
    config: ServerConfig,
    subject: str,
    clock: Clock | None = None,
) -> str:
    clk = clock or SystemClock()
    if not config.csrf_secret:
        return ""
    return sign_csrf_token(config.csrf_secret, subject, issued_at_sec=clk.now_ms() // 1000)


def verify_browser_csrf(
    request: Request,
    config: ServerConfig,
    subject: str,
    clock: Clock | None = None,
) -> None:
    """Enforce Origin, Sec-Fetch-Site, and HMAC X-Artifact-CSRF checks for browser mutations."""
    origin = (request.headers.get("Origin") or "").strip().rstrip("/").lower()
    expected_origin = config.public_origin.rstrip("/").lower()
    if not origin or origin != expected_origin:
        raise LocalArtifactsError(
            ErrorCode.FORBIDDEN_CSRF,
            f"Invalid or missing Origin header (expected {expected_origin}).",
        )

    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site != "same-origin":
        raise LocalArtifactsError(
            ErrorCode.FORBIDDEN_CSRF,
            f"Cross-site request blocked (Sec-Fetch-Site={sec_fetch_site!r}).",
        )

    if config.auth_mode != AuthMode.NONE or config.csrf_secret:
        csrf_token = (request.headers.get(CSRF_HEADER_NAME) or "").strip()
        clk = clock or SystemClock()
        if not verify_csrf_token(
            config.csrf_secret,
            subject,
            csrf_token,
            ttl_sec=config.csrf_ttl_sec,
            now_sec=clk.now_ms() // 1000,
        ):
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_CSRF,
                f"Invalid or missing {CSRF_HEADER_NAME} token.",
            )


class SlidingWindowRateLimiter:
    """Thread-safe LRU-bounded sliding-window rate limiter backed by an injectable Clock."""

    def __init__(
        self,
        max_events: int,
        window_ms: int = 60_000,
        *,
        clock: Clock | None = None,
        max_keys: int = DEFAULT_MAX_RATE_LIMIT_KEYS,
    ) -> None:
        self.max_events = max(1, int(max_events))
        self.window_ms = max(1, int(window_ms))
        self.max_keys = max(1, int(max_keys))
        self.clock: Clock = clock or SystemClock()
        self._buckets: OrderedDict[str, deque[int]] = OrderedDict()
        self._lock = Lock()

    def allow(self, key: str) -> bool:
        now_ms = self.clock.now_ms()
        cutoff = now_ms - self.window_ms
        with self._lock:
            dq = self._buckets.get(key)
            if dq is not None:
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                if not dq:
                    self._buckets.pop(key, None)
                    dq = None
                else:
                    self._buckets.move_to_end(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            if len(dq) >= self.max_events:
                return False
            dq.append(now_ms)
            if len(self._buckets) > self.max_keys:
                expired_keys = [
                    k for k, b in self._buckets.items() if not b or b[-1] <= cutoff
                ]
                for k in expired_keys:
                    self._buckets.pop(k, None)
                while len(self._buckets) > self.max_keys:
                    self._buckets.popitem(last=False)
            return True

    def check(self, key: str) -> None:
        if not self.allow(key):
            raise LocalArtifactsError(
                ErrorCode.RATE_LIMITED,
                "Wake rate limit exceeded. Please wait before submitting again.",
                details={"limit_per_window": self.max_events, "window_ms": self.window_ms},
            )
