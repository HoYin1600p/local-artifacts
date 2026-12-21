"""Unit tests for browser routes, auth/CSRF, vendor serving, and zero-gap SSE."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import (
    DEFAULT_LIVE_STATE_WRITE_LIMIT_PER_MIN,
    AuthMode,
    DeliveryStatus,
    ErrorCode,
    EventType,
    Harness,
    LifecycleStatus,
    PushMode,
    WorkflowStatus,
)
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    ArtifactFullResponse,
    ArtifactListResponse,
    ArtifactMediaRecord,
    ArtifactSummary,
    BrowserEventCreateRequest,
    BrowserEventResponse,
    BrowserRetryDeliveryRequest,
    ChangeLogEntry,
    DeliveryRecord,
    FallbackTarget,
)
from local_artifacts.core.protocol import SSE_MEDIA_CHANGED
from local_artifacts.core.security import (
    rfc7396_merge_patch,
    sign_csrf_token,
    verify_media_token,
)
from local_artifacts.server.auth import SlidingWindowRateLimiter
from local_artifacts.server.pubsub import InMemoryEventBus
from local_artifacts.server.routes_browser import create_browser_router
from local_artifacts.server.sandbox import load_vendor_manifest


class FakePubSub:
    def __init__(self) -> None:
        self.queues: list[tuple[str | None, asyncio.Queue[ChangeLogEntry]]] = []
        self.events: list[str] = []

    def subscribe_queue(self, artifact_id: str | None = None) -> asyncio.Queue[ChangeLogEntry]:
        q: asyncio.Queue[ChangeLogEntry] = asyncio.Queue()
        self.queues.append((artifact_id, q))
        self.events.append("subscribe")
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[ChangeLogEntry]) -> None:
        self.queues = [(aid, existing) for aid, existing in self.queues if existing is not q]

    def publish(self, entry: ChangeLogEntry) -> None:
        for aid, q in list(self.queues):
            if aid is None or entry.artifact_id is None or aid == entry.artifact_id:
                q.put_nowait(entry)


class FakeBridgeRegistry:
    def __init__(self, online: set[str] | None = None) -> None:
        self.online = set(online or set())

    def is_client_online(self, client_id: str) -> bool:
        return client_id in self.online

    def connected_clients(self) -> list[str]:
        return sorted(self.online)


class FakeChangeLog:
    def __init__(self, pubsub: Any) -> None:
        self.pubsub = pubsub
        self.entries: list[ChangeLogEntry] = []
        self.expired = False
        self.on_read_hook: Any = None

    async def current_cursor(self) -> int:
        return self.entries[-1].change_seq if self.entries else 0

    async def read_changes_after(
        self,
        after_seq: int,
        *,
        artifact_id: str | None = None,
        limit: int = 200,
    ) -> tuple[list[ChangeLogEntry], bool]:
        if hasattr(self.pubsub, "events"):
            self.pubsub.events.append("read_changes_after")
        if self.on_read_hook is not None:
            self.on_read_hook()
        if self.expired:
            return [], True
        out = [
            e
            for e in self.entries
            if e.change_seq > after_seq and (not artifact_id or e.artifact_id == artifact_id)
        ]
        return out[:limit], False


class FakeArtifactRepo:
    """Test double aligned with ``server/db.py`` state/version/mutation contracts."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.summary = ArtifactSummary(
            artifact_id="art_demo",
            url="https://artifacts.example.ts.net/a/art_demo",
            title="Demo Artifact",
            description="Test artifact",
            lifecycle_status=LifecycleStatus.ACTIVE,
            workflow_status=WorkflowStatus.WAITING_FOR_INPUT,
            latest_delivery_status=None,
            display_badge="waiting_for_input",
            push_mode=PushMode.EXPLICIT_SUBMIT,
            debounce_ms=2000,
            version=1,
            harness=Harness.HERMES,
            session_id="sess_1",
            origin_client_id="workstation-1",
            created_at_ms=clock.now_ms(),
            updated_at_ms=clock.now_ms(),
        )
        self.html = "<h1>Hello __LA_FRAME_NONCE__</h1><script>window.OK=1;</script>"
        self.draft_state: dict[str, Any] = {"name": "Alice"}
        self.state_revision = 0
        self.last_mutation_id: str | None = None
        self.deleted_ids: list[str] = []
        self.include_events_calls: list[bool] = []
        self.media: list[ArtifactMediaRecord] = []
        self.stream_cursor: int = 0
        self.latest_delivery: DeliveryRecord | None = DeliveryRecord(
            delivery_id="del_secret_check",
            event_id="evt_0",
            seq=1,
            artifact_id="art_demo",
            binding_id="bind_1",
            target_client_id="workstation-1",
            harness=Harness.HERMES,
            session_id="sess_1",
            fallback_target=FallbackTarget(
                project_id="proj_1",
                cwd="/srv/private-workstation/secret-repo",
                on_closed="exec_fallback",
            ),
            status=DeliveryStatus.DELIVERED,
            next_attempt_at_ms=clock.now_ms(),
            created_at_ms=clock.now_ms(),
            updated_at_ms=clock.now_ms(),
        )

    def _require(self, artifact_id: str) -> None:
        if artifact_id != self.summary.artifact_id:
            raise LocalArtifactsError(
                ErrorCode.ARTIFACT_NOT_FOUND,
                f"Artifact {artifact_id!r} not found.",
            )

    async def list_artifacts(self, **kwargs: Any) -> ArtifactListResponse:
        return ArtifactListResponse(items=[self.summary], stream_cursor=self.stream_cursor)

    async def get_artifact(
        self,
        artifact_id: str,
        *,
        public_base_url: str,
        include_html: bool = False,
        version: int | None = None,
        include_events: bool = True,
        events_limit: int = 20,
    ) -> ArtifactFullResponse:
        self._require(artifact_id)
        self.include_events_calls.append(include_events)
        return ArtifactFullResponse(
            artifact=self.summary,
            html=self.html if include_html else None,
            libraries=["chartjs"],
            state_schema_version=1,
            draft_state=dict(self.draft_state),
            last_submitted_state={},
            state_revision=self.state_revision,
            latest_delivery=self.latest_delivery,
            versions=[self.summary.version],
            media=list(self.media),
            stream_cursor=self.stream_cursor,
        )

    def _save_common(
        self,
        artifact_id: str,
        *,
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        compute_new_state: Any,
    ) -> dict[str, Any]:
        self._require(artifact_id)
        if self.last_mutation_id and self.last_mutation_id == mutation_id:
            return {
                "ok": True,
                "state": dict(self.draft_state),
                "state_revision": self.state_revision,
                "artifact_version": self.summary.version,
                "deduplicated": True,
            }
        if artifact_version != self.summary.version:
            raise LocalArtifactsError(
                ErrorCode.VERSION_CONFLICT,
                f"Artifact version mismatch: expected {self.summary.version}, got {artifact_version}.",
            )
        if expected_revision != self.state_revision:
            raise LocalArtifactsError(
                ErrorCode.STATE_CONFLICT,
                f"State revision conflict: expected {self.state_revision}, got {expected_revision}.",
            )
        self.draft_state = compute_new_state(dict(self.draft_state))
        self.state_revision += 1
        self.last_mutation_id = mutation_id
        return {
            "ok": True,
            "state": dict(self.draft_state),
            "state_revision": self.state_revision,
            "artifact_version": self.summary.version,
            "deduplicated": False,
        }

    async def replace_draft_state(
        self,
        artifact_id: str,
        *,
        state: dict[str, Any],
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        actor: str = "",
    ) -> dict[str, Any]:
        return self._save_common(
            artifact_id,
            expected_revision=expected_revision,
            artifact_version=artifact_version,
            mutation_id=mutation_id,
            compute_new_state=lambda _cur: dict(state),
        )

    async def patch_draft_state(
        self,
        artifact_id: str,
        *,
        patch: dict[str, Any],
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        actor: str = "",
    ) -> dict[str, Any]:
        return self._save_common(
            artifact_id,
            expected_revision=expected_revision,
            artifact_version=artifact_version,
            mutation_id=mutation_id,
            compute_new_state=lambda cur: rfc7396_merge_patch(cur, patch),
        )

    async def reset_draft_state(self, artifact_id: str, *, hard: bool = False, actor: str = "") -> dict[str, Any]:
        self._require(artifact_id)
        self.draft_state = {}
        self.state_revision += 1
        return {
            "ok": True,
            "state": {},
            "state_revision": self.state_revision,
            "artifact_version": self.summary.version,
        }

    async def submit_browser_event(
        self,
        artifact_id: str,
        req: BrowserEventCreateRequest,
        *,
        actor: str = "",
    ) -> BrowserEventResponse:
        self._require(artifact_id)
        self.state_revision += 1
        return BrowserEventResponse(
            event_id="evt_1",
            delivery_id="del_1",
            state_revision=self.state_revision,
            workflow_status=WorkflowStatus.PENDING_AGENT,
            latest_delivery_status=DeliveryStatus.QUEUED,
        )

    async def retry_delivery(
        self,
        artifact_id: str,
        req: BrowserRetryDeliveryRequest,
        *,
        actor: str = "",
    ) -> DeliveryRecord:
        self._require(artifact_id)
        now = self.clock.now_ms()
        return DeliveryRecord(
            delivery_id=req.delivery_id,
            event_id="evt_1",
            seq=1,
            artifact_id=artifact_id,
            binding_id="bind_1",
            target_client_id="workstation-1",
            harness=Harness.HERMES,
            session_id="sess_1",
            status=DeliveryStatus.QUEUED,
            next_attempt_at_ms=now,
            created_at_ms=now,
            updated_at_ms=now,
        )

    async def archive_artifact(
        self,
        artifact_id: str,
        *,
        archived: bool,
        public_base_url: str,
        actor: str = "",
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]:
        self._require(artifact_id)
        self.summary = self.summary.model_copy(
            update={"lifecycle_status": LifecycleStatus.ARCHIVED if archived else LifecycleStatus.ACTIVE}
        )
        return self.summary, False

    async def delete_artifact(self, artifact_id: str, *, actor: str = "") -> None:
        self._require(artifact_id)
        self.deleted_ids.append(artifact_id)


