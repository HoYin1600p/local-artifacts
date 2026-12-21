"""End-to-end integration tests: real FastAPI server + SQLite WAL + real WS bridge + FakeWakeAdapter."""

from __future__ import annotations

import asyncio
import socket
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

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
            for _ in range(100):
                try:
                    resp = await client.get(f"{self.url}/api/v1/health")
                    if resp.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
        raise RuntimeError("Live test server did not become healthy in time")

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

    from conftest import FakeWakeAdapter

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
        for _ in range(100):
            if bridge.connected and app.state.bridges.is_client_online("ws-int"):
                break
            await asyncio.sleep(0.05)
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

            for _ in range(100):
                if len(adapter.calls) >= 1:
                    break
                await asyncio.sleep(0.05)
            assert len(adapter.calls) == 1
            dispatched_frame, dispatched_prompt, _, _ = adapter.calls[0]
            assert dispatched_frame.target.session_id == "hermes-sess-v1"
            assert event_id in dispatched_prompt
            assert "approve_plan" in dispatched_prompt

            # Wait for ACK & lineage rotation to persist on server
            art_after: dict[str, Any] = {}
            for _ in range(100):
                ga = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                assert ga.status_code == 200
                art_after = ga.json()
                if (
                    art_after["latest_delivery"]["status"] in (
                        DeliveryStatus.ACCEPTED.value,
                        DeliveryStatus.DELIVERED.value,
                    )
                    and art_after["artifact"]["session_id"] == "hermes-sess-v2"
                ):
                    break
                await asyncio.sleep(0.05)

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
            for _ in range(40):
                if not app.state.bridges.is_client_online("ws-int"):
                    break
                await asyncio.sleep(0.05)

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
                for _ in range(100):
                    if len(adapter.calls) >= 2:
                        break
                    await asyncio.sleep(0.05)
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

    from conftest import FakeWakeAdapter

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
            from local_artifacts.core.protocol import (
                DeliveryDispatchFrame,
                DispatchArtifactInfo,
                DispatchEventInfo,
                DispatchTargetInfo,
            )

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
            for _ in range(100):
                ga = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                art_state = ga.json()
                if art_state["latest_delivery"]["status"] == DeliveryStatus.UNCERTAIN.value:
                    break
                await asyncio.sleep(0.05)
            assert art_state["latest_delivery"]["status"] == DeliveryStatus.UNCERTAIN.value
            assert len(adapter.calls) == 0

            # Now user explicitly confirms re-send -> confirm_generation bumps -> bridge MUST reinvoke once!
            retry_resp = await http.post(
                f"{base_url}/api/v1/browser/artifacts/{artifact_id}/retry-delivery",
                json={"delivery_id": delivery_id, "confirm_uncertain": True},
                headers=browser_headers,
            )
            assert retry_resp.status_code == 200, retry_resp.text

            for _ in range(100):
                if len(adapter.calls) >= 1:
                    break
                await asyncio.sleep(0.05)
            assert len(adapter.calls) == 1

            for _ in range(100):
                ga = await http.get(f"{base_url}/api/v1/artifacts/{artifact_id}", headers=agent_headers)
                if ga.json()["latest_delivery"]["status"] in (
                    DeliveryStatus.ACCEPTED.value,
                    DeliveryStatus.DELIVERED.value,
                ):
                    break
                await asyncio.sleep(0.05)
            assert ga.json()["latest_delivery"]["status"] in (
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
