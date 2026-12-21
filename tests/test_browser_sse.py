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
    AuthMode,
    DeliveryStatus,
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
    ArtifactSummary,
    BrowserEventCreateRequest,
    BrowserEventResponse,
    BrowserRetryDeliveryRequest,
    ChangeLogEntry,
    DeliveryRecord,
)
from local_artifacts.core.security import sign_csrf_token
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
    def __init__(self, pubsub: FakePubSub) -> None:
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
        self.deleted_ids: list[str] = []

    async def list_artifacts(self, **kwargs: Any) -> ArtifactListResponse:
        return ArtifactListResponse(items=[self.summary], stream_cursor=0)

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
        return ArtifactFullResponse(
            artifact=self.summary,
            html=self.html if include_html else None,
            libraries=["chartjs"],
            state_schema_version=1,
            draft_state=dict(self.draft_state),
            last_submitted_state={},
            state_revision=self.state_revision,
            versions=[1],
        )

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
        self.draft_state = dict(state)
        self.state_revision += 1
        return {"state_revision": self.state_revision, "draft_state": dict(self.draft_state)}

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
        self.draft_state.update(patch)
        self.state_revision += 1
        return {"state_revision": self.state_revision, "draft_state": dict(self.draft_state)}

    async def reset_draft_state(self, artifact_id: str, *, hard: bool = False, actor: str = "") -> dict[str, Any]:
        self.draft_state = {}
        self.state_revision += 1
        return {"state_revision": self.state_revision, "draft_state": {}}

    async def submit_browser_event(
        self,
        artifact_id: str,
        req: BrowserEventCreateRequest,
        *,
        actor: str = "",
    ) -> BrowserEventResponse:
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
        self.summary = self.summary.model_copy(
            update={"lifecycle_status": LifecycleStatus.ARCHIVED if archived else LifecycleStatus.ACTIVE}
        )
        return self.summary, False

    async def delete_artifact(self, artifact_id: str, *, actor: str = "") -> None:
        self.deleted_ids.append(artifact_id)


def _make_app(config: ServerConfig, clock: FakeClock) -> tuple[FastAPI, FakeArtifactRepo, FakeChangeLog, FakePubSub, FakeBridgeRegistry]:
    pubsub = FakePubSub()
    changelog = FakeChangeLog(pubsub)
    bridges = FakeBridgeRegistry(online={"workstation-1"})
    repo = FakeArtifactRepo(clock)
    deps = BrowserDeps(
        config=config,
        clock=clock,
        repo=repo,  # type: ignore[arg-type]
        changelog=changelog,
        bridges=bridges,
        pubsub=pubsub,
    )
    app = FastAPI()

    @app.exception_handler(LocalArtifactsError)
    async def handle_la_error(_req: Any, exc: LocalArtifactsError) -> JSONResponse:
        return JSONResponse(exc.to_envelope(), status_code=exc.status_code)

    app.include_router(create_browser_router(deps))
    return app, repo, changelog, pubsub, bridges