def _make_app(
    config: ServerConfig,
    clock: FakeClock,
    *,
    pubsub: Any = None,
    rate_limiter: SlidingWindowRateLimiter | None = None,
) -> tuple[FastAPI, FakeArtifactRepo, FakeChangeLog, Any, FakeBridgeRegistry]:
    bus = pubsub if pubsub is not None else FakePubSub()
    changelog = FakeChangeLog(bus)
    bridges = FakeBridgeRegistry(online={"workstation-1"})
    repo = FakeArtifactRepo(clock)
    limiter = rate_limiter or SlidingWindowRateLimiter(config.wake_rate_limit_per_min, clock=clock)
    deps = BrowserDeps(
        config=config,
        clock=clock,
        repo=repo,  # type: ignore[arg-type]
        changelog=changelog,
        bridges=bridges,
        pubsub=bus,
        rate_limiter=limiter,
    )
    app = FastAPI()

    @app.exception_handler(LocalArtifactsError)
    async def handle_la_error(_req: Any, exc: LocalArtifactsError) -> JSONResponse:
        return JSONResponse(exc.to_envelope(), status_code=exc.status_code)

    app.include_router(create_browser_router(deps))
    return app, repo, changelog, bus, bridges


async def test_vendor_route_allowlist_head_and_favicon(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    app, *_ = _make_app(server_config, fake_clock)
    manifest = load_vendor_manifest()
    chart_name = manifest.libraries["chartjs"].filename

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        ok = await client.get(f"/vendor/{chart_name}")
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "*"
        assert ok.headers["cross-origin-resource-policy"] == "cross-origin"
        assert "immutable" in ok.headers["cache-control"]

        head_ok = await client.head(f"/vendor/{chart_name}")
        assert head_ok.status_code == 200
        assert "immutable" in head_ok.headers["cache-control"]

        fav = await client.get("/favicon.ico")
        assert fav.status_code == 200
        assert fav.headers["content-type"].startswith("image/svg+xml")
        assert "immutable" in fav.headers["cache-control"]

        bad = await client.get("/vendor/vendor-manifest.json")
        assert bad.status_code == 404
        traversal = await client.get("/vendor/..%2F..%2Fpyproject.toml")
        assert traversal.status_code in {400, 404}


async def test_tailscale_header_no_display_name_fallback(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    app, *_ = _make_app(server_config, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        r1 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Name": "alice@example.com"})
        assert r1.status_code == 401

        r2 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Login": "mallory@example.com"})
        assert r2.status_code == 403

        r3 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Login": "alice@example.com"})
        assert r3.status_code == 200
        assert r3.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in r3.headers["content-security-policy"]
        body = r3.json()
        assert body["items"][0]["bridge_online"] is True


async def test_strict_csp_on_hub_and_viewer_csp_plus_mutations(
    server_config: ServerConfig, fake_clock: FakeClock
) -> None:
    app, repo, *_ = _make_app(server_config, fake_clock)
    csrf = sign_csrf_token(server_config.csrf_secret, "ts:alice@example.com", issued_at_sec=fake_clock.now_ms() // 1000)
    headers = {
        "Tailscale-User-Login": "alice@example.com",
        "Origin": server_config.public_origin,
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
        "X-Artifact-CSRF": csrf,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        # Hub uses strict CSP without 'unsafe-inline'.
        hub = await client.get("/", headers={"Tailscale-User-Login": "alice@example.com"})
        assert hub.status_code == 200
        assert "'unsafe-inline'" not in hub.headers["content-security-policy"]
        assert "script-src 'self'" in hub.headers["content-security-policy"]
        assert "/static/host-common.js" in hub.text
        assert "/static/host-hub.js" in hub.text

        # Title containing template token must render literally (no re-expansion)
        repo.summary = repo.summary.model_copy(update={"title": "Demo {{HOST_CONFIG_JSON}}"})
        page = await client.get("/a/art_demo", headers={"Tailscale-User-Login": "alice@example.com"})
        assert page.status_code == 200
        assert "Demo {{HOST_CONFIG_JSON}}" in page.text
        assert 'sandbox="allow-scripts allow-forms"' in page.text
        assert 'allow="fullscreen"' in page.text
        assert "allowfullscreen" in page.text
        assert 'id="la-lightbox"' in page.text
        assert "allow-same-origin" not in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert f"img-src 'self' data: blob: {server_config.public_origin}/vendor/ {server_config.public_origin}/media/art_demo/;" in page.headers["content-security-policy"]
        assert f"media-src 'self' data: blob: {server_config.public_origin}/media/art_demo/;" in page.headers["content-security-policy"]
        assert "/static/host-common.js" in page.text
        assert "/static/host-lightbox.js" in page.text
        assert "/static/host-viewer.js" in page.text

        # GET /meta skips recent_events query and strips fallback_target.
        repo.include_events_calls.clear()
        meta = await client.get(
            "/api/v1/browser/artifacts/art_demo/meta",
            headers={"Tailscale-User-Login": "alice@example.com"},
        )
        assert meta.status_code == 200
        assert meta.headers["x-frame-options"] == "DENY"
        assert repo.include_events_calls == [False]
        meta_json = meta.json()
        assert meta_json["draft_state"] == {"name": "Alice"}
        assert "fallback_target" not in meta_json["latest_delivery"]
        assert "private-workstation" not in meta.text

        st = await client.get(
            "/api/v1/browser/artifacts/art_demo/state",
            headers={"Tailscale-User-Login": "alice@example.com"},
        )
        assert st.status_code == 200
        assert st.json()["state"] == {"name": "Alice"}
        assert st.json()["draft_state"] == {"name": "Alice"}

        # Login session endpoint disabled outside bearer_only mode
        r_sess = await client.post(
            "/api/v1/browser/auth/session",
            headers={
                "Origin": server_config.public_origin,
                "Sec-Fetch-Site": "same-origin",
                "Content-Type": "application/json",
            },
            json={"token": server_config.browser_token},
        )
        assert r_sess.status_code == 404

        ren = await client.get(
            "/api/v1/browser/artifacts/art_demo/render",
            headers={"Tailscale-User-Login": "alice@example.com"},
        )
        assert ren.status_code == 200
        data = ren.json()
        assert data["rendered_version"] == 1
        assert "fallback_target" not in data["latest_delivery"]
        assert "private-workstation" not in ren.text
        assert len(data["frame_nonce"]) == 64
        assert len(data["host_nonce"]) == 64
        assert "media_token" not in data
        assert "Hello __LA_FRAME_NONCE__" in data["srcdoc"]
        assert data["frame_nonce"] in data["srcdoc"]

        # Missing CSRF rejected
        no_csrf = {k: v for k, v in headers.items() if k != "X-Artifact-CSRF"}
        r_bad = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=no_csrf,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m1", "patch": {"x": 1}},
        )
        assert r_bad.status_code == 403

        # Wrong Sec-Fetch-Site rejected
        bad_sfs = dict(headers, **{"Sec-Fetch-Site": "cross-site"})
        r_sfs = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=bad_sfs,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m1", "patch": {"x": 1}},
        )
        assert r_sfs.status_code == 403

        # Valid PATCH returns real db.py contract {"ok": True, "state": ...} + RFC 7396 merge
        r_patch = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=headers,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m1", "patch": {"x": 2, "name": None}},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["ok"] is True
        assert r_patch.json()["state"] == {"x": 2}
        assert r_patch.json()["state_revision"] == 1
        assert r_patch.json()["deduplicated"] is False

        # Idempotent retry of same mutation_id
        r_dup = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=headers,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m1", "patch": {"x": 999}},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["deduplicated"] is True
        assert r_dup.json()["state"] == {"x": 2}

        # Stale expected_revision triggers 409 STATE_CONFLICT
        r_conflict = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=headers,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m2", "patch": {"x": 3}},
        )
        assert r_conflict.status_code == 409

        r_evt = await client.post(
            "/api/v1/browser/artifacts/art_demo/events",
            headers=headers,
            json={
                "event_type": EventType.USER_SUBMIT.value,
                "action": "submit",
                "payload": {},
                "state": {"x": 2},
                "expected_revision": 1,
                "artifact_version": 1,
                "client_event_id": "client-event-1234",
            },
        )
        assert r_evt.status_code == 200

        del_headers = {k: v for k, v in headers.items() if k != "Content-Type"}
        r_alias = await client.delete("/api/v1/browser/art_demo", headers=del_headers)
        assert r_alias.status_code in {404, 405}

        r_del = await client.delete("/api/v1/browser/artifacts/art_demo", headers=del_headers)
        assert r_del.status_code == 200
        assert repo.deleted_ids == ["art_demo"]

        r_tok = await client.post(
            "/api/v1/browser/artifacts/art_demo/media-token",
            headers=headers,
        )
        assert r_tok.status_code == 200
        assert r_tok.json()["media_token"] == ""
        assert r_tok.json()["media_token_expires_at"] is None

        r_ref = await client.post(
            "/api/v1/browser/csrf/refresh",
            headers={k: v for k, v in headers.items() if k != "X-Artifact-CSRF"},
            json={},
        )
        assert r_ref.status_code == 200
        assert r_ref.json()["csrf_token"]


async def test_debounced_live_rate_limit_and_no_bucket_for_missing_artifact(
    server_config: ServerConfig, fake_clock: FakeClock
) -> None:
    limiter = SlidingWindowRateLimiter(max_events=2, window_ms=60_000, clock=fake_clock)
    app, repo, changelog, *_ = _make_app(server_config, fake_clock, rate_limiter=limiter)
    repo.summary = repo.summary.model_copy(update={"push_mode": PushMode.DEBOUNCED_LIVE})
    # Verify atomic repo stream_cursor is returned instead of post-read changelog.current_cursor().
    repo.stream_cursor = 77
    changelog.entries.append(
        ChangeLogEntry(
            change_seq=99,
            artifact_id="art_demo",
            change_type="artifact.updated",
            payload={},
            created_at_ms=1,
        )
    )
    csrf = sign_csrf_token(server_config.csrf_secret, "ts:alice@example.com", issued_at_sec=fake_clock.now_ms() // 1000)
    headers = {
        "Tailscale-User-Login": "alice@example.com",
        "Origin": server_config.public_origin,
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
        "X-Artifact-CSRF": csrf,
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        # Unauthenticated mutation routes reject with 401 BEFORE FastAPI parses body.
        for method, path in [
            ("PUT", "/api/v1/browser/artifacts/art_demo/state"),
            ("PATCH", "/api/v1/browser/artifacts/art_demo/state"),
            ("POST", "/api/v1/browser/artifacts/art_demo/events"),
        ]:
            r_unauth = await client.request(
                method,
                path,
                headers={"Content-Type": "application/json"},
                content=b"{not-valid-json",
            )
            assert r_unauth.status_code == 401, f"Expected pre-body 401 for {method} {path}, got {r_unauth.status_code}"

        # Atomic repo stream_cursor is preserved on /artifacts, /meta, /render, and /a/{id}.
        auth_hdr = {"Tailscale-User-Login": "alice@example.com"}
        assert (await client.get("/api/v1/browser/artifacts", headers=auth_hdr)).json()["stream_cursor"] == 77
        assert (await client.get("/api/v1/browser/artifacts/art_demo/meta", headers=auth_hdr)).json()["stream_cursor"] == 77
        assert (await client.get("/api/v1/browser/artifacts/art_demo/render", headers=auth_hdr)).json()["stream_cursor"] == 77
        viewer_html = (await client.get("/a/art_demo", headers=auth_hdr)).text
        assert '"streamCursor":77' in viewer_html

        # Missing artifact must NOT allocate a rate-limit bucket.
        r_missing = await client.post(
            "/api/v1/browser/artifacts/art_does_not_exist/events",
            headers=headers,
            json={
                "event_type": EventType.USER_SUBMIT.value,
                "action": "submit",
                "payload": {},
                "state": {},
                "expected_revision": 0,
                "artifact_version": 1,
                "client_event_id": "client-event-missing",
            },
        )
        assert r_missing.status_code == 404
        assert "ts:alice@example.com:art_does_not_exist" not in limiter._buckets

        # >30 debounced_live PATCH /state writes succeed and must NOT starve explicit submit() wake limiter.
        for idx in range(35):
            r = await client.patch(
                "/api/v1/browser/artifacts/art_demo/state",
                headers=headers,
                json={"expected_revision": idx, "artifact_version": 1, "mutation_id": f"m{idx}", "patch": {"n": idx}},
            )
            assert r.status_code == 200, f"Live PATCH #{idx} unexpectedly returned {r.status_code}"

        r_sub = await client.post(
            "/api/v1/browser/artifacts/art_demo/events",
            headers=headers,
            json={
                "event_type": EventType.USER_SUBMIT.value,
                "action": "submit",
                "payload": {},
                "state": {"n": 34},
                "expected_revision": 35,
                "artifact_version": 1,
                "client_event_id": "client-event-after-live",
            },
        )
        assert r_sub.status_code == 200


async def test_login_open_redirect_strict_csp_and_rate_limit(fake_clock: FakeClock, tmp_path: Any) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
    )
    app, *_ = _make_app(cfg, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        # Control char open redirect attempt neutralized to "/" and strict CSP has no 'unsafe-inline'.
        r_next = await client.get("/login?next=/%09/evil.example")
        assert r_next.status_code == 200
        assert 'data-next-url="/"' in r_next.text
        assert "'unsafe-inline'" not in r_next.headers["content-security-policy"]
        assert "/static/login.js" in r_next.text

        # Rate-limit brute-force failed login attempts BEFORE reading body.
        login_headers = {"Origin": cfg.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
        statuses = []
        for _ in range(10):
            r = await client.post("/api/v1/browser/auth/session", headers=login_headers, json={"token": "wrong"})
            statuses.append(r.status_code)
        assert statuses == [401] * 10
        # 11th request with oversized body still hits 429 (rate-limited before reading body!).
        r_over = await client.post(
            "/api/v1/browser/auth/session",
            headers=login_headers,
            content=b"x" * 10_000,
        )
        assert r_over.status_code == 429


async def test_bearer_only_login_sets_secure_httponly_cookie_with_config_ttl(
    fake_clock: FakeClock, tmp_path: Any
) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
        csrf_ttl_sec=1200,
    )
    app, *_ = _make_app(cfg, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        r_hub = await client.get("/", follow_redirects=False)
        assert r_hub.status_code == 303
        assert r_hub.headers["location"].startswith("/login")

        r_login = await client.post(
            "/api/v1/browser/auth/session",
            headers={"Origin": cfg.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
            json={"token": "super-secret-browser-tok"},
        )
        assert r_login.status_code == 200
        set_cookie = r_login.headers["set-cookie"].lower()
        assert "httponly" in set_cookie
        assert "secure" in set_cookie
        assert "samesite=strict" in set_cookie
        assert f"max-age={cfg.csrf_ttl_sec * 7}" in set_cookie

        r_ok = await client.get("/api/v1/browser/artifacts")
        assert r_ok.status_code == 200


async def test_media_token_endpoint_render_and_live_state_limit(
    fake_clock: FakeClock, tmp_path: Any
) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
    )
    app, repo, *_ = _make_app(cfg, fake_clock)
    mid = "med_0123456789abcdef"
    repo.html = f'<img src="/media/art_demo/{mid}.png" alt="Demo">'
    repo.summary = repo.summary.model_copy(update={"push_mode": PushMode.DEBOUNCED_LIVE})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        # Unauthenticated POST /media-token returns 401 BEFORE reading malformed body.
        r_unauth = await client.post(
            "/api/v1/browser/artifacts/art_demo/media-token",
            headers={"Content-Type": "application/json"},
            content=b"{bad-json",
        )
        assert r_unauth.status_code == 401

        r_login = await client.post(
            "/api/v1/browser/auth/session",
            headers={"Origin": cfg.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
            json={"token": cfg.browser_token},
        )
        assert r_login.status_code == 200
        csrf_tok = r_login.json()["csrf_token"]
        csrf_headers = {
            "Origin": cfg.public_origin,
            "Sec-Fetch-Site": "same-origin",
            "X-Artifact-CSRF": csrf_tok,
        }

        # Missing CSRF rejected on /media-token
        r_nocsrf = await client.post("/api/v1/browser/artifacts/art_demo/media-token")
        assert r_nocsrf.status_code == 403

        # /render mints bucketed media capability token and rewrites img src + embeds in bootstrap.
        ren = await client.get("/api/v1/browser/artifacts/art_demo/render")
        assert ren.status_code == 200
        ren_data = ren.json()
        tok = ren_data["media_token"]
        exp = ren_data["media_token_expires_at"]
        assert isinstance(exp, int)
        assert verify_media_token(
            cfg.csrf_secret,
            "art_demo",
            tok,
            now_sec=fake_clock.now_ms() // 1000,
            extra_secret=cfg.browser_token,
        )
        assert f"{cfg.public_origin}/media/art_demo/{mid}.png?mt={tok}" in ren_data["srcdoc"]
        assert f'"mediaToken":"{tok}"' in ren_data["srcdoc"]

        # POST /media-token returns matching bucketed token & 404 on unknown artifact.
        r_tok = await client.post("/api/v1/browser/artifacts/art_demo/media-token", headers=csrf_headers)
        assert r_tok.status_code == 200
        tok_data = r_tok.json()
        assert tok_data["media_token"] == tok
        assert tok_data["media_token_expires_at"] == exp

        r_missing = await client.post("/api/v1/browser/artifacts/art_missing/media-token", headers=csrf_headers)
        assert r_missing.status_code == 404

        # Follow-up 5c: default live state-write limiter raised to 1200/min (>> 300/min).
        assert DEFAULT_LIVE_STATE_WRITE_LIMIT_PER_MIN == 1200
        patch_headers = dict(csrf_headers, **{"Content-Type": "application/json"})
        for idx in range(320):
            rp = await client.patch(
                "/api/v1/browser/artifacts/art_demo/state",
                headers=patch_headers,
                json={"expected_revision": idx, "artifact_version": 1, "mutation_id": f"live_{idx}", "patch": {"n": idx}},
            )
            assert rp.status_code == 200, f"Expected live PATCH #{idx} to pass under 1200/min limiter"


def _parse_sse_block(block: str) -> tuple[str, dict[str, Any]]:
    ev = ""
    data = ""
    for line in block.splitlines():
        if line.startswith("event: "):
            ev = line[7:].strip()
        elif line.startswith("data: "):
            data = line[6:].strip()
    return ev, json.loads(data) if data else {}


async def _collect_sse_events(
    app: FastAPI,
    path: str,
    *,
    query_string: str,
    headers: dict[str, str],
    stop_when: Any,
    timeout_sec: float = 3.0,
) -> list[tuple[str, dict[str, Any]]]:
    """Drive an ASGI app directly so infinite StreamingResponse chunks arrive incrementally."""
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query_string.encode("latin-1"),
        "headers": raw_headers,
        "server": ("artifacts.example.ts.net", 443),
        "client": ("127.0.0.1", 50000),
    }
    disconnected = asyncio.Event()
    received: list[tuple[str, dict[str, Any]]] = []
    status_code: int | None = None
    buf = ""

    async def receive() -> dict[str, Any]:
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, buf
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            return
        if message["type"] == "http.response.body":
            chunk = message.get("body", b"").decode("utf-8")
            buf += chunk
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                if block.strip():
                    received.append(_parse_sse_block(block))
            if stop_when(received):
                disconnected.set()

    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(disconnected.wait(), timeout=timeout_sec)
        await asyncio.wait_for(task, timeout=1.0)
    except TimeoutError:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert status_code == 200
    return received


async def test_sse_subscribe_before_catchup_dedup_and_heartbeat(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    cfg = server_config.model_copy(update={"sse_heartbeat_interval_sec": 0.08})
    app, _, changelog, pubsub, _ = _make_app(cfg, fake_clock)

    e1 = ChangeLogEntry(change_seq=1, artifact_id="art_demo", change_type="artifact.updated", payload={"version": 1}, created_at_ms=10)
    e2 = ChangeLogEntry(change_seq=2, artifact_id="art_demo", change_type="artifact.updated", payload={"version": 2}, created_at_ms=20)
    changelog.entries.extend([e1, e2])

    e3 = ChangeLogEntry(change_seq=3, artifact_id="art_demo", change_type="artifact.replied", payload={"message": "ok"}, created_at_ms=30)

    def _inject_during_catchup() -> None:
        changelog.on_read_hook = None
        pubsub.publish(e2)
        pubsub.publish(e3)

    changelog.on_read_hook = _inject_during_catchup

    received = await _collect_sse_events(
        app,
        "/api/v1/browser/stream",
        query_string="after=0",
        headers={"Tailscale-User-Login": "alice@example.com"},
        stop_when=lambda evs: any(ev == "heartbeat" for ev, _ in evs),
    )

    assert pubsub.events[0] == "subscribe"
    assert pubsub.events[1] == "read_changes_after"
    assert received[0][0] == "bridge.presence"
    assert received[0][1]["online"] is True

    seqs = [data["change_seq"] for ev, data in received if "change_seq" in data]
    assert seqs == [1, 2, 3], f"Expected strictly deduplicated [1, 2, 3], got {seqs}"
    assert any(ev == "heartbeat" for ev, _ in received)
    assert not pubsub.queues, "Expected SSE disconnect to unsubscribe queue"


async def test_sse_cursor_expired_emits_stream_reset(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    cfg = server_config.model_copy(update={"sse_heartbeat_interval_sec": 0.08})
    app, _, changelog, pubsub, _ = _make_app(cfg, fake_clock)
    changelog.expired = True
    changelog.entries.append(
        ChangeLogEntry(change_seq=42, artifact_id="art_demo", change_type="artifact.updated", payload={}, created_at_ms=420)
    )
    received = await _collect_sse_events(
        app,
        "/api/v1/browser/stream",
        query_string="after=5",
        headers={"Tailscale-User-Login": "alice@example.com"},
        stop_when=lambda evs: len(evs) >= 2,
    )

    assert received[0][0] == "bridge.presence"
    assert received[1][0] == "stream.reset"
    assert received[1][1]["stream_cursor"] == 42
    assert not pubsub.queues


async def test_sse_last_event_id_pagination_and_live_presence(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    cfg = server_config.model_copy(update={"sse_heartbeat_interval_sec": 0.08})
    app, _, changelog, pubsub, _ = _make_app(cfg, fake_clock)

    for seq in range(1, 251):
        changelog.entries.append(
            ChangeLogEntry(
                change_seq=seq,
                artifact_id="art_demo",
                change_type="artifact.updated",
                payload={"version": 1},
                created_at_ms=seq,
            )
        )

    def _inject_live() -> None:
        changelog.on_read_hook = None
        pubsub.publish(
            ChangeLogEntry(
                change_seq=0,
                artifact_id=None,
                change_type="bridge.presence",
                payload={"client_id": "workstation-1", "online": False},
                created_at_ms=999,
            )
        )
        pubsub.publish(
            ChangeLogEntry(
                change_seq=0,
                artifact_id=None,
                change_type="stream.reset",
                payload={"reason": "queue_overflow"},
                created_at_ms=1000,
            )
        )

    changelog.on_read_hook = _inject_live

    received = await _collect_sse_events(
        app,
        "/api/v1/browser/stream",
        query_string="after=0&artifact_id=art_demo",
        headers={
            "Tailscale-User-Login": "alice@example.com",
            "Last-Event-ID": "20",
        },
        stop_when=lambda evs: any(ev == "stream.reset" for ev, _ in evs),
    )

    seqs = [data["change_seq"] for ev, data in received if ev == "artifact.updated"]
    assert seqs == list(range(21, 251))

    presences = [data for ev, data in received if ev == "bridge.presence"]
    assert len(presences) >= 2
    live_p = presences[-1]
    assert live_p["client_id"] == "workstation-1"
    assert live_p["online"] is False
    assert isinstance(live_p["connected_clients"], list)
    assert any(ev == "stream.reset" for ev, _ in received)


async def test_sse_overflow_emits_single_reset_and_caps_streams(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    cfg = server_config.model_copy(update={"sse_heartbeat_interval_sec": 0.08})
    bus = InMemoryEventBus()
    app, _, changelog, _, _ = _make_app(cfg, fake_clock, pubsub=bus)

    # Overflow happens during catch-up; must emit EXACTLY ONE stream.reset (no double-reset).
    def _overflow_during_catchup() -> None:
        changelog.on_read_hook = None
        for seq in range(1, 1030):
            bus.notify_change(
                ChangeLogEntry(
                    change_seq=seq,
                    artifact_id="art_demo",
                    change_type="artifact.updated",
                    payload={},
                    created_at_ms=seq,
                )
            )

    changelog.on_read_hook = _overflow_during_catchup

    received = await _collect_sse_events(
        app,
        "/api/v1/browser/stream",
        query_string="after=0&artifact_id=art_demo",
        headers={"Tailscale-User-Login": "alice@example.com"},
        stop_when=lambda evs: any(ev == "heartbeat" for ev, _ in evs),
    )
    resets = [ev for ev, _ in received if ev == "stream.reset"]
    assert len(resets) == 1, f"Expected single stream.reset on overflow, got {len(resets)}"

    # Concurrent SSE stream cap (20 max per subject -> 21st gets 429 RATE_LIMITED).
    raw_headers = [(b"tailscale-user-login", b"alice@example.com")]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": "/api/v1/browser/stream",
        "raw_path": b"/api/v1/browser/stream",
        "query_string": b"after=0",
        "headers": raw_headers,
        "server": ("artifacts.example.ts.net", 443),
        "client": ("127.0.0.1", 50000),
    }
    stops: list[asyncio.Event] = []
    tasks: list[asyncio.Task[None]] = []
    opened: list[asyncio.Event] = []

    async def open_stream() -> int:
        stop_ev = asyncio.Event()
        open_ev = asyncio.Event()
        stops.append(stop_ev)
        opened.append(open_ev)
        status_holder: list[int] = []

        async def recv() -> dict[str, Any]:
            await stop_ev.wait()
            return {"type": "http.disconnect"}

        async def snd(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                status_holder.append(int(msg["status"]))
                open_ev.set()

        t = asyncio.create_task(app(scope, recv, snd))
        tasks.append(t)
        await asyncio.wait_for(open_ev.wait(), timeout=2.0)
        return status_holder[0]

    try:
        codes = [await open_stream() for _ in range(20)]
        assert codes == [200] * 20
        code_21 = await open_stream()
        assert code_21 == 429
    finally:
        for ev in stops:
            ev.set()
        for t in tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(t, timeout=1.0)


def _sample_media_record(
    artifact_id: str = "art_demo",
    media_id: str = "med_0123456789abcdef",
    filename: str = "clip.png",
    size_bytes: int = 1234,
    created_at_ms: int = 1000,
) -> ArtifactMediaRecord:
    src = f"/media/{artifact_id}/{media_id}"
    return ArtifactMediaRecord(
        media_id=media_id,
        artifact_id=artifact_id,
        filename=filename,
        mime_type="image/png",
        size_bytes=size_bytes,
        sha256="a" * 64,
        src=src,
        url=f"https://artifacts.example.ts.net{src}",
        width=64,
        height=48,
        created_at_ms=created_at_ms,
    )


def _extract_bootstrap_json(srcdoc: str) -> dict[str, Any]:
    marker = '<script id="la-bootstrap" type="application/json">'
    start = srcdoc.index(marker) + len(marker)
    end = srcdoc.index("</script>", start)
    return json.loads(srcdoc[start:end])


async def test_browser_media_meta_render_tailscale_and_auth(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    app, repo, *_ = _make_app(server_config, fake_clock)
    repo.stream_cursor = 55
    repo.media = [
        _sample_media_record(filename="</script><img src=x>.png", size_bytes=100),
        _sample_media_record(media_id="med_fedcba9876543210", filename="second.png", size_bytes=250),
    ]
    auth_hdr = {"Tailscale-User-Login": "alice@example.com"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        # Unauthenticated -> 401
        r_unauth = await client.get("/api/v1/browser/artifacts/art_demo/media")
        assert r_unauth.status_code == 401

        # Missing / unpublished reservation -> 404
        r_missing = await client.get("/api/v1/browser/artifacts/art_unpublished/media", headers=auth_hdr)
        assert r_missing.status_code == 404

        # GET /media returns security headers, tokenless items, and omits media_token in tailscale_header mode.
        r_med = await client.get("/api/v1/browser/artifacts/art_demo/media", headers=auth_hdr)
        assert r_med.status_code == 200
        assert r_med.headers["cache-control"] == "no-store"
        assert r_med.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in r_med.headers["content-security-policy"]
        assert r_med.headers["x-content-type-options"] == "nosniff"
        med_body = r_med.json()
        assert med_body["artifact_id"] == "art_demo"
        assert med_body["total_bytes"] == 350
        assert med_body["stream_cursor"] == 55
        assert len(med_body["items"]) == 2
        assert "media_token" not in med_body
        assert "media_token_expires_at" not in med_body
        for item in med_body["items"]:
            assert "?mt=" not in item["src"]
            assert "?mt=" not in item["url"]

        # GET /meta includes media and omits media_token in tailscale_header mode.
        r_meta = await client.get("/api/v1/browser/artifacts/art_demo/meta", headers=auth_hdr)
        assert r_meta.status_code == 200
        meta_body = r_meta.json()
        assert meta_body["media"] == med_body["items"]
        assert "media_token" not in meta_body
        assert "media_token_expires_at" not in meta_body

        # GET /render includes media in JSON body and safely escaped in la-bootstrap.
        r_ren = await client.get("/api/v1/browser/artifacts/art_demo/render", headers=auth_hdr)
        assert r_ren.status_code == 200
        ren_body = r_ren.json()
        assert ren_body["media"] == med_body["items"]
        bootstrap = _extract_bootstrap_json(ren_body["srcdoc"])
        assert bootstrap["media"] == med_body["items"]
        assert not bootstrap.get("mediaTokenExpiresAt")
        assert "</script><img src=x>" not in ren_body["srcdoc"]


async def test_browser_media_meta_bearer_only_and_rejects_agent_token(
    fake_clock: FakeClock,
    tmp_path: Any,
) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        agent_token="super-secret-agent-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
    )
    app, repo, *_ = _make_app(cfg, fake_clock)
    repo.media = [_sample_media_record()]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        # Unauthenticated and agent-token calls rejected with 401.
        assert (await client.get("/api/v1/browser/artifacts/art_demo/media")).status_code == 401
        r_agent = await client.get(
            "/api/v1/browser/artifacts/art_demo/media",
            headers={"Authorization": f"Bearer {cfg.agent_token}"},
        )
        assert r_agent.status_code == 401

        r_login = await client.post(
            "/api/v1/browser/auth/session",
            headers={"Origin": cfg.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
            json={"token": cfg.browser_token},
        )
        assert r_login.status_code == 200

        r_med = await client.get("/api/v1/browser/artifacts/art_demo/media")
        assert r_med.status_code == 200
        med_body = r_med.json()
        tok = med_body["media_token"]
        exp = med_body["media_token_expires_at"]
        assert isinstance(exp, int)
        assert verify_media_token(
            cfg.csrf_secret,
            "art_demo",
            tok,
            now_sec=fake_clock.now_ms() // 1000,
            extra_secret=cfg.browser_token,
        )
        assert "?mt=" not in med_body["items"][0]["src"]
        assert "?mt=" not in med_body["items"][0]["url"]

        r_meta = await client.get("/api/v1/browser/artifacts/art_demo/meta")
        assert r_meta.status_code == 200
        meta_body = r_meta.json()
        assert meta_body["media"] == med_body["items"]
        assert meta_body["media_token"] == tok
        assert meta_body["media_token_expires_at"] == exp

        r_ren = await client.get("/api/v1/browser/artifacts/art_demo/render")
        assert r_ren.status_code == 200
        ren_body = r_ren.json()
        assert ren_body["media"] == med_body["items"]
        assert ren_body["media_token"] == tok
        bootstrap = _extract_bootstrap_json(ren_body["srcdoc"])
        assert bootstrap["media"] == med_body["items"]
        assert bootstrap["mediaTokenExpiresAt"] == exp


async def test_sse_emits_media_changed_live_catchup_and_artifact_filter(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    cfg = server_config.model_copy(update={"sse_heartbeat_interval_sec": 0.08})
    app, _, changelog, pubsub, _ = _make_app(cfg, fake_clock)
    changelog.entries.extend(
        [
            ChangeLogEntry(
                change_seq=1,
                artifact_id="art_demo",
                change_type=SSE_MEDIA_CHANGED,
                payload={"artifact_id": "art_demo", "action": "uploaded", "media_id": "med_0000000000000001"},
                created_at_ms=10,
            ),
            ChangeLogEntry(
                change_seq=2,
                artifact_id="art_other",
                change_type=SSE_MEDIA_CHANGED,
                payload={"artifact_id": "art_other", "action": "uploaded", "media_id": "med_0000000000000002"},
                created_at_ms=20,
            ),
        ]
    )

    def _inject_live_media() -> None:
        changelog.on_read_hook = None
        pubsub.publish(
            ChangeLogEntry(
                change_seq=3,
                artifact_id="art_other",
                change_type=SSE_MEDIA_CHANGED,
                payload={"artifact_id": "art_other", "action": "deleted", "media_id": "med_0000000000000002"},
                created_at_ms=30,
            )
        )
        pubsub.publish(
            ChangeLogEntry(
                change_seq=4,
                artifact_id="art_demo",
                change_type=SSE_MEDIA_CHANGED,
                payload={"artifact_id": "art_demo", "action": "deleted", "media_id": "med_0000000000000001"},
                created_at_ms=40,
            )
        )

    changelog.on_read_hook = _inject_live_media
    received = await _collect_sse_events(
        app,
        "/api/v1/browser/stream",
        query_string="after=0&artifact_id=art_demo",
        headers={"Tailscale-User-Login": "alice@example.com"},
        stop_when=lambda evs: any(ev == SSE_MEDIA_CHANGED and d.get("change_seq") == 4 for ev, d in evs),
    )

    media_evs = [(ev, d) for ev, d in received if ev == SSE_MEDIA_CHANGED]
    assert [d["change_seq"] for _, d in media_evs] == [1, 4]
    assert media_evs[0][1]["payload"] == {
        "artifact_id": "art_demo",
        "action": "uploaded",
        "media_id": "med_0000000000000001",
    }
    assert media_evs[1][1]["payload"] == {
        "artifact_id": "art_demo",
        "action": "deleted",
        "media_id": "med_0000000000000001",
    }
