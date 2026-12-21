"""End-to-end integration tests: real FastAPI server + SQLite WAL + real WS bridge + FakeWakeAdapter."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from conftest import FakeWakeAdapter, wait_until

from local_artifacts.bridge.state_store import BridgeStateStore
from local_artifacts.bridge.ws_client import BridgeDaemonClient
from local_artifacts.core.config import BridgePolicy, ClientConfig, ServerConfig
from local_artifacts.core.constants import (
    AuthMode,
    DeliveryStatus,
    Harness,
    PushMode,
    WakeOutcome,
    WorkflowStatus,
)
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import (
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)
from local_artifacts.core.security import sign_csrf_token
from local_artifacts.server.app import create_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _LiveServer:
    def __init__(self, app: Any, port: int) -> None:
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        uv_cfg = uvicorn.Config(
            app=app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
        )
        self._server = uvicorn.Server(uv_cfg)
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._server.serve())
        async with httpx.AsyncClient(timeout=2.0) as client:
            async def _healthy() -> bool:
                try:
                    resp = await client.get(f"{self.url}/api/v1/health")
                    return resp.status_code == 200
                except httpx.HTTPError:
                    return False

            await wait_until(_healthy, timeout=5.0, interval=0.05, description="live test server healthy")

    async def stop(self) -> None:
        self._server.should_exit = True
        if self._task is not None:
            await asyncio.wait_for(self._task, timeout=5.0)


@pytest.mark.integration
async def test_full_round_trip_publish_draft_submit_wake_reply_and_offline_replay(
    tmp_path: Path,
) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    csrf_secret = "integration-csrf-secret-0123456789abcdef"
    user_login = "owner@example.com"

    server_cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "server.db",
        sqlite_synchronous="FULL",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=[user_login],
        agent_token="int-agent-token",
        admin_token="int-admin-token",
        csrf_secret=csrf_secret,
        bridge_tokens={"ws-int": "int-bridge-token"},
        scheduler_tick_sec=0.1,
        sse_heartbeat_interval_sec=0.5,
        wake_rate_limit_per_min=100,
    )
    server_cfg.validate_startup()

    app = create_app(server_cfg)
    live = _LiveServer(app, port)
    await live.start()

    client_state_dir = tmp_path / "bridge_state"
    client_state_dir.mkdir(parents=True, exist_ok=True)
    client_cfg = ClientConfig(
        server_url=base_url,
        agent_token="int-agent-token",
        bridge_token="int-bridge-token",
        client_id="ws-int",
        state_dir=client_state_dir,
        policy=BridgePolicy(allowed_cwds=[str(tmp_path)], allowed_profiles=["default"]),
    )

    adapter = FakeWakeAdapter(
        Harness.HERMES,
        result=WakeResult(
            outcome=WakeOutcome.ACCEPTED,
            accepted=True,
            resolved_session_id="hermes-sess-v2",
            harness_version="1.0-fake",
        ),
    )
    store = BridgeStateStore(client_cfg.bridge_db_path)
    await store.open()
    bridge = BridgeDaemonClient(
        client_cfg,
        state_store=store,
        adapters={Harness.HERMES: adapter},
        backoff_base_sec=0.1,
        backoff_max_sec=0.3,
        heartbeat_interval_sec=10.0,
    )
    bridge_task = asyncio.create_task(bridge.run())

    try:
        # Wait for WS bridge to register
        await wait_until(
            lambda: bridge.connected and app.state.bridges.is_client_online("ws-int"),
            timeout=5.0,
            interval=0.02,
            description="bridge connected to live server",
        )
        assert bridge.connected, "Bridge did not connect to live server"

        agent_headers = {
            "Authorization": "Bearer int-agent-token",
            "Content-Type": "application/json",
        }
        csrf_tok = sign_csrf_token(csrf_secret, f"ts:{user_login}")
        browser_headers = {
            "Tailscale-User-Login": user_login,
            "Origin": base_url,
            "Sec-Fetch-Site": "same-origin",
            "X-Artifact-CSRF": csrf_tok,
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=5.0) as http:
            # 1. Verify unauthenticated content-addressed vendor asset works with CORS *
            render_lib_resp = await http.get(f"{base_url}/vendor/chart.umd.c40877e8.min.js")
            assert render_lib_resp.status_code == 200
            assert render_lib_resp.headers.get("access-control-allow-origin") == "*"

            # 2. Publish interactive artifact bound to Hermes session (with Idempotency-Key)
            pub_payload = {
                "title": "Integration Checklist",
                "html": "<!doctype html><html><body><div id='app'>hi</div></body></html>",
                "libraries": ["chartjs"],
                "initial_state": {"checked": False},
                "push_mode": PushMode.EXPLICIT_SUBMIT.value,
                "await_input": True,
                "harness": Harness.HERMES.value,
                "session_id": "hermes-sess-v1",
                "origin_client_id": "ws-int",
            }
            pub_headers = {**agent_headers, "Idempotency-Key": "pub-key-1"}
            r1 = await http.post(f"{base_url}/api/v1/artifacts", json=pub_payload, headers=pub_headers)
            assert r1.status_code == 201, r1.text
            art = r1.json()
            artifact_id = art["artifact_id"]
            assert art["url"] == f"{base_url}/a/{artifact_id}"

            # Idempotent retry returns exact same artifact_id
            r1_dup = await http.post(f"{base_url}/api/v1/artifacts", json=pub_payload, headers=pub_headers)
            assert r1_dup.status_code in (200, 201)
            assert r1_dup.json()["artifact_id"] == artifact_id

            # 3. Verify browser HTML wrapper renders sandboxed iframe WITHOUT allow-same-origin
            page_resp = await http.get(
                f"{base_url}/a/{artifact_id}",
                headers={"Tailscale-User-Login": user_login},
            )
            assert page_resp.status_code == 200
            assert 'sandbox="allow-scripts allow-forms"' in page_resp.text
            assert "allow-same-origin" not in page_resp.text

            # 4. Silent draft PUT & PATCH -> zero wakes
            put_resp = await http.put(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/state",
                json={
                    "expected_revision": 0,
                    "artifact_version": 1,
                    "mutation_id": str(uuid.uuid4()),
                    "state": {"checked": True, "note": "draft"},
                },
                headers=browser_headers,
            )
            assert put_resp.status_code == 200, put_resp.text
            assert put_resp.json()["state_revision"] == 1

            # Stale revision -> 409 STATE_CONFLICT
            stale_resp = await http.patch(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/state",
                json={
                    "expected_revision": 0,
                    "artifact_version": 1,
                    "mutation_id": str(uuid.uuid4()),
                    "patch": {"note": "stale"},
                },
                headers=browser_headers,
            )
            assert stale_resp.status_code == 409
            assert stale_resp.json()["error"]["code"] == "STATE_CONFLICT"

            await asyncio.sleep(0.25)
            assert len(adapter.calls) == 0, "Silent draft save must NOT wake harness"

            # 5. Explicit submit -> WS push -> fake wake -> ACK + lineage rotation v1 -> v2
            submit_resp = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/events",
                json={
                    "event_type": "user_submit",
                    "action": "approve_plan",
                    "payload": {"comment": "Looks great!"},
                    "state": {"checked": True, "note": "final"},
                    "expected_revision": 1,
                    "artifact_version": 1,
                    "client_event_id": str(uuid.uuid4()),
                },
                headers=browser_headers,
            )
            assert submit_resp.status_code == 200, submit_resp.text
            sub_data = submit_resp.json()
            event_id = sub_data["event_id"]

            await wait_until(
                lambda: len(adapter.calls) >= 1,
                timeout=5.0,
                interval=0.02,
                description="first wake dispatch received",
            )
            assert len(adapter.calls) == 1
            dispatched_frame, dispatched_prompt, _, _ = adapter.calls[0]
            assert dispatched_frame.target.session_id == "hermes-sess-v1"
            assert event_id in dispatched_prompt
            assert "approve_plan" in dispatched_prompt

            # Wait for ACK & lineage rotation to persist on server
            art_after: dict[str, Any] = {}

            async def _lineage_rotated() -> bool:
                nonlocal art_after
                ga = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                assert ga.status_code == 200
                art_after = ga.json()
                return (
                    art_after["latest_delivery"]["status"] in (
                        DeliveryStatus.ACCEPTED.value,
                        DeliveryStatus.DELIVERED.value,
                    )
                    and art_after["artifact"]["session_id"] == "hermes-sess-v2"
                )

            await wait_until(
                _lineage_rotated,
                timeout=5.0,
                interval=0.02,
                description="ACK and lineage rotation v1 -> v2",
            )
            assert art_after["artifact"]["session_id"] == "hermes-sess-v2"

            # 6. Agent replies with ack_event_id -> workflow becomes replied
            reply_resp = await http.post(
                f"{base_url}/api/v1/artifacts/{artifact_id}/reply",
                json={
                    "message": "Approved and processed!",
                    "status": WorkflowStatus.REPLIED.value,
                    "ack_event_id": event_id,
                },
                headers=agent_headers,
            )
            assert reply_resp.status_code == 200, reply_resp.text
            assert reply_resp.json()["workflow_status"] == WorkflowStatus.REPLIED.value

            # 7. Offline replay test: stop bridge, submit event, restart bridge, verify rotated session_id!
            bridge.request_stop()
            await asyncio.wait_for(bridge_task, timeout=5.0)
            await wait_until(
                lambda: not app.state.bridges.is_client_online("ws-int"),
                timeout=3.0,
                interval=0.02,
                description="bridge offline",
            )

            offline_submit = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/events",
                json={
                    "event_type": "user_submit",
                    "action": "second_round",
                    "payload": {"comment": "While offline"},
                    "state": {"checked": True, "note": "round2"},
                    "expected_revision": 2,
                    "artifact_version": 1,
                    "client_event_id": str(uuid.uuid4()),
                },
                headers=browser_headers,
            )
            assert offline_submit.status_code == 200, offline_submit.text
            assert len(adapter.calls) == 1

            # Restart bridge and confirm replay uses rotated session_id hermes-sess-v2
            bridge2 = BridgeDaemonClient(
                client_cfg,
                state_store=store,
                adapters={Harness.HERMES: adapter},
                backoff_base_sec=0.1,
                backoff_max_sec=0.3,
            )
            bridge_task = asyncio.create_task(bridge2.run())
            try:
                await wait_until(
                    lambda: len(adapter.calls) >= 2,
                    timeout=5.0,
                    interval=0.02,
                    description="second wake dispatch replayed on restart",
                )
                assert len(adapter.calls) == 2
                frame2, _, _, _ = adapter.calls[1]
                assert frame2.target.session_id == "hermes-sess-v2"
            finally:
                bridge2.request_stop()
                await asyncio.wait_for(bridge_task, timeout=5.0)
    finally:
        if not bridge_task.done():
            bridge.request_stop()
            try:
                await asyncio.wait_for(bridge_task, timeout=5.0)
            except Exception:
                bridge_task.cancel()
        await store.close()
        await live.stop()


@pytest.mark.integration
async def test_e2e_fail_closed_allowlist_and_explicit_wildcard(tmp_path: Path) -> None:
    csrf_secret = "allowlist-csrf-secret-0123456789abcdef"

    def _make_cfg(port: int, allowed: list[str], db_name: str) -> ServerConfig:
        base_url = f"http://127.0.0.1:{port}"
        return ServerConfig(
            bind_host="127.0.0.1",
            bind_port=port,
            public_base_url=base_url,
            db_path=tmp_path / db_name,
            auth_mode=AuthMode.TAILSCALE_HEADER,
            allowed_tailscale_users=allowed,
            agent_token="a-tok",
            admin_token="adm-tok",
            csrf_secret=csrf_secret,
            scheduler_tick_sec=1.0,
        )

    # 1. Empty allowlist fails closed with 403
    p_empty = _find_free_port()
    live_empty = _LiveServer(create_app(_make_cfg(p_empty, [], "empty.db")), p_empty)
    await live_empty.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            r = await http.get(
                f"{live_empty.url}/api/v1/browser/artifacts",
                headers={"Tailscale-User-Login": "anyone@example.com"},
            )
            assert r.status_code == 403
    finally:
        await live_empty.stop()

    # 2. Explicit ["*"] allows authenticated Tailscale login
    p_wild = _find_free_port()
    live_wild = _LiveServer(create_app(_make_cfg(p_wild, ["*"], "wild.db")), p_wild)
    await live_wild.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            r = await http.get(
                f"{live_wild.url}/api/v1/browser/artifacts",
                headers={"Tailscale-User-Login": "anyone@example.com"},
            )
            assert r.status_code == 200
    finally:
        await live_wild.stop()

    # 3. Exact allowlist allows listed login and rejects others
    p_exact = _find_free_port()
    live_exact = _LiveServer(
        create_app(_make_cfg(p_exact, ["owner@example.com"], "exact.db")), p_exact
    )
    await live_exact.start()
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            ok = await http.get(
                f"{live_exact.url}/api/v1/browser/artifacts",
                headers={"Tailscale-User-Login": "owner@example.com"},
            )
            assert ok.status_code == 200
            denied = await http.get(
                f"{live_exact.url}/api/v1/browser/artifacts",
                headers={"Tailscale-User-Login": "other@example.com"},
            )
            assert denied.status_code == 403
    finally:
        await live_exact.stop()


@pytest.mark.integration
async def test_e2e_oversized_body_rejected_with_413(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "size.db",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=["owner@example.com"],
        agent_token="a-tok",
        admin_token="adm-tok",
        csrf_secret="size-csrf-secret-0123456789abcdef",
        scheduler_tick_sec=1.0,
    )
    live = _LiveServer(create_app(cfg), port)
    await live.start()
    try:
        oversized = b"x" * (5 * 1024 * 1024 + 128)
        async with httpx.AsyncClient(timeout=10.0) as http:
            # Declared Content-Length (unauthenticated -> still rejected 413 pre-auth)
            r_cl = await http.post(
                f"{base_url}/api/v1/artifacts",
                content=oversized,
                headers={"Content-Type": "application/json"},
            )
            assert r_cl.status_code == 413
            assert r_cl.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

            # Unauthenticated chunked streaming body is rejected 401 pre-body (zero bytes buffered)
            async def _chunks() -> Any:
                chunk = b"y" * (512 * 1024)
                for _ in range(11):
                    yield chunk

            r_stream_unauth = await http.post(
                f"{base_url}/api/v1/artifacts",
                content=_chunks(),
                headers={"Content-Type": "application/json"},
            )
            assert r_stream_unauth.status_code == 401

            # Authenticated chunked streaming body exceeding 5 MiB is rejected 413 mid-stream
            r_stream = await http.post(
                f"{base_url}/api/v1/artifacts",
                content=_chunks(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer a-tok",
                },
            )
            assert r_stream.status_code == 413
            assert r_stream.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    finally:
        await live.stop()


@pytest.mark.integration
async def test_e2e_bridge_token_rotate_and_revoke_disconnects_ws(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "rot.db",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=["owner@example.com"],
        agent_token="r-agent-tok",
        admin_token="r-admin-tok",
        csrf_secret="rot-csrf-secret-0123456789abcdef",
        bridge_tokens={"ws-rot": "orig-bridge-tok"},
        scheduler_tick_sec=0.2,
    )
    app = create_app(cfg)
    live = _LiveServer(app, port)
    await live.start()

    state_dir = tmp_path / "bridge_rot"
    state_dir.mkdir(parents=True, exist_ok=True)
    client_cfg = ClientConfig(
        server_url=base_url,
        bridge_token="orig-bridge-tok",
        client_id="ws-rot",
        state_dir=state_dir,
    )
    store = BridgeStateStore(client_cfg.bridge_db_path)
    await store.open()
    bridge = BridgeDaemonClient(
        client_cfg,
        state_store=store,
        adapters={},
        backoff_base_sec=0.1,
        backoff_max_sec=0.2,
    )
    bridge_task = asyncio.create_task(bridge.run())
    admin_headers = {"Authorization": "Bearer r-admin-tok", "Content-Type": "application/json"}
    try:
        await wait_until(
            lambda: bridge.connected and app.state.bridges.is_client_online("ws-rot"),
            timeout=5.0,
            interval=0.02,
            description="bridge online before rotation",
        )
        async with httpx.AsyncClient(timeout=5.0) as http:
            # Rotate token -> live WS disconnected with 4401 and old token cannot reconnect
            rot = await http.post(
                f"{base_url}/api/v1/admin/bridge-clients",
                json={"client_id": "ws-rot", "token": "new-bridge-tok"},
                headers=admin_headers,
            )
            assert rot.status_code == 201, rot.text
            assert rot.json()["disconnected"] is True

            await wait_until(
                lambda: not app.state.bridges.is_client_online("ws-rot"),
                timeout=3.0,
                interval=0.02,
                description="old WS disconnected after rotation",
            )
            # Reconnect using old token rejected via HTTP bridge endpoint
            old_probe = await http.get(
                f"{base_url}/api/v1/bridge/events/evt_missing",
                headers={"Authorization": "Bearer orig-bridge-tok", "X-Bridge-Client-Id": "ws-rot"},
            )
            assert old_probe.status_code == 401

            # Revoke client -> new token also rejected
            rev = await http.post(
                f"{base_url}/api/v1/admin/bridge-clients/ws-rot/revoke",
                headers=admin_headers,
            )
            assert rev.status_code == 200, rev.text
            assert rev.json()["revoked"] is True

            new_probe = await http.get(
                f"{base_url}/api/v1/bridge/events/evt_missing",
                headers={"Authorization": "Bearer new-bridge-tok", "X-Bridge-Client-Id": "ws-rot"},
            )
            assert new_probe.status_code == 401
    finally:
        bridge.request_stop()
        try:
            await asyncio.wait_for(bridge_task, timeout=5.0)
        except Exception:
            bridge_task.cancel()
        await store.close()
        await live.stop()


@pytest.mark.integration
async def test_e2e_debounced_live_coalescing_and_rate_limit(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    csrf_secret = "live-csrf-secret-0123456789abcdef"
    user_login = "owner@example.com"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "live.db",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=[user_login],
        agent_token="l-agent-tok",
        admin_token="l-admin-tok",
        csrf_secret=csrf_secret,
        bridge_tokens={"ws-live": "l-bridge-tok"},
        scheduler_tick_sec=1.0,
        wake_rate_limit_per_min=3,
    )
    app = create_app(cfg)
    live = _LiveServer(app, port)
    await live.start()

    agent_headers = {"Authorization": "Bearer l-agent-tok", "Content-Type": "application/json"}
    csrf_tok = sign_csrf_token(csrf_secret, f"ts:{user_login}")
    browser_headers = {
        "Tailscale-User-Login": user_login,
        "Origin": base_url,
        "Sec-Fetch-Site": "same-origin",
        "X-Artifact-CSRF": csrf_tok,
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            pub = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={
                    "title": "Live Debounce Test",
                    "html": "<p>live</p>",
                    "push_mode": PushMode.DEBOUNCED_LIVE.value,
                    "debounce_ms": 5000,
                    "await_input": True,
                    "harness": Harness.HERMES.value,
                    "session_id": "sess-live-1",
                    "origin_client_id": "ws-live",
                },
                headers=agent_headers,
            )
            assert pub.status_code == 201, pub.text
            artifact_id = pub.json()["artifact_id"]

            # 5 rapid draft saves coalesce into ONE queued event/delivery row
            # without starving the 3/min explicit submit wake bucket
            for rev in range(5):
                resp = await http.put(
                    f"{base_url}/api/v1/browser/artifacts/{artifact_id}/state",
                    json={
                        "expected_revision": rev,
                        "artifact_version": 1,
                        "mutation_id": str(uuid.uuid4()),
                        "state": {"step": rev + 1},
                    },
                    headers=browser_headers,
                )
                assert resp.status_code == 200, resp.text

            # Verify DB has exactly ONE event and ONE queued delivery updated in place
            db = app.state.db
            async with db._read_transaction() as conn:
                ev_rows = await (
                    await conn.execute(
                        "SELECT COUNT(*), MAX(state_snapshot_json) FROM events WHERE artifact_id = ?",
                        (artifact_id,),
                    )
                ).fetchone()
                del_rows = await (
                    await conn.execute(
                        "SELECT COUNT(*), MAX(status) FROM deliveries WHERE artifact_id = ?",
                        (artifact_id,),
                    )
                ).fetchone()
            assert ev_rows is not None and ev_rows[0] == 1
            assert json.loads(ev_rows[1]) == {"step": 5}
            assert del_rows is not None and del_rows[0] == 1
            assert del_rows[1] == DeliveryStatus.QUEUED.value

            # Explicit submit still succeeds despite >3 live draft saves
            sub = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/events",
                json={
                    "event_type": "user_submit",
                    "action": "submit_after_live",
                    "payload": {"ok": True},
                    "state": {"step": 6},
                    "expected_revision": 5,
                    "artifact_version": 1,
                    "client_event_id": str(uuid.uuid4()),
                },
                headers=browser_headers,
            )
            assert sub.status_code == 200, sub.text
    finally:
        await live.stop()


@pytest.mark.integration
async def test_e2e_delete_artifact_idempotency_replay_and_conflict(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "del.db",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=["owner@example.com"],
        agent_token="d-agent-tok",
        admin_token="d-admin-tok",
        csrf_secret="del-csrf-secret-0123456789abcdef",
        scheduler_tick_sec=1.0,
    )
    live = _LiveServer(create_app(cfg), port)
    await live.start()
    agent_headers = {"Authorization": "Bearer d-agent-tok", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            pub1 = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={"title": "Delete Me 1", "html": "<p>1</p>"},
                headers=agent_headers,
            )
            pub2 = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={"title": "Delete Me 2", "html": "<p>2</p>"},
                headers=agent_headers,
            )
            assert pub1.status_code == 201 and pub2.status_code == 201
            id1 = pub1.json()["artifact_id"]
            id2 = pub2.json()["artifact_id"]

            del_headers = {**agent_headers, "Idempotency-Key": "del-key-1"}
            d1 = await http.delete(f"{base_url}/api/v1/artifacts/{id1}", headers=del_headers)
            assert d1.status_code == 200, d1.text
            assert d1.json() == {"ok": True, "artifact_id": id1, "deleted": True}

            # Replay same Idempotency-Key on same artifact_id -> 200 replayed
            d1_rep = await http.delete(f"{base_url}/api/v1/artifacts/{id1}", headers=del_headers)
            assert d1_rep.status_code == 200, d1_rep.text
            assert d1_rep.headers.get("X-Idempotency-Replayed") == "true"
            assert d1_rep.json() == {"ok": True, "artifact_id": id1, "deleted": True}

            # Reusing same Idempotency-Key for a different artifact_id -> 409 conflict
            d_conflict = await http.delete(f"{base_url}/api/v1/artifacts/{id2}", headers=del_headers)
            assert d_conflict.status_code == 409

            # Confirm id1 is gone and id2 still exists
            assert (await http.get(f"{base_url}/api/v1/artifacts/{id1}", headers=agent_headers)).status_code == 404
            assert (await http.get(f"{base_url}/api/v1/artifacts/{id2}", headers=agent_headers)).status_code == 200
    finally:
        await live.stop()


@pytest.mark.integration
async def test_e2e_bridge_only_reconciliation_and_confirm_uncertain_retry(
    tmp_path: Path,
) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    csrf_secret = "uncertain-csrf-secret-0123456789abcdef"
    user_login = "owner@example.com"

    server_cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "server.db",
        sqlite_synchronous="FULL",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=[user_login],
        agent_token="u-agent-token",
        admin_token="u-admin-token",
        csrf_secret=csrf_secret,
        bridge_tokens={"ws-only": "u-bridge-token"},
        scheduler_tick_sec=0.1,
        sse_heartbeat_interval_sec=0.5,
        wake_rate_limit_per_min=100,
    )
    server_cfg.validate_startup()

    app = create_app(server_cfg)
    live = _LiveServer(app, port)
    await live.start()

    client_state_dir = tmp_path / "bridge_state"
    client_state_dir.mkdir(parents=True, exist_ok=True)
    # Deliberately NO agent_token on the bridge workstation!
    client_cfg = ClientConfig(
        server_url=base_url,
        agent_token="",
        bridge_token="u-bridge-token",
        client_id="ws-only",
        state_dir=client_state_dir,
        policy=BridgePolicy(allowed_cwds=[str(tmp_path)], allowed_profiles=["default"]),
    )

    adapter = FakeWakeAdapter(
        Harness.HERMES,
        result=WakeResult(
            outcome=WakeOutcome.ACCEPTED,
            accepted=True,
            harness_version="1.0-fake",
        ),
    )
    store = BridgeStateStore(client_cfg.bridge_db_path)
    await store.open()

    agent_headers = {"Authorization": "Bearer u-agent-token", "Content-Type": "application/json"}
    csrf_tok = sign_csrf_token(csrf_secret, f"ts:{user_login}")
    browser_headers = {
        "Tailscale-User-Login": user_login,
        "Origin": base_url,
        "Sec-Fetch-Site": "same-origin",
        "X-Artifact-CSRF": csrf_tok,
        "Content-Type": "application/json",
    }

    bridge_task: asyncio.Task[None] | None = None
    bridge: BridgeDaemonClient | None = None
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            pub = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={
                    "title": "Uncertain Retry Test",
                    "html": "<p>ok</p>",
                    "harness": Harness.HERMES.value,
                    "session_id": "hermes-sess-u1",
                    "origin_client_id": "ws-only",
                    "await_input": True,
                },
                headers=agent_headers,
            )
            assert pub.status_code == 201, pub.text
            artifact_id = pub.json()["artifact_id"]

            sub = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/events",
                json={
                    "event_type": "user_submit",
                    "action": "submit",
                    "payload": {"x": 1},
                    "state": {"x": 1},
                    "expected_revision": 0,
                    "artifact_version": 1,
                    "client_event_id": str(uuid.uuid4()),
                },
                headers=browser_headers,
            )
            assert sub.status_code == 200, sub.text
            delivery_id = sub.json()["delivery_id"]
            event_id = sub.json()["event_id"]

            # Simulate crash right after bridge persisted `received` -> `invoking` before spawn/ACK
            prior_frame = DeliveryDispatchFrame(
                delivery_id=delivery_id,
                lease_id="prior-lease",
                attempt=1,
                confirm_generation=0,
                lease_expires_at_ms=9_999_999_999_999,
                lease_deadline_at_ms=9_999_999_999_999,
                artifact=DispatchArtifactInfo(
                    artifact_id=artifact_id,
                    title="Uncertain Retry Test",
                    url=f"{base_url}/a/{artifact_id}",
                    version=1,
                ),
                target=DispatchTargetInfo(
                    binding_id="bnd-1",
                    binding_revision=1,
                    harness=Harness.HERMES,
                    session_id="hermes-sess-u1",
                    profile="default",
                ),
                event=DispatchEventInfo(
                    event_id=event_id,
                    seq=1,
                    event_type="user_submit",
                    action="submit",
                    payload={"x": 1},
                    state_snapshot={"x": 1},
                    state_revision=1,
                    created_at_ms=1_760_000_000_000,
                ),
            )
            await store.record_received(prior_frame)
            await store.mark_invoking(delivery_id, lease_id="prior-lease", attempt=1, confirm_generation=0)

            # Bridge-only token reconciliation endpoint must return 200 (never 401!)
            rec = await http.get(
                f"{base_url}/api/v1/bridge/events/{event_id}",
                headers={"Authorization": "Bearer u-bridge-token", "X-Bridge-Client-Id": "ws-only"},
            )
            assert rec.status_code == 200, rec.text
            assert rec.json()["acked_by_agent_at_ms"] is None

            bridge = BridgeDaemonClient(
                client_cfg,
                state_store=store,
                adapters={Harness.HERMES: adapter},
                backoff_base_sec=0.1,
                backoff_max_sec=0.3,
            )
            bridge_task = asyncio.create_task(bridge.run())

            # First dispatch must NOT reinvoke — it must park as uncertain
            art_state: dict[str, Any] = {}

            async def _is_uncertain() -> bool:
                nonlocal art_state
                ga = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                art_state = ga.json()
                return art_state["latest_delivery"]["status"] == DeliveryStatus.UNCERTAIN.value

            await wait_until(_is_uncertain, timeout=5.0, interval=0.02, description="delivery parked uncertain")
            assert art_state["latest_delivery"]["status"] == DeliveryStatus.UNCERTAIN.value
            assert len(adapter.calls) == 0

            # Now user explicitly confirms re-send -> confirm_generation bumps -> bridge MUST reinvoke once!
            retry_resp = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/retry-delivery",
                json={"delivery_id": delivery_id, "confirm_uncertain": True},
                headers=browser_headers,
            )
            assert retry_resp.status_code == 200, retry_resp.text

            await wait_until(
                lambda: len(adapter.calls) >= 1,
                timeout=5.0,
                interval=0.02,
                description="confirmed retry invokes adapter once",
            )
            assert len(adapter.calls) == 1

            ga_after: dict[str, Any] = {}

            async def _is_accepted() -> bool:
                nonlocal ga_after
                resp = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                ga_after = resp.json()
                return ga_after["latest_delivery"]["status"] in (
                    DeliveryStatus.ACCEPTED.value,
                    DeliveryStatus.DELIVERED.value,
                )

            await wait_until(_is_accepted, timeout=5.0, interval=0.02, description="confirmed retry accepted")
            assert ga_after["latest_delivery"]["status"] in (
                DeliveryStatus.ACCEPTED.value,
                DeliveryStatus.DELIVERED.value,
            )
    finally:
        if bridge is not None:
            bridge.request_stop()
        if bridge_task is not None and not bridge_task.done():
            try:
                await asyncio.wait_for(bridge_task, timeout=5.0)
            except Exception:
                bridge_task.cancel()
        await store.close()
        await live.stop()


def _make_minimal_png_bytes(width: int = 1, height: int = 1, pad_bytes: int = 0) -> bytes:
    header = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    payload = header + ihdr
    if pad_bytes > 0:
        payload += b"\x00" * pad_bytes
    return payload


def _make_minimal_mp4_bytes(size: int = 4096) -> bytes:
    ftyp = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    return ftyp + b"\x00" * max(0, size - len(ftyp))


@pytest.mark.integration
async def test_e2e_v02_media_tailscale_header_lifecycle(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    user_login = "owner@example.com"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "media_ts.db",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=[user_login],
        agent_token="m-agent-tok",
        admin_token="m-admin-tok",
        csrf_secret="media-ts-csrf-secret-0123456789abcdef",
        scheduler_tick_sec=1.0,
    )
    app = create_app(cfg)
    live = _LiveServer(app, port)
    await live.start()
    agent_headers = {"Authorization": "Bearer m-agent-tok"}
    browser_headers = {"Tailscale-User-Login": user_login}
    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            # 1. Reserve artifact ID before uploading media (zero broken HTML, single v1 publish)
            res = await http.post(f"{base_url}/api/v1/artifacts/reserve", headers=agent_headers)
            assert res.status_code == 201, res.text
            art_id = res.json()["artifact_id"]

            # 2. Stream a >5 MiB PNG upload (bypassing the 5 MiB JSON limit)
            png_bytes = _make_minimal_png_bytes(16, 9, pad_bytes=5 * 1024 * 1024 + 64)

            async def _png_chunks() -> Any:
                step = 256 * 1024
                for off in range(0, len(png_bytes), step):
                    yield png_bytes[off : off + step]

            up = await http.post(
                f"{base_url}/api/v1/artifacts/{art_id}/media",
                content=_png_chunks(),
                headers={
                    **agent_headers,
                    "Content-Type": "image/png",
                    "X-Media-Filename": "hero.png",
                    "Idempotency-Key": "up-ts-1",
                },
            )
            assert up.status_code == 201, up.text
            media = up.json()
            media_id = media["media_id"]
            assert media["width"] == 16 and media["height"] == 9
            assert media["size_bytes"] == len(png_bytes)
            assert media["src"] == f"/media/{art_id}/{media_id}"

            # 3. Publish directly to version 1 referencing the uploaded media
            html = (
                f'<!doctype html><html><body>'
                f'<img src="{media["src"]}" alt="Hero">'
                f'</body></html>'
            )
            pub = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={
                    "title": "Media Gallery",
                    "html": html,
                    "reserved_artifact_id": art_id,
                },
                headers={**agent_headers, "Content-Type": "application/json"},
            )
            assert pub.status_code == 201, pub.text
            assert pub.json()["artifact_id"] == art_id
            assert pub.json()["version"] == 1

            # 4. Viewer page has scoped CSP and fullscreen iframe attributes
            page = await http.get(f"{base_url}/a/{art_id}", headers=browser_headers)
            assert page.status_code == 200
            csp = page.headers.get("content-security-policy", "")
            assert f"{base_url}/media/{art_id}/" in csp
            assert 'allow="fullscreen"' in page.text
            assert "allowfullscreen" in page.text

            # 5. Range 206, ETag 304, HEAD ignoring Range, and 416 unsatisfiable
            etag = f'"{media["sha256"]}"'
            r_206 = await http.get(
                f"{base_url}{media['src']}",
                headers={**browser_headers, "Range": "bytes=0-15"},
            )
            assert r_206.status_code == 206
            assert r_206.content == png_bytes[:16]
            assert r_206.headers["content-range"] == f"bytes 0-15/{len(png_bytes)}"
            assert r_206.headers["x-content-type-options"] == "nosniff"
            assert r_206.headers["cross-origin-resource-policy"] == "cross-origin"

            r_304 = await http.get(
                f"{base_url}{media['src']}",
                headers={**browser_headers, "If-None-Match": etag},
            )
            assert r_304.status_code == 304

            r_head = await http.head(
                f"{base_url}{media['src']}",
                headers={**browser_headers, "Range": "bytes=0-15"},
            )
            assert r_head.status_code == 200
            assert int(r_head.headers["content-length"]) == len(png_bytes)

            r_416 = await http.get(
                f"{base_url}{media['src']}",
                headers={**browser_headers, "Range": f"bytes={len(png_bytes) + 10}-"},
            )
            assert r_416.status_code == 416

            # 6. Delete artifact cascades disk cleanup cleanly
            media_dir = cfg.media_dir / art_id
            assert media_dir.is_dir()
            d = await http.delete(f"{base_url}/api/v1/artifacts/{art_id}", headers=agent_headers)
            assert d.status_code == 200, d.text
            assert not media_dir.exists()
    finally:
        await live.stop()


@pytest.mark.integration
async def test_e2e_v02_media_bearer_only_capability_token(tmp_path: Path) -> None:
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    csrf_secret = "media-bearer-csrf-secret-0123456789abcdef"
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=port,
        public_base_url=base_url,
        db_path=tmp_path / "media_bearer.db",
        auth_mode=AuthMode.BEARER_ONLY,
        browser_token="b-browser-tok",
        agent_token="b-agent-tok",
        admin_token="b-admin-tok",
        csrf_secret=csrf_secret,
        bridge_tokens={"ws-b": "b-bridge-tok"},
        media_token_ttl_sec=600,
        scheduler_tick_sec=1.0,
    )
    live = _LiveServer(create_app(cfg), port)
    await live.start()
    agent_headers = {"Authorization": "Bearer b-agent-tok"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            # Reserve & upload video for artifact A + publish artifact B
            res_a = await http.post(f"{base_url}/api/v1/artifacts/reserve", headers=agent_headers)
            assert res_a.status_code == 201
            art_a = res_a.json()["artifact_id"]

            mp4_bytes = _make_minimal_mp4_bytes(8192)
            up = await http.post(
                f"{base_url}/api/v1/artifacts/{art_a}/media",
                content=mp4_bytes,
                headers={
                    **agent_headers,
                    "Content-Type": "video/mp4",
                    "X-Media-Filename": "clip.mp4",
                },
            )
            assert up.status_code == 201, up.text
            src_a = up.json()["src"]

            pub_a = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={
                    "title": "Video Demo",
                    "html": f'<video controls playsinline src="{src_a}#t=0.5"></video>',
                    "reserved_artifact_id": art_a,
                },
                headers={**agent_headers, "Content-Type": "application/json"},
            )
            assert pub_a.status_code == 201, pub_a.text

            pub_b = await http.post(
                f"{base_url}/api/v1/artifacts",
                json={"title": "Other Artifact", "html": "<p>other</p>"},
                headers={**agent_headers, "Content-Type": "application/json"},
            )
            assert pub_b.status_code == 201
            art_b = pub_b.json()["artifact_id"]

            # Login browser session to obtain cookie + CSRF
            login = await http.post(
                f"{base_url}/api/v1/browser/auth/session",
                json={"token": "b-browser-tok"},
                headers={"Origin": base_url, "Sec-Fetch-Site": "same-origin"},
            )
            assert login.status_code == 200, login.text
            csrf_tok = login.json()["csrf_token"]

            # /render mints ?mt= token and rewrites <video src="..."> preserving #t=0.5
            render = await http.get(f"{base_url}/api/v1/browser/artifacts/{art_a}/render")
            assert render.status_code == 200, render.text
            r_data = render.json()
            mt_a = r_data["media_token"]
            assert mt_a
            assert f"mt={mt_a}" in r_data["srcdoc"]
            assert "#t=0.5" in r_data["srcdoc"]

            # Unauthenticated fetch with valid ?mt= works (for opaque-origin srcdoc iframe)
            async with httpx.AsyncClient(timeout=10.0) as anon:
                ok_range = await anon.get(
                    f"{base_url}{src_a}?mt={mt_a}",
                    headers={"Range": "bytes=0-31"},
                )
                assert ok_range.status_code == 206
                assert ok_range.content == mp4_bytes[:32]
                cc = ok_range.headers.get("cache-control", "")
                assert "private" in cc and "max-age=" in cc

                # Agent & bridge tokens MUST be rejected on /media/
                for bad_tok in ("b-agent-tok", "b-bridge-tok"):
                    bad_auth = await anon.get(
                        f"{base_url}{src_a}",
                        headers={"Authorization": f"Bearer {bad_tok}"},
                    )
                    assert bad_auth.status_code == 401

            # Refresh token for artifact B and confirm cross-artifact rejection on A
            ref_b = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{art_b}/media-token",
                headers={
                    "Origin": base_url,
                    "Sec-Fetch-Site": "same-origin",
                    "X-Artifact-CSRF": csrf_tok,
                },
            )
            assert ref_b.status_code == 200, ref_b.text
            mt_b = ref_b.json()["media_token"]
            async with httpx.AsyncClient(timeout=10.0) as anon:
                cross = await anon.get(f"{base_url}{src_a}?mt={mt_b}")
                assert cross.status_code == 401
    finally:
        await live.stop()