async def test_vendor_route_allowlist_and_headers(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    app, *_ = _make_app(server_config, fake_clock)
    manifest = load_vendor_manifest()
    chart_name = manifest.libraries["chartjs"].filename

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        ok = await client.get(f"/vendor/{chart_name}")
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "*"
        assert ok.headers["cross-origin-resource-policy"] == "cross-origin"
        assert "immutable" in ok.headers["cache-control"]

        bad = await client.get("/vendor/vendor-manifest.json")
        assert bad.status_code == 404
        traversal = await client.get("/vendor/..%2F..%2Fpyproject.toml")
        assert traversal.status_code in {400, 404}


async def test_tailscale_header_no_display_name_fallback(server_config: ServerConfig, fake_clock: FakeClock) -> None:
    app, *_ = _make_app(server_config, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=server_config.public_base_url) as client:
        # Tailscale-User-Name alone MUST be rejected
        r1 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Name": "alice@example.com"})
        assert r1.status_code == 401

        # Wrong Tailscale-User-Login MUST be forbidden
        r2 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Login": "mallory@example.com"})
        assert r2.status_code == 403

        # Allowed Tailscale-User-Login succeeds and reports bridge_online
        r3 = await client.get("/api/v1/browser/artifacts", headers={"Tailscale-User-Login": "alice@example.com"})
        assert r3.status_code == 200
        body = r3.json()
        assert body["items"][0]["bridge_online"] is True


async def test_render_and_csrf_protected_mutations(server_config: ServerConfig, fake_clock: FakeClock) -> None:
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
        # Title containing template token must render literally (no re-expansion)
        repo.summary = repo.summary.model_copy(update={"title": "Demo {{HOST_CONFIG_JSON}}"})
        page = await client.get("/a/art_demo", headers={"Tailscale-User-Login": "alice@example.com"})
        assert page.status_code == 200
        assert "Demo {{HOST_CONFIG_JSON}}" in page.text
        assert 'sandbox="allow-scripts allow-forms"' in page.text
        assert "allow-same-origin" not in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]

        # GET /state and /meta expose draft_state
        st = await client.get("/api/v1/browser/artifacts/art_demo/state", headers={"Tailscale-User-Login": "alice@example.com"})
        assert st.status_code == 200
        assert st.json()["state"] == {"name": "Alice"}
        assert st.json()["draft_state"] == {"name": "Alice"}
        meta = await client.get("/api/v1/browser/artifacts/art_demo/meta", headers={"Tailscale-User-Login": "alice@example.com"})
        assert meta.status_code == 200
        assert meta.json()["draft_state"] == {"name": "Alice"}

        # Login session endpoint disabled outside bearer_only mode
        r_sess = await client.post(
            "/api/v1/browser/auth/session",
            headers={"Origin": server_config.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"},
            json={"token": server_config.browser_token},
        )
        assert r_sess.status_code == 404

        ren = await client.get("/api/v1/browser/artifacts/art_demo/render", headers={"Tailscale-User-Login": "alice@example.com"})
        assert ren.status_code == 200
        data = ren.json()
        assert len(data["frame_nonce"]) == 64
        assert len(data["host_nonce"]) == 64
        # Author literal placeholder untouched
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

        # Valid PATCH + PUT + DELETE (empty body allowed)
        r_patch = await client.patch(
            "/api/v1/browser/artifacts/art_demo/state",
            headers=headers,
            json={"expected_revision": 0, "artifact_version": 1, "mutation_id": "m1", "patch": {"x": 2}},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["state_revision"] == 1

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
        # Stray alias DELETE /api/v1/browser/{id} is removed
        r_alias = await client.delete("/api/v1/browser/art_demo", headers=del_headers)
        assert r_alias.status_code in {404, 405}

        r_del = await client.delete("/api/v1/browser/artifacts/art_demo", headers=del_headers)
        assert r_del.status_code == 200
        assert repo.deleted_ids == ["art_demo"]

        r_ref = await client.post(
            "/api/v1/browser/csrf/refresh",
            headers={k: v for k, v in headers.items() if k != "X-Artifact-CSRF"},
            json={},
        )
        assert r_ref.status_code == 200
        assert r_ref.json()["csrf_token"]


async def test_login_open_redirect_and_rate_limit(fake_clock: FakeClock, tmp_path: Any) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
    )
    app, *_ = _make_app(cfg, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        # Control char open redirect attempt neutralized to "/"
        r_next = await client.get("/login?next=/%09/evil.example")
        assert r_next.status_code == 200
        assert 'var nextUrl = "/";' in r_next.text

        # Rate-limit brute-force failed login attempts
        login_headers = {"Origin": cfg.public_origin, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json"}
        statuses = []
        for _ in range(11):
            r = await client.post("/api/v1/browser/auth/session", headers=login_headers, json={"token": "wrong"})
            statuses.append(r.status_code)
        assert statuses[:9] == [401] * 9
        assert 429 in statuses


async def test_bearer_only_login_sets_secure_httponly_cookie(fake_clock: FakeClock, tmp_path: Any) -> None:
    cfg = ServerConfig(
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="super-secret-browser-tok",
        csrf_secret="csrf-secret-value-0123456789abcdef",
    )
    app, *_ = _make_app(cfg, fake_clock)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=cfg.public_base_url) as client:
        # Unauthenticated HTML redirects to /login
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

        r_ok = await client.get("/api/v1/browser/artifacts")
        assert r_ok.status_code == 200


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
        # Allow response task to notice disconnect and run finally unsubscribe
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

    # Simulate race: e2 AND e3 are pushed onto the subscribed queue DURING read_changes_after!
    e3 = ChangeLogEntry(change_seq=3, artifact_id="art_demo", change_type="artifact.replied", payload={"message": "ok"}, created_at_ms=30)

    def _inject_during_catchup() -> None:
        changelog.on_read_hook = None
        pubsub.publish(e2)  # duplicate of catch-up seq 2
        pubsub.publish(e3)  # new event arrived mid-catch-up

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

    # Seed 250 entries to verify multi-page catch-up loop (>200 limit)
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

    # Inject an ephemeral live bridge.presence (change_seq=0) and stream.reset sentinel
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

    # Must honor Last-Event-ID=20 and paginate through 250 without dropping gaps!
    seqs = [data["change_seq"] for ev, data in received if ev == "artifact.updated"]
    assert seqs == list(range(21, 251))

    # Ephemeral bridge.presence must NOT be dropped by change_seq <= last_seq
    presences = [data for ev, data in received if ev == "bridge.presence"]
    assert len(presences) >= 2
    live_p = presences[-1]
    assert live_p["client_id"] == "workstation-1"
    assert live_p["online"] is False
    assert isinstance(live_p["connected_clients"], list)
    assert any(ev == "stream.reset" for ev, _ in received)
