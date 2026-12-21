"""Tests for Agent/Admin/Bridge/Browser authentication, CSRF protection, rate limiting, and REST API."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, Request
from fastapi.testclient import TestClient

from local_artifacts import __version__
from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import AuthMode, ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import media_token_bucket_expiry, sign_media_token
from local_artifacts.server.app import AUTH_SESSION_MAX_BODY_BYTES, create_app
from local_artifacts.server.auth import (
    BROWSER_SESSION_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SlidingWindowRateLimiter,
    authenticate_browser_request,
    authenticate_media_request,
    issue_browser_session_cookie,
    issue_csrf_token,
    media_token_remaining_ttl_sec,
    verify_browser_csrf,
)
from local_artifacts.server.main import main as server_main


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


def _make_app(cfg: ServerConfig, clock: FakeClock, browser_factory=_make_test_browser_router):
    return create_app(
        cfg,
        clock=clock,
        browser_router_factory=browser_factory,
        extra_allowed_hosts=["testserver"],
    )


def test_agent_admin_api_and_validation_envelope(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    app = _make_app(server_config, fake_clock)
    with TestClient(app) as client:
        # Unauthenticated health endpoint is minimized to {ok, version}
        h = client.get("/api/v1/health")
        assert h.status_code == 200
        assert h.json() == {"ok": True, "version": __version__}

        # Authenticated health endpoint returns full diagnostics
        h_auth = client.get("/api/v1/health", headers=agent_headers)
        assert h_auth.status_code == 200
        h_json = h_auth.json()
        assert h_json["ok"] is True
        assert h_json["version"] == __version__
        assert "sqlite_version" in h_json
        assert "connected_bridges" in h_json
        assert "stream_cursor" in h_json
        assert "server_time_ms" in h_json

        # Missing auth -> 401 UNAUTHORIZED envelope (even on invalid body -> pre-body auth!)
        r_unauth = client.get("/api/v1/artifacts")
        assert r_unauth.status_code == 401
        assert r_unauth.json()["error"]["code"] == ErrorCode.UNAUTHORIZED.value

        r_unauth_post = client.post("/api/v1/artifacts", json={"title": ""})
        assert r_unauth_post.status_code == 401
        assert r_unauth_post.json()["error"]["code"] == ErrorCode.UNAUTHORIZED.value

        # Validation error -> 400 INVALID_REQUEST envelope (no 500 on ValueError ctx!)
        r_bad = client.post("/api/v1/artifacts", headers=agent_headers, json={"title": ""})
        assert r_bad.status_code == 400
        assert r_bad.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value

        # Custom Pydantic validator ValueError -> 400 (jsonable_encoder include_context=False)
        r_bad_val = client.post(
            "/api/v1/artifacts",
            headers=agent_headers,
            json={
                "title": "Bad Session",
                "html": "<p>x</p>",
                "harness": "hermes",
                "session_id": "-evil-flag",
            },
        )
        assert r_bad_val.status_code == 400
        assert r_bad_val.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value

        # Unsupported library -> 422 UNSUPPORTED_LIBRARY
        r_bad_lib = client.post(
            "/api/v1/artifacts",
            headers=agent_headers,
            json={
                "title": "Bad Lib",
                "html": "<p>x</p>",
                "harness": "standalone",
                "libraries": ["nonexistent-lib"],
            },
        )
        assert r_bad_lib.status_code == 422
        assert r_bad_lib.json()["error"]["code"] == ErrorCode.UNSUPPORTED_LIBRARY.value

        # Unknown 404 route -> INVALID_REQUEST (not ARTIFACT_NOT_FOUND)
        r_unknown = client.get("/api/v1/does-not-exist", headers=agent_headers)
        assert r_unknown.status_code == 404
        assert r_unknown.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value

        # Publish with Idempotency-Key
        hdrs = {**agent_headers, "Idempotency-Key": "pub-key-1"}
        body = {"title": "Hello", "html": "<p>hi</p>", "harness": "standalone"}
        r1 = client.post("/api/v1/artifacts", headers=hdrs, json=body)
        assert r1.status_code == 201
        art_id = r1.json()["artifact_id"]
        r2 = client.post("/api/v1/artifacts", headers=hdrs, json=body)
        assert r2.status_code == 200
        assert r2.headers.get("X-Idempotency-Replayed") == "true"
        assert art_id == r2.json()["artifact_id"]

        # Conflict on reused Idempotency-Key with different payload
        r_conflict = client.post("/api/v1/artifacts", headers=hdrs, json={**body, "title": "Other"})
        assert r_conflict.status_code == 409
        assert r_conflict.json()["error"]["code"] == ErrorCode.IDEMPOTENCY_CONFLICT.value

        # DELETE with Idempotency-Key returns deleted=True and replays 200 instead of 404
        del_hdrs = {**agent_headers, "Idempotency-Key": "del-key-1"}
        d1 = client.delete(f"/api/v1/artifacts/{art_id}", headers=del_hdrs)
        assert d1.status_code == 200
        assert d1.json() == {"ok": True, "artifact_id": art_id, "deleted": True}
        d2 = client.delete(f"/api/v1/artifacts/{art_id}", headers=del_hdrs)
        assert d2.status_code == 200
        assert d2.headers.get("X-Idempotency-Replayed") == "true"
        assert d2.json() == {"ok": True, "artifact_id": art_id, "deleted": True}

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
    app = _make_app(server_config, fake_clock)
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


def test_tailscale_wildcard_allowlist_and_session_cookie_rotation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg_wild = server_config.model_copy(update={"allowed_tailscale_users": ["*"]})
    with caplog.at_level("WARNING"):
        app = _make_app(cfg_wild, fake_clock)
    assert any("wildcard '*'" in rec.message for rec in caplog.records)
    with TestClient(app) as client:
        r = client.get(
            "/test-browser/whoami",
            headers={"Tailscale-User-Login": "anyone@example.com"},
        )
        assert r.status_code == 200

    # Rotating browser_token invalidates previously signed session cookies
    cfg_b1 = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY, "browser_token": "tok-v1"})
    cookie = issue_browser_session_cookie(cfg_b1, fake_clock)
    cfg_b2 = cfg_b1.model_copy(update={"browser_token": "tok-v2"})
    app2 = _make_app(cfg_b2, fake_clock)
    with TestClient(app2) as client:
        client.cookies.set(BROWSER_SESSION_COOKIE_NAME, cookie)
        r_stale = client.get("/test-browser/whoami")
        assert r_stale.status_code == 401


def test_bearer_only_browser_auth_never_accepts_agent_or_bridge_tokens(
    server_config: ServerConfig, fake_clock: FakeClock
) -> None:
    cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    app = _make_app(cfg, fake_clock)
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
    limiter = SlidingWindowRateLimiter(max_events=2, window_ms=10_000, clock=fake_clock, max_keys=3)
    limiter.check("art_1")
    limiter.check("art_1")
    try:
        limiter.check("art_1")
        raise AssertionError("Expected RATE_LIMITED error")
    except LocalArtifactsError as exc:
        assert exc.code == ErrorCode.RATE_LIMITED

    # Different key is independent
    limiter.check("art_2")

    # LRU cap bounds memory even when all keys are active
    limiter.check("art_3")
    limiter.check("art_4")
    assert len(limiter._buckets) <= 3

    # After window slides past first event, allowed again
    fake_clock.advance_ms(10_001)
    limiter.check("art_1")


def test_duplicate_bridge_token_conflict_and_trusted_host(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    admin_headers: dict[str, str],
) -> None:
    # Production app MUST reject 'testserver' Host header!
    prod_app = create_app(server_config, clock=fake_clock, browser_router_factory=_make_test_browser_router)
    with TestClient(prod_app) as client:
        r_ts = client.get("/api/v1/health")
        assert r_ts.status_code == 400
        # IPv6 loopback with port MUST be allowed
        r_v6 = client.get("/api/v1/health", headers={"Host": "[::1]:8195"})
        assert r_v6.status_code == 200

    app = _make_app(server_config, fake_clock)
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


async def test_streaming_body_size_limit_pre_auth_h2(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
) -> None:
    app = _make_app(server_config, fake_clock)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8195") as client:
        # 1. Oversized Content-Length on /api/v1/browser/auth/session (> 4 KiB) -> 413
        r_sess = await client.post(
            "/api/v1/browser/auth/session",
            content=b"a" * (AUTH_SESSION_MAX_BODY_BYTES + 100),
            headers={"Content-Type": "application/json"},
        )
        assert r_sess.status_code == 413
        assert r_sess.json()["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value

        # 2. Unauthenticated oversized chunked body -> 401 BEFORE reading body chunks
        unauth_chunks = 0

        async def unauth_chunk_gen():
            nonlocal unauth_chunks
            for _ in range(4):
                unauth_chunks += 1
                yield b"x" * (1024 * 1024)

        r_unauth_chunk = await client.post(
            "/api/v1/artifacts",
            content=unauth_chunk_gen(),
            headers={"Content-Type": "application/json"},
        )
        assert r_unauth_chunk.status_code == 401
        assert unauth_chunks == 0

        # 3. Authenticated oversized chunked body (> 5 MiB) -> 413 before buffering whole payload
        async def auth_chunk_gen():
            for _ in range(6):
                yield b"x" * (1024 * 1024)

        r_chunk = await client.post(
            "/api/v1/artifacts",
            content=auth_chunk_gen(),
            headers=agent_headers,
        )
        assert r_chunk.status_code == 413
        assert r_chunk.json()["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value


def test_per_client_scoped_agent_token_m2(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(
        update={
            "client_agent_tokens": {
                "workstation-a": "scoped-agent-a",
                "workstation-b": "scoped-agent-b",
            }
        }
    )
    app = _make_app(cfg, fake_clock)
    hdr_a = {"Authorization": "Bearer scoped-agent-a", "Content-Type": "application/json"}
    hdr_b = {"Authorization": "Bearer scoped-agent-b", "Content-Type": "application/json"}

    with TestClient(app) as client:
        # Client A cannot publish claiming origin_client_id=workstation-b
        r_spoof = client.post(
            "/api/v1/artifacts",
            headers=hdr_a,
            json={
                "title": "Spoof",
                "html": "<p>s</p>",
                "harness": "standalone",
                "origin_client_id": "workstation-b",
            },
        )
        assert r_spoof.status_code == 403
        assert r_spoof.json()["error"]["code"] == ErrorCode.FORBIDDEN_USER.value

        # Client A publishes its own artifact
        r_a = client.post(
            "/api/v1/artifacts",
            headers=hdr_a,
            json={
                "title": "Art A",
                "html": "<p>a</p>",
                "harness": "standalone",
                "origin_client_id": "workstation-a",
            },
        )
        assert r_a.status_code == 201
        art_a = r_a.json()["artifact_id"]

        # Client B list does not include Art A and direct access returns 403
        list_b = client.get("/api/v1/artifacts", headers=hdr_b)
        assert list_b.status_code == 200
        assert all(item["artifact_id"] != art_a for item in list_b.json()["items"])

        assert client.get(f"/api/v1/artifacts/{art_a}", headers=hdr_b).status_code == 403
        assert (
            client.patch(f"/api/v1/artifacts/{art_a}", headers=hdr_b, json={"title": "Nope"}).status_code
            == 403
        )
        assert (
            client.post(f"/api/v1/artifacts/{art_a}/reply", headers=hdr_b, json={"message": "nope"}).status_code
            == 403
        )
        assert client.post(f"/api/v1/artifacts/{art_a}/close", headers=hdr_b, json={}).status_code == 403
        assert client.delete(f"/api/v1/artifacts/{art_a}", headers=hdr_b).status_code == 403

        # Global agent token retains full single-user access
        assert client.get(f"/api/v1/artifacts/{art_a}", headers=agent_headers).status_code == 200

        # Scoped-client DELETE with Idempotency-Key replays 200 instead of 404
        del_hdr_a = {**hdr_a, "Idempotency-Key": "scoped-del-1"}
        da1 = client.delete(f"/api/v1/artifacts/{art_a}", headers=del_hdr_a)
        assert da1.status_code == 200
        assert da1.json() == {"ok": True, "artifact_id": art_a, "deleted": True}
        da2 = client.delete(f"/api/v1/artifacts/{art_a}", headers=del_hdr_a)
        assert da2.status_code == 200
        assert da2.headers.get("X-Idempotency-Replayed") == "true"
        assert da2.json() == {"ok": True, "artifact_id": art_a, "deleted": True}

        # Another client reusing same Idempotency-Key does not receive client A's replay
        del_hdr_b = {**hdr_b, "Idempotency-Key": "scoped-del-1"}
        assert client.delete(f"/api/v1/artifacts/{art_a}", headers=del_hdr_b).status_code == 404


def test_env_client_agent_token_respects_bridge_revocation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    admin_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(
        update={
            "bridge_tokens": {"ws-rev": "br-tok-rev"},
            "client_agent_tokens": {"ws-rev": "env-agent-rev"},
        }
    )
    app = _make_app(cfg, fake_clock)
    hdr = {"Authorization": "Bearer env-agent-rev", "Content-Type": "application/json"}
    with TestClient(app) as client:
        assert client.get("/api/v1/artifacts", headers=hdr).status_code == 200
        r_rev = client.post("/api/v1/admin/bridge-clients/ws-rev/revoke", headers=admin_headers)
        assert r_rev.status_code == 200
        assert r_rev.json()["revoked"] is True
        # Env-sourced client_agent_token must now be rejected with 401
        assert client.get("/api/v1/artifacts", headers=hdr).status_code == 401


def test_server_main_env_file_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "env_source.db"
    backup_file = tmp_path / "env_backup.db"
    env_file = tmp_path / "server.env"
    env_file.write_text(f'LOCAL_ARTIFACTS_DB_PATH="{db_file}"\n', encoding="utf-8")
    monkeypatch.delenv("LOCAL_ARTIFACTS_DB_PATH", raising=False)

    rc = server_main(["--env-file", str(env_file), "--backup", str(backup_file)])
    assert rc == 0
    assert backup_file.exists()
    with sqlite3.connect(str(backup_file)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_media_auth_isolation_and_revoke_client_id_validation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    admin_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    now_sec = fake_clock.now_ms() // 1000
    exp = media_token_bucket_expiry(now_sec=now_sec, ttl_sec=600, bucket_sec=300)
    mt = sign_media_token(cfg.csrf_secret, "art_alpha", expires_at_sec=exp, extra_secret=cfg.browser_token)

    class _Req:
        def __init__(self, headers=None, cookies=None, query_params=None) -> None:
            self.headers = headers or {}
            self.cookies = cookies or {}
            self.query_params = query_params or {}

    assert (
        authenticate_media_request(
            _Req(query_params={"mt": mt}),  # type: ignore[arg-type]
            cfg,
            "art_alpha",
            clock=fake_clock,
        )
        == "media_token"
    )
    assert media_token_remaining_ttl_sec(mt, now_sec=now_sec) == exp - now_sec

    with pytest.raises(LocalArtifactsError) as exc_cross:
        authenticate_media_request(
            _Req(query_params={"mt": mt}),  # type: ignore[arg-type]
            cfg,
            "art_beta",
            clock=fake_clock,
        )
    assert exc_cross.value.code == ErrorCode.UNAUTHORIZED

    with pytest.raises(LocalArtifactsError) as exc_agent:
        authenticate_media_request(
            _Req(headers={"Authorization": f"Bearer {cfg.agent_token}"}),  # type: ignore[arg-type]
            cfg,
            "art_alpha",
            clock=fake_clock,
        )
    assert exc_agent.value.code == ErrorCode.UNAUTHORIZED

    app = _make_app(server_config, fake_clock)
    with TestClient(app) as client:
        r_bad = client.post(
            "/api/v1/admin/bridge-clients/-bad-flag/revoke",
            headers=admin_headers,
        )
        assert r_bad.status_code == 400
        assert r_bad.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value
