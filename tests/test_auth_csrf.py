"""Tests for Agent/Admin/Bridge/Browser authentication, CSRF protection, rate limiting, and REST API."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.testclient import TestClient
from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import AuthMode, ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.server.app import create_app
from local_artifacts.server.auth import (
    BROWSER_SESSION_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SlidingWindowRateLimiter,
    authenticate_browser_request,
    issue_browser_session_cookie,
    issue_csrf_token,
    verify_browser_csrf,
)


def _make_test_browser_router(deps: BrowserDeps) -> APIRouter:
    router = APIRouter(prefix="/test-browser")

    @router.get("/whoami")
    async def whoami(request: Request):
        subject = authenticate_browser_request(request, deps.config, deps.clock)
        csrf = issue_csrf_token(deps.config, subject, deps.clock)
        return {"subject": subject, "csrf": csrf}

    @router.post("/mutate")
    async def mutate(request: Request):
        subject = authenticate_browser_request(request, deps.config, deps.clock)
        verify_browser_csrf(request, deps.config, subject, deps.clock)
        return {"ok": True, "subject": subject}

    return router


def test_agent_admin_api_and_validation_envelope(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    app = create_app(server_config, clock=fake_clock, browser_router_factory=_make_test_browser_router)
    with TestClient(app) as client:
        # Unauthenticated health endpoint
        h = client.get("/api/v1/health")
        assert h.status_code == 200
        assert h.json()["ok"] is True

        # Missing auth -> 401 UNAUTHORIZED envelope
        r_unauth = client.get("/api/v1/artifacts")
        assert r_unauth.status_code == 401
        assert r_unauth.json()["error"]["code"] == ErrorCode.UNAUTHORIZED.value

        # Validation error -> 400 INVALID_REQUEST envelope
        r_bad = client.post("/api/v1/artifacts", headers=agent_headers, json={"title": ""})
        assert r_bad.status_code == 400
        assert r_bad.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value

        # Publish with Idempotency-Key
        hdrs = {**agent_headers, "Idempotency-Key": "pub-key-1"}
        body = {"title": "Hello", "html": "<p>hi</p>", "harness": "standalone"}
        r1 = client.post("/api/v1/artifacts", headers=hdrs, json=body)
        assert r1.status_code == 201
        r2 = client.post("/api/v1/artifacts", headers=hdrs, json=body)
        assert r2.status_code == 200
        assert r2.headers.get("X-Idempotency-Replayed") == "true"
        assert r1.json()["artifact_id"] == r2.json()["artifact_id"]

        # Conflict on reused Idempotency-Key with different payload
        r_conflict = client.post("/api/v1/artifacts", headers=hdrs, json={**body, "title": "Other"})
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error"]["code"] == ErrorCode.IDEMPOTENCY_CONFLICT.value

        # Admin endpoint rejects agent token
        r_admin_fail = client.post(
            "/api/v1/admin/bridge-clients",
            headers=agent_headers,
            json={"client_id": "new-node"},
        )
        assert r_admin_fail.status_code == 401

        # Admin registers new bridge client
        r_admin_ok = client.post(
            "/api/v1/admin/bridge-clients",
            headers=admin_headers,
            json={"client_id": "new-node"},
        )
        assert r_admin_ok.status_code == 201
        assert r_admin_ok.json()["client_id"] == "new-node"
        assert len(r_admin_ok.json()["token"]) >= 20


def test_tailscale_header_no_display_name_fallback_and_csrf(
    server_config: ServerConfig, fake_clock: FakeClock
) -> None:
    app = create_app(server_config, clock=fake_clock, browser_router_factory=_make_test_browser_router)
    with TestClient(app) as client:
        # Tailscale-User-Name MUST NOT be accepted as fallback
        r_name_only = client.get(
            "/test-browser/whoami",
            headers={"Tailscale-User-Name": "alice@example.com"},
        )
        assert r_name_only.status_code == 401

        # Wrong user rejected with 403 FORBIDDEN_USER
        r_wrong = client.get(
            "/test-browser/whoami",
            headers={"Tailscale-User-Login": "mallory@example.com"},
        )
        assert r_wrong.status_code == 403
        assert r_wrong.json()["error"]["code"] == ErrorCode.FORBIDDEN_USER.value

        # Allowed user succeeds and receives HMAC CSRF token
        r_ok = client.get(
            "/test-browser/whoami",
            headers={"Tailscale-User-Login": "Alice@Example.com"},
        )
        assert r_ok.status_code == 200
        csrf = r_ok.json()["csrf"]
        assert csrf

        # Missing CSRF token -> 403 FORBIDDEN_CSRF
        r_nocsrf = client.post(
            "/test-browser/mutate",
            headers={
                "Tailscale-User-Login": "alice@example.com",
                "Origin": "https://artifacts.example.ts.net",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_nocsrf.status_code == 403
        assert r_nocsrf.json()["error"]["code"] == ErrorCode.FORBIDDEN_CSRF.value

        # Wrong Origin -> 403 FORBIDDEN_CSRF
        r_origin = client.post(
            "/test-browser/mutate",
            headers={
                "Tailscale-User-Login": "alice@example.com",
                "Origin": "https://evil.example.com",
                "Sec-Fetch-Site": "same-origin",
                CSRF_HEADER_NAME: csrf,
            },
        )
        assert r_origin.status_code == 403

        # Cross-site Sec-Fetch-Site -> 403 FORBIDDEN_CSRF
        r_sfs = client.post(
            "/test-browser/mutate",
            headers={
                "Tailscale-User-Login": "alice@example.com",
                "Origin": "https://artifacts.example.ts.net",
                "Sec-Fetch-Site": "cross-site",
                CSRF_HEADER_NAME: csrf,
            },
        )
        assert r_sfs.status_code == 403

        # Valid Origin + Sec-Fetch-Site + CSRF -> 200
        r_pass = client.post(
            "/test-browser/mutate",
            headers={
                "Tailscale-User-Login": "alice@example.com",
                "Origin": "https://artifacts.example.ts.net",
                "Sec-Fetch-Site": "same-origin",
                CSRF_HEADER_NAME: csrf,
            },
        )
        assert r_pass.status_code == 200

        # Expired CSRF token rejected after TTL
        fake_clock.advance_ms((server_config.csrf_ttl_sec + 10) * 1000)
        r_exp = client.post(
            "/test-browser/mutate",
            headers={
                "Tailscale-User-Login": "alice@example.com",
                "Origin": "https://artifacts.example.ts.net",
                "Sec-Fetch-Site": "same-origin",
                CSRF_HEADER_NAME: csrf,
            },
        )
        assert r_exp.status_code == 403


def test_bearer_only_browser_auth_never_accepts_agent_or_bridge_tokens(
    server_config: ServerConfig, fake_clock: FakeClock
) -> None:
    cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    app = create_app(cfg, clock=fake_clock, browser_router_factory=_make_test_browser_router)
    with TestClient(app) as client:
        # Agent token MUST NOT work on browser endpoint
        r_agent = client.get(
            "/test-browser/whoami",
            headers={"Authorization": f"Bearer {cfg.agent_token}"},
        )
        assert r_agent.status_code == 401

        # Bridge token MUST NOT work on browser endpoint
        r_bridge = client.get(
            "/test-browser/whoami",
            headers={"Authorization": "Bearer test-bridge-token-1"},
        )
        assert r_bridge.status_code == 401

        # Browser token works
        r_browser = client.get(
            "/test-browser/whoami",
            headers={"Authorization": f"Bearer {cfg.browser_token}"},
        )
        assert r_browser.status_code == 200

        # Signed session cookie works
        cookie = issue_browser_session_cookie(cfg, fake_clock)
        client.cookies.set(BROWSER_SESSION_COOKIE_NAME, cookie)
        r_cookie = client.get("/test-browser/whoami")
        assert r_cookie.status_code == 200


def test_sliding_window_rate_limiter(fake_clock: FakeClock) -> None:
    limiter = SlidingWindowRateLimiter(max_events=2, window_ms=10_000, clock=fake_clock)
    limiter.check("art_1")
    limiter.check("art_1")
    try:
        limiter.check("art_1")
        raise AssertionError("Expected RATE_LIMITED error")
    except LocalArtifactsError as exc:
        assert exc.code == ErrorCode.RATE_LIMITED

    # Different key is independent
    limiter.check("art_2")

    # After window slides past first event, allowed again
    fake_clock.advance_ms(10_001)
    limiter.check("art_1")


def test_duplicate_bridge_token_conflict_and_trusted_host(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    admin_headers: dict[str, str],
) -> None:
    app = create_app(server_config, clock=fake_clock, browser_router_factory=_make_test_browser_router)
    with TestClient(app) as client:
        # Register same token on a second client_id -> 409 CLIENT_ID_CONFLICT
        r_dup = client.post(
            "/api/v1/admin/bridge-clients",
            headers=admin_headers,
            json={"client_id": "workstation-dup", "token": "test-bridge-token-1"},
        )
        assert r_dup.status_code == 409
        assert r_dup.json()["error"]["code"] == ErrorCode.CLIENT_ID_CONFLICT.value

        # Spoofed Host header rejected by TrustedHostMiddleware
        r_host = client.get("/api/v1/health", headers={"Host": "evil.attacker.example"})
        assert r_host.status_code == 400

        # Configured public hostname allowed
        r_ok = client.get("/api/v1/health", headers={"Host": "artifacts.example.ts.net"})
        assert r_ok.status_code == 200
