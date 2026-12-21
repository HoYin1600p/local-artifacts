"""Tests for BridgeStateStore, DeliveryDispatcher, BridgeDaemonClient WS/HTTP, and main daemon."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from conftest import FakeWakeAdapter, wait_until

from local_artifacts.bridge.dispatcher import DeliveryDispatcher, _ActiveLease
from local_artifacts.bridge.http_fallback import query_event_ack_status
from local_artifacts.bridge.main import (
    SecretRedactingFilter,
    SingleInstanceLock,
    configure_bridge_logging,
    start_health_server,
)
from local_artifacts.bridge.main import main as bridge_main
from local_artifacts.bridge.state_store import BridgeStateStore
from local_artifacts.bridge.ws_client import (
    BridgeDaemonClient,
    compute_backoff_delay,
    detect_sleep_resume_jump,
)
from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import BridgePolicy, ClientConfig
from local_artifacts.core.constants import Harness, LedgerState, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import (
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)


def _make_dispatch(
    delivery_id: str = "del_1",
    *,
    event_id: str = "evt_1",
    artifact_id: str = "art_1",
    binding_id: str = "bind_1",
    binding_revision: int = 1,
    lease_id: str = "lease_1",
    harness: Harness = Harness.HERMES,
    session_id: str = "sess_1",
    seq: int = 1,
    attempt: int = 1,
    confirm_generation: int = 0,
    payload: dict[str, Any] | None = None,
) -> DeliveryDispatchFrame:
    return DeliveryDispatchFrame(
        delivery_id=delivery_id,
        lease_id=lease_id,
        attempt=attempt,
        confirm_generation=confirm_generation,
        lease_expires_at_ms=1_760_000_090_000,
        lease_deadline_at_ms=1_760_000_600_000,
        artifact=DispatchArtifactInfo(
            artifact_id=artifact_id,
            title="Approval Form",
            url="https://artifacts.example.test/a/art_1",
            version=1,
        ),
        target=DispatchTargetInfo(
            binding_id=binding_id,
            binding_revision=binding_revision,
            harness=harness,
            session_id=session_id,
            profile="default",
            fallback_target={},
        ),
        event=DispatchEventInfo(
            event_id=event_id,
            seq=seq,
            event_type="user_submit",
            action="approve",
            payload=payload or {"choice": "yes"},
            state_snapshot={"choice": "yes"},
            state_revision=1,
            created_at_ms=1_760_000_000_000,
        ),
    )


async def test_state_store_persists_invoking_before_subprocess(tmp_path: Path) -> None:
    clock = FakeClock()
    store = BridgeStateStore(tmp_path / "bridge_state.db", clock=clock)
    await store.open()
    try:
        # Verify WAL and synchronous=FULL
        assert store._conn is not None
        async with store._conn.execute("PRAGMA journal_mode") as cur:
            assert (await cur.fetchone())[0].lower() == "wal"
        async with store._conn.execute("PRAGMA synchronous") as cur:
            # 2 == FULL
            assert (await cur.fetchone())[0] == 2

        observed_state: list[LedgerState] = []
        adapter = FakeWakeAdapter(Harness.HERMES)

        async def _check_invoking(frame: DeliveryDispatchFrame, *_: Any) -> WakeResult:
            entry = await store.get_delivery(frame.delivery_id)
            assert entry is not None
            observed_state.append(entry.state)
            return WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True)

        adapter.set_hook(_check_invoking)

        acks: list[dict[str, Any]] = []

        async def _send_ack(did: str, lid: str, **kwargs: Any) -> bool:
            acks.append({"delivery_id": did, "lease_id": lid, **kwargs})
            return True

        async def _send_nack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_hb(*_: Any) -> bool:
            return True

        async def _reconcile(*_: Any) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_send_hb,
            reconcile_event=_reconcile,
        )

        frame = _make_dispatch("del_invoking_check")
        await dispatcher.dispatch(frame)

        assert observed_state == [LedgerState.INVOKING]
        entry = await store.get_delivery("del_invoking_check")
        assert entry is not None
        assert entry.state == LedgerState.ACCEPTED
        assert len(acks) == 1
    finally:
        await store.close()


async def test_replay_accepted_does_not_reinvoke_and_resends_ack(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        adapter = FakeWakeAdapter(Harness.HERMES)
        acks: list[tuple[str, str, WakeOutcome]] = []

        async def _send_ack(did: str, lid: str, *, outcome: WakeOutcome = WakeOutcome.ACCEPTED, **_: Any) -> bool:
            acks.append((did, lid, outcome))
            return True

        async def _noop(*_: Any, **__: Any) -> bool:
            return True

        async def _reconcile(*_: Any) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(),
            send_ack=_send_ack,
            send_nack=_noop,
            send_heartbeat=_noop,
            reconcile_event=_reconcile,
        )

        frame1 = _make_dispatch("del_dup", lease_id="lease_1")
        frame2 = _make_dispatch("del_dup", lease_id="lease_2", attempt=2)
        await dispatcher.dispatch(frame1)
        await dispatcher.dispatch(frame2)

        assert len(adapter.calls) == 1
        assert acks == [
            ("del_dup", "lease_1", WakeOutcome.ACCEPTED),
            ("del_dup", "lease_2", WakeOutcome.ACCEPTED),
        ]
    finally:
        await store.close()


async def test_replay_invoking_reconciles_acked_event_as_completed(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        frame = _make_dispatch("del_crash_acked", event_id="evt_acked", lease_id="lease_2", attempt=2)
        await store.record_received(frame)
        await store.mark_invoking("del_crash_acked", lease_id="lease_1", attempt=1)

        adapter = FakeWakeAdapter(Harness.HERMES)
        acks: list[tuple[str, str, WakeOutcome]] = []
        nacks: list[dict[str, Any]] = []

        async def _send_ack(did: str, lid: str, *, outcome: WakeOutcome = WakeOutcome.ACCEPTED, **_: Any) -> bool:
            acks.append((did, lid, outcome))
            return True

        async def _send_nack(did: str, lid: str, **kwargs: Any) -> bool:
            nacks.append({"did": did, "lid": lid, **kwargs})
            return True

        async def _hb(*_: Any) -> bool:
            return True

        async def _reconcile(event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
            assert event_id == "evt_acked"
            return True, {"event_id": event_id, "acked_by_agent_at_ms": 1_760_000_005_000}, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(auto_retry_uncertain=False),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_hb,
            reconcile_event=_reconcile,
        )

        await dispatcher.dispatch(frame)

        assert len(adapter.calls) == 0
        assert len(nacks) == 0
        assert acks == [("del_crash_acked", "lease_2", WakeOutcome.COMPLETED)]
        entry = await store.get_delivery("del_crash_acked")
        assert entry is not None
        assert entry.state == LedgerState.COMPLETED
        assert entry.outcome == WakeOutcome.COMPLETED

        # A second replay MUST still send WakeOutcome.COMPLETED without re-invoking the adapter
        frame_replay = _make_dispatch("del_crash_acked", event_id="evt_acked", lease_id="lease_3", attempt=3)
        await dispatcher.dispatch(frame_replay)
        assert len(adapter.calls) == 0
        assert len(nacks) == 0
        assert acks == [
            ("del_crash_acked", "lease_2", WakeOutcome.COMPLETED),
            ("del_crash_acked", "lease_3", WakeOutcome.COMPLETED),
        ]
    finally:
        await store.close()


async def test_replay_invoking_unacked_nacks_uncertain_unless_policy_enabled(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        frame = _make_dispatch("del_unc", event_id="evt_unc", lease_id="lease_2", attempt=2)
        await store.record_received(frame)
        await store.mark_invoking("del_unc", lease_id="lease_1", attempt=1)

        adapter = FakeWakeAdapter(Harness.HERMES)
        nacks: list[dict[str, Any]] = []

        async def _send_ack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_nack(did: str, lid: str, **kwargs: Any) -> bool:
            nacks.append({"did": did, "lid": lid, **kwargs})
            return True

        async def _hb(*_: Any) -> bool:
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, {"acked_by_agent_at_ms": None}, ""

        dispatcher_safe = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(auto_retry_uncertain=False),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_hb,
            reconcile_event=_reconcile,
        )
        await dispatcher_safe.dispatch(frame)
        assert len(adapter.calls) == 0
        assert nacks == [
            {
                "did": "del_unc",
                "lid": "lease_2",
                "retryable": False,
                "uncertain": True,
                "error": "previous_invocation_uncertain",
            }
        ]
        entry = await store.get_delivery("del_unc")
        assert entry is not None and entry.state == LedgerState.UNKNOWN

        # Explicit opt-in auto_retry_uncertain=True allows re-invocation
        dispatcher_retry = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(auto_retry_uncertain=True),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_hb,
            reconcile_event=_reconcile,
        )
        await dispatcher_retry.dispatch(frame)
        assert len(adapter.calls) == 1
        entry_after = await store.get_delivery("del_unc")
        assert entry_after is not None and entry_after.state == LedgerState.ACCEPTED
    finally:
        await store.close()


async def test_dispatcher_fifo_per_binding_and_lease_heartbeat_stops_on_loss(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        order: list[str] = []
        hb_events: list[str] = []
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        adapter = FakeWakeAdapter(Harness.HERMES)

        async def _hook(frame: DeliveryDispatchFrame, *_: Any) -> WakeResult:
            order.append(f"start:{frame.delivery_id}")
            if frame.delivery_id == "del_a1":
                first_started.set()
                await release_first.wait()
            order.append(f"end:{frame.delivery_id}")
            return WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True)

        adapter.set_hook(_hook)

        async def _send_ack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_nack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_hb(did: str, lid: str) -> bool:
            hb_events.append(f"{did}:{lid}")
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_send_hb,
            reconcile_event=_reconcile,
            max_in_flight=2,
            heartbeat_interval_sec=0.03,
        )

        t1 = dispatcher.submit_dispatch(_make_dispatch("del_a1", binding_id="bind_same", lease_id="l1"))
        await first_started.wait()
        t2 = dispatcher.submit_dispatch(_make_dispatch("del_a2", binding_id="bind_same", lease_id="l2"))

        # Wait for at least one heartbeat for BOTH active and queued deliveries, then lose del_a1's lease
        await wait_until(
            lambda: hb_events.count("del_a1:l1") >= 1 and hb_events.count("del_a2:l2") >= 1,
            description="initial heartbeats for both active and queued deliveries",
        )
        a1_before_loss = hb_events.count("del_a1:l1")
        a2_before_loss = hb_events.count("del_a2:l2")
        dispatcher.handle_lease_lost("del_a1", "l1")
        await wait_until(
            lambda: hb_events.count("del_a2:l2") > a2_before_loss,
            description="del_a2 continues heartbeating after del_a1 lease loss",
        )
        assert hb_events.count("del_a1:l1") == a1_before_loss  # del_a1 stopped immediately on lease_lost

        release_first.set()
        await asyncio.gather(t1, t2)

        assert order == ["start:del_a1", "end:del_a1", "start:del_a2", "end:del_a2"]
    finally:
        await store.close()


async def test_ws_client_auth_pending_ack_flush_and_http_fallback(tmp_path: Path) -> None:
    received_headers: dict[str, str] = {}
    received_frames: list[dict[str, Any]] = []
    connections = 0
    dispatch_event = asyncio.Event()
    ack_flushed_event = asyncio.Event()

    async def _ws_handler(ws: Any) -> None:
        nonlocal connections
        connections += 1
        req_headers = ws.request.headers
        received_headers["authorization"] = req_headers.get("Authorization", "")
        received_headers["x-bridge-client-id"] = req_headers.get("X-Bridge-Client-Id", "")

        raw_hello = await ws.recv()
        hello = json.loads(raw_hello)
        received_frames.append(hello)
        assert hello["type"] == "bridge.hello"

        await ws.send(
            json.dumps(
                {
                    "type": "bridge.welcome",
                    "protocol_version": 1,
                    "client_id": "workstation-1",
                    "connection_generation": connections,
                    "server_time_ms": 1_760_000_000_000,
                    "lease_ttl_ms": 90_000,
                    "req_id": hello["req_id"],
                }
            )
        )

        if connections == 1:
            # First connection sends a dispatch then closes before ACK arrives
            frame = _make_dispatch("del_ws_1", lease_id="lease_ws_1")
            await ws.send(frame.model_dump_json())
            dispatch_event.set()
            async for msg in ws:
                data = json.loads(msg)
                received_frames.append(data)
                if data["type"] == "delivery.ack":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "delivery.ack_ok",
                                "delivery_id": data["delivery_id"],
                                "lease_id": data["lease_id"],
                                "req_id": data["req_id"],
                            }
                        )
                    )
                    seen_acks = {
                        f["delivery_id"] for f in received_frames if f.get("type") == "delivery.ack"
                    }
                    if {"del_pending_0", "del_ws_1"}.issubset(seen_acks):
                        ack_flushed_event.set()
        else:
            async for msg in ws:
                data = json.loads(msg)
                received_frames.append(data)
                if data["type"] == "delivery.ack":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "delivery.ack_ok",
                                "delivery_id": data["delivery_id"],
                                "lease_id": data["lease_id"],
                                "req_id": data["req_id"],
                            }
                        )
                    )
                    seen_acks = {
                        f["delivery_id"] for f in received_frames if f.get("type") == "delivery.ack"
                    }
                    if {"del_pending_0", "del_ws_1"}.issubset(seen_acks):
                        ack_flushed_event.set()

    async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = ClientConfig(
            server_url=f"http://127.0.0.1:{port}",
            agent_token="test-agent-tok",
            bridge_token="test-bridge-tok",
            client_id="workstation-1",
            state_dir=tmp_path / "state",
            policy=BridgePolicy(allowed_profiles=["default"]),
        )
        store = BridgeStateStore(cfg.bridge_db_path)
        await store.open()

        # Pre-seed a pending ACK to confirm reconnect flushes it automatically
        await store.enqueue_pending_ack(
            "del_pending_0",
            "lease_pending_0",
            outcome=WakeOutcome.QUEUED,
        )

        http_calls: list[tuple[str, dict[str, Any]]] = []

        def _http_handler(request: httpx.Request) -> httpx.Response:
            http_calls.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={"ok": True})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(_http_handler))
        adapter = FakeWakeAdapter(Harness.HERMES)
        client = BridgeDaemonClient(
            cfg,
            state_store=store,
            adapters={Harness.HERMES: adapter},
            http_client=http_client,
            backoff_base_sec=0.05,
            backoff_max_sec=0.2,
            req_timeout_sec=2.0,
        )

        task = asyncio.create_task(client.run())
        try:
            await asyncio.wait_for(dispatch_event.wait(), timeout=3.0)
            await asyncio.wait_for(ack_flushed_event.wait(), timeout=3.0)
            await wait_until(
                _no_pending_acks(store),
                description="pending ACKs flushed and removed from SQLite",
            )

            assert received_headers["authorization"] == "Bearer test-bridge-tok"
            assert received_headers["x-bridge-client-id"] == "workstation-1"
            assert await store.count_pending_acks() == 0
            ack_ids = [f["delivery_id"] for f in received_frames if f.get("type") == "delivery.ack"]
            assert "del_pending_0" in ack_ids
            assert "del_ws_1" in ack_ids

            # Health snapshot exposes only allowed keys (no paths or server URL)
            snap = await client.health_snapshot()
            assert set(snap.keys()) == {
                "ok",
                "connected",
                "last_server_contact_ms",
                "last_lease_heartbeat_ms",
                "last_successful_heartbeat_ms",
                "active_leases",
                "pending_local_acks",
                "uncertain_deliveries",
                "adapter_availability",
                "last_connection_error_code",
            }
            assert str(tmp_path) not in json.dumps(snap)
            assert "127.0.0.1" not in json.dumps(snap)
        finally:
            client.request_stop()
            await asyncio.wait_for(task, timeout=3.0)

        # After WS disconnect, send_ack/nack/heartbeat fall back to HTTP POST
        assert await client.send_ack("del_http", "lease_h", outcome=WakeOutcome.ACCEPTED) is True
        assert await client.send_nack("del_http", "lease_h", retryable=True, error="busy") is True
        assert await client.send_heartbeat("del_http", "lease_h") is True
        assert [u.rsplit("/", 1)[-1] for u, _ in http_calls] == ["ack", "nack", "heartbeat"]

        await http_client.aclose()
        await store.close()


async def test_pending_ack_saved_when_both_ws_and_http_fail(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        adapter = FakeWakeAdapter(Harness.HERMES)

        async def _fail_ack(*_: Any, **__: Any) -> bool:
            return False

        async def _noop(*_: Any, **__: Any) -> bool:
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(),
            send_ack=_fail_ack,
            send_nack=_noop,
            send_heartbeat=_noop,
            reconcile_event=_reconcile,
        )
        await dispatcher.dispatch(_make_dispatch("del_offline", lease_id="lease_off"))
        pending = await store.list_pending_acks()
        assert len(pending) == 1
        assert pending[0].delivery_id == "del_offline"
        assert pending[0].kind == "ack"
    finally:
        await store.close()


def test_backoff_and_sleep_resume_detection() -> None:
    assert 0.5 <= compute_backoff_delay(0) <= 1.0
    assert compute_backoff_delay(100, rng=lambda lo, hi: hi) == 60.0
    assert detect_sleep_resume_jump(100.0, 1_000.0, 102.0, 1_002.0) is False
    assert detect_sleep_resume_jump(100.0, 1_000.0, 102.0, 1_040.0) is True


def test_single_instance_lock_and_log_redaction(tmp_path: Path) -> None:
    lock_path = tmp_path / "bridge.lock"
    lock1 = SingleInstanceLock(lock_path)
    lock2 = SingleInstanceLock(lock_path)
    lock1.acquire()
    try:
        with pytest.raises(RuntimeError):
            lock2.acquire()
    finally:
        lock1.release()

    # Re-acquiring succeeds after release
    lock2.acquire()
    lock2.release()

    log_path = configure_bridge_logging(tmp_path, secrets=("super-secret-token-xyz",))
    logger = logging.getLogger("local_artifacts.bridge.test_redact")
    logger.info("Authorization: Bearer abcdef123456 tok=super-secret-token-xyz <artifact_event>pw=99</artifact_event>")
    for h in logging.getLogger("local_artifacts.bridge").handlers:
        h.flush()
    text = log_path.read_text(encoding="utf-8")
    assert "abcdef123456" not in text
    assert "super-secret-token-xyz" not in text
    assert "pw=99" not in text
    assert "[REDACTED]" in text

    # Traceback redaction via SecretRedactingFormatter
    try:
        raise RuntimeError("Bearer tbsecret999 leaked super-secret-token-xyz")
    except RuntimeError:
        logger.exception("boom")
    for h in logging.getLogger("local_artifacts.bridge").handlers:
        h.flush()
    text_after = log_path.read_text(encoding="utf-8")
    assert "tbsecret999" not in text_after
    assert "super-secret-token-xyz" not in text_after


async def test_loopback_health_server_strict_keys() -> None:
    async def _snap() -> dict[str, Any]:
        return {
            "ok": True,
            "connected": True,
            "last_successful_heartbeat_ms": 1_760_000_000_000,
            "active_leases": 1,
            "pending_local_acks": 0,
            "uncertain_deliveries": 0,
            "adapter_availability": {"hermes": True, "codex": False, "antigravity": True},
            "last_connection_error_code": "",
            # Attempt to sneak forbidden fields — server MUST strip them
            "server_url": "https://secret.example.test",
            "db_path": "/home/example/bridge_state.db",
        }

    server = await start_health_server(0, _snap)
    port = server.sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"http://127.0.0.1:{port}/health")
            assert resp.status_code == 200
            data = resp.json()
            assert "server_url" not in data
            assert "db_path" not in data
            assert data["ok"] is True
            assert data["connected"] is True

            resp404 = await client.get(f"http://127.0.0.1:{port}/other")
            assert resp404.status_code == 404
    finally:
        server.close()
        await server.wait_closed()


async def test_state_store_reconcile_via_http() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer agent-tok"
        assert request.url.path == "/api/v1/events/evt_99"
        return httpx.Response(200, json={"event_id": "evt_99", "acked_by_agent_at_ms": 12345})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        acked, data, err = await query_event_ack_status(
            server_url="https://artifacts.example.test",
            event_id="evt_99",
            agent_token="agent-tok",
            http_client=http_client,
        )
    assert acked is True
    assert err == ""
    assert data is not None and data["event_id"] == "evt_99"

    # When bridge_token is configured, MUST call bridge-scoped endpoint (never agent endpoint!)
    def _bridge_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer bridge-tok"
        assert request.headers["X-Bridge-Client-Id"] == "ws-1"
        assert request.url.path == "/api/v1/bridge/events/evt_100"
        return httpx.Response(200, json={"event_id": "evt_100", "acked_by_agent_at_ms": 54321})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_bridge_handler)) as http_client:
        acked2, data2, err2 = await query_event_ack_status(
            server_url="https://artifacts.example.test",
            event_id="evt_100",
            agent_token="should-not-be-used",
            bridge_token="bridge-tok",
            client_id="ws-1",
            http_client=http_client,
        )
    assert acked2 is True
    assert err2 == ""
    assert data2 is not None and data2["event_id"] == "evt_100"


async def test_confirm_generation_migration_and_single_retry_gate(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_bridge.db"
    # Create legacy table without last_confirm_generation column
    raw_conn = sqlite3.connect(str(db_path))
    raw_conn.execute(
        """
        CREATE TABLE deliveries_ledger (
            delivery_id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            artifact_id TEXT NOT NULL,
            binding_id TEXT NOT NULL,
            lease_id TEXT NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 1,
            state TEXT NOT NULL,
            outcome TEXT,
            resolved_session_id TEXT,
            expected_binding_revision INTEGER,
            last_error TEXT,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    raw_conn.execute(
        """
        INSERT INTO deliveries_ledger (
            delivery_id, event_id, artifact_id, binding_id, lease_id, attempt,
            state, created_at_ms, updated_at_ms
        ) VALUES ('del_cg', 'evt_cg', 'art_1', 'bind_cg', 'l1', 1, 'unknown', 100, 100)
        """
    )
    raw_conn.commit()
    raw_conn.close()

    store = BridgeStateStore(db_path)
    await store.open()
    try:
        adapter = FakeWakeAdapter(Harness.HERMES)
        nacks: list[dict[str, Any]] = []

        async def _send_ack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_nack(did: str, lid: str, **kwargs: Any) -> bool:
            nacks.append({"did": did, "lid": lid, **kwargs})
            return True

        async def _hb(*_: Any) -> bool:
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(auto_retry_uncertain=False),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_hb,
            reconcile_event=_reconcile,
        )

        # confirm_generation=0 matches legacy default 0 -> blocked
        await dispatcher.dispatch(_make_dispatch("del_cg", event_id="evt_cg", binding_id="bind_cg", lease_id="l2", confirm_generation=0))
        assert len(adapter.calls) == 0
        assert len(nacks) == 1 and nacks[0]["uncertain"] is True

        # confirm_generation=1 > 0 -> allowed once!
        await dispatcher.dispatch(_make_dispatch("del_cg", event_id="evt_cg", binding_id="bind_cg", lease_id="l3", confirm_generation=1))
        assert len(adapter.calls) == 1
        entry = await store.get_delivery("del_cg")
        assert entry is not None and entry.last_confirm_generation == 1

        # Simulate crash back into unknown, replay SAME confirm_generation=1 -> blocked again!
        await store.mark_unknown("del_cg", lease_id="l3", error="crash")
        await dispatcher.dispatch(_make_dispatch("del_cg", event_id="evt_cg", binding_id="bind_cg", lease_id="l4", confirm_generation=1))
        assert len(adapter.calls) == 1
        assert len(nacks) == 2

        # Idle binding locks are pruned after dispatch
        assert "bind_cg" not in dispatcher._binding_locks
    finally:
        await store.close()


async def test_missing_adapter_nacks_non_retryable(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        nacks: list[dict[str, Any]] = []

        async def _send_ack(*_: Any, **__: Any) -> bool:
            return True

        async def _send_nack(did: str, lid: str, **kwargs: Any) -> bool:
            nacks.append({"did": did, "lid": lid, **kwargs})
            return True

        async def _hb(*_: Any) -> bool:
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        dispatcher = DeliveryDispatcher(
            state_store=store,
            adapters={},
            policy=BridgePolicy(),
            send_ack=_send_ack,
            send_nack=_send_nack,
            send_heartbeat=_hb,
            reconcile_event=_reconcile,
        )
        await dispatcher.dispatch(_make_dispatch("del_no_adapter", harness=Harness.CODEX))
        assert len(nacks) == 1
        assert nacks[0]["retryable"] is False
        assert nacks[0]["uncertain"] is False
        assert "adapter_unavailable" in nacks[0]["error"]
    finally:
        await store.close()


async def test_dispatcher_excludes_batch_shim_only_harness(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        async def _noop(*_: Any, **__: Any) -> bool:
            return True

        async def _reconcile(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        disp = DeliveryDispatcher(
            state_store=store,
            adapters={
                Harness.CODEX: FakeWakeAdapter(Harness.CODEX, binary="/opt/npm/codex.cmd"),
                Harness.HERMES: FakeWakeAdapter(Harness.HERMES, binary="/usr/local/bin/hermes"),
            },
            policy=BridgePolicy(),
            send_ack=_noop,
            send_nack=_noop,
            send_heartbeat=_noop,
            reconcile_event=_reconcile,
        )
        assert disp.available_harnesses() == [Harness.HERMES]
        assert disp.adapter_availability() == {"codex": False, "hermes": True}
    finally:
        await store.close()


def _no_pending_acks(store: BridgeStateStore) -> Any:
    async def _check() -> bool:
        return (await store.count_pending_acks()) == 0

    return _check


# --- Regression tests for Deep Audit fixes (C1, H6, H11, M10, M12, H15, H18) ---


async def test_c1_cancel_during_begin_immediate_does_not_wedge_store(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_cancel.db")
    await store.open()
    try:
        frame = _make_dispatch("del_c1", lease_id="l1")
        started = asyncio.Event()

        async def _slow_write(conn: Any) -> None:
            started.set()
            await asyncio.sleep(5.0)

        task = asyncio.create_task(store._run_write(_slow_write))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Subsequent write MUST succeed cleanly (writer not wedged with in_transaction=True)
        entry = await store.record_received(frame)
        assert entry.delivery_id == "del_c1"

        # Also simulate a lingering open transaction on entry
        assert store._conn is not None
        await store._conn.execute("BEGIN IMMEDIATE")
        assert store._conn.in_transaction is True
        await store.enqueue_pending_ack("del_c1", "l1")
        assert await store.count_pending_acks() == 1
    finally:
        await store.close()


async def test_h6_transient_heartbeat_keeps_loop_alive_and_lease_lost_stops(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = BridgeStateStore(tmp_path / "bridge_hb.db")
    await store.open()
    try:
        statuses = [500, 0, 409]
        idx = [0]

        def _http_handler(_: httpx.Request) -> httpx.Response:
            code = statuses[min(idx[0], len(statuses) - 1)]
            idx[0] += 1
            if code == 0:
                raise httpx.ConnectError("transient disconnect")
            return httpx.Response(code, json={"error": "status"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_http_handler)) as http_client:
            cfg = ClientConfig(
                server_url="http://127.0.0.1:9999",
                bridge_token="tok",
                client_id="ws-1",
                state_dir=tmp_path,
            )
            client = BridgeDaemonClient(
                cfg,
                state_store=store,
                adapters={},
                http_client=http_client,
            )
            # 500 -> transient (keep alive)
            assert await client.send_heartbeat("del_h6", "lease_h6") is True
            # network error -> transient (keep alive)
            assert await client.send_heartbeat("del_h6", "lease_h6") is True
            # 409 -> definitive lease loss (stop)
            assert await client.send_heartbeat("del_h6", "lease_h6") is False

        # Dispatcher _heartbeat_loop logs unexpected exceptions and stays alive
        calls = [0]
        done_ev = asyncio.Event()

        async def _flaky_hb(_: str, __: str) -> bool:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("boom_hb_callback")
            done_ev.set()
            return False

        async def _noop(*_: Any, **__: Any) -> bool:
            return True

        async def _rec(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        disp = DeliveryDispatcher(
            state_store=store,
            adapters={},
            policy=BridgePolicy(),
            send_ack=_noop,
            send_nack=_noop,
            send_heartbeat=_flaky_hb,
            reconcile_event=_rec,
            heartbeat_interval_sec=0.01,
        )
        active = _ActiveLease(delivery_id="d_log", lease_id="l_log")
        with caplog.at_level(logging.WARNING, logger="local_artifacts.bridge.dispatcher"):
            await disp._heartbeat_loop(active)
        assert done_ev.is_set()
        assert calls[0] == 2
        assert any("Unexpected error in heartbeat loop" in r.message for r in caplog.records)
    finally:
        await store.close()


async def test_h11_pending_acks_lease_scoped_delete_and_4xx_eviction(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = BridgeStateStore(tmp_path / "bridge_h11.db")
    await store.open()
    try:
        # Lease-scoped delete MUST NOT delete a newer lease's ACK
        await store.enqueue_pending_ack("del_race", "lease_new", outcome=WakeOutcome.ACCEPTED)
        assert await store.remove_pending_ack("del_race", "lease_old") is False
        assert await store.count_pending_acks() == 1
        assert await store.remove_pending_ack("del_race", "lease_new") is True
        assert await store.count_pending_acks() == 0

        # Permanent 400/422 evicts with error log; transient 503 retries up to cap then evicts
        await store.enqueue_pending_ack("del_400", "lease_400")
        await store.enqueue_pending_ack("del_503", "lease_503")

        def _handler(request: httpx.Request) -> httpx.Response:
            if "del_400" in request.url.path:
                return httpx.Response(422, json={"error": "bad payload"})
            return httpx.Response(503, json={"error": "unavailable"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            cfg = ClientConfig(
                server_url="http://127.0.0.1:9999",
                bridge_token="tok",
                client_id="ws-1",
                state_dir=tmp_path,
            )
            client = BridgeDaemonClient(
                cfg,
                state_store=store,
                adapters={},
                http_client=http_client,
                max_pending_ack_attempts=2,
            )
            with caplog.at_level(logging.ERROR, logger="local_artifacts.bridge.ws_client"):
                await client.flush_pending_acks()
                pending = await store.list_pending_acks()
                assert [p.delivery_id for p in pending] == ["del_503"]
                assert pending[0].attempts == 1
                assert any("permanent 4xx" in r.message for r in caplog.records)

                # Second transient failure hits max_pending_ack_attempts=2 -> evicted
                await client.flush_pending_acks()
                assert await store.count_pending_acks() == 0
                assert any("after 2 attempts" in r.message for r in caplog.records)

        # Concurrent flush_pending_acks calls are serialized and cannot double-send
        await store.enqueue_pending_ack("del_ser", "lease_ser")
        send_count = [0]
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _slow_handler(_: httpx.Request) -> httpx.Response:
            send_count[0] += 1
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_slow_handler)) as http_client:
            cfg = ClientConfig(
                server_url="http://127.0.0.1:9999",
                bridge_token="tok",
                client_id="ws-1",
                state_dir=tmp_path,
            )
            client = BridgeDaemonClient(cfg, state_store=store, adapters={}, http_client=http_client)
            t1 = asyncio.create_task(client.flush_pending_acks())
            await entered.wait()
            t2 = asyncio.create_task(client.flush_pending_acks())
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(t1, t2)
            assert send_count[0] == 1
    finally:
        await store.close()


async def test_m10_ledger_prune_reconcile_and_active_lease_keying(tmp_path: Path) -> None:
    clock = FakeClock(1_760_000_000_000)
    store = BridgeStateStore(tmp_path / "bridge_m10.db", clock=clock)
    await store.open()
    try:
        # Insert old terminal row (15 days ago) + recent terminal row + unknown rows
        f_old = _make_dispatch("del_old", event_id="evt_old")
        await store.record_received(f_old)
        await store.mark_accepted("del_old")
        clock.advance_ms(15 * 86_400_000)

        f_recent = _make_dispatch("del_recent", event_id="evt_recent")
        await store.record_received(f_recent)
        await store.mark_completed("del_recent")

        for did, eid in (("del_u_acked", "evt_acked"), ("del_u_deliv", "evt_deliv"), ("del_u_404", "evt_404")):
            await store.record_received(_make_dispatch(did, event_id=eid))
            await store.mark_unknown(did, error="timeout")

        def _rec_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("evt_acked"):
                return httpx.Response(200, json={"event_id": "evt_acked", "acked_by_agent_at_ms": 123})
            if path.endswith("evt_deliv"):
                return httpx.Response(
                    200,
                    json={"event_id": "evt_deliv", "delivery_status": "delivered", "acked_by_agent_at_ms": None},
                )
            return httpx.Response(404, json={"error": "not_found"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_rec_handler)) as http_client:
            cfg = ClientConfig(
                server_url="http://127.0.0.1:9999",
                bridge_token="tok",
                client_id="ws-1",
                state_dir=tmp_path,
            )
            client = BridgeDaemonClient(
                cfg,
                state_store=store,
                adapters={},
                clock=clock,
                http_client=http_client,
            )
            pruned, resolved = await client.run_ledger_maintenance()
            assert pruned == 1
            assert resolved == 3
            assert await store.get_delivery("del_old") is None
            assert await store.get_delivery("del_recent") is not None
            assert (await store.get_delivery("del_u_acked")).state == LedgerState.COMPLETED  # type: ignore[union-attr]
            assert (await store.get_delivery("del_u_deliv")).state == LedgerState.COMPLETED  # type: ignore[union-attr]
            assert (await store.get_delivery("del_u_404")).state == LedgerState.FAILED  # type: ignore[union-attr]
            assert await store.count_uncertain() == 0

        # Active leases keyed by (delivery_id, lease_id) never overwrite concurrent attempts
        entered1 = asyncio.Event()
        entered2 = asyncio.Event()
        release = asyncio.Event()
        adapter = FakeWakeAdapter(Harness.HERMES)

        async def _hook(frame: DeliveryDispatchFrame, *_: Any) -> WakeResult:
            if frame.lease_id == "l1":
                entered1.set()
            else:
                entered2.set()
            await release.wait()
            return WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True)

        adapter.set_hook(_hook)

        async def _noop(*_: Any, **__: Any) -> bool:
            return True

        async def _rec(_: str) -> tuple[bool, dict[str, Any] | None, str]:
            return False, None, ""

        disp = DeliveryDispatcher(
            state_store=store,
            adapters={Harness.HERMES: adapter},
            policy=BridgePolicy(),
            send_ack=_noop,
            send_nack=_noop,
            send_heartbeat=_noop,
            reconcile_event=_rec,
        )
        t1 = disp.submit_dispatch(_make_dispatch("del_same", binding_id="b1", lease_id="l1", confirm_generation=0))
        await asyncio.wait_for(entered1.wait(), timeout=5.0)
        # Higher confirm_generation bypasses replay-dedup so both leases execute concurrently
        t2 = disp.submit_dispatch(_make_dispatch("del_same", binding_id="b2", lease_id="l2", confirm_generation=1))
        await asyncio.wait_for(entered2.wait(), timeout=5.0)
        assert disp.active_lease_count == 2
        assert ("del_same", "l1") in disp._active_leases
        assert ("del_same", "l2") in disp._active_leases
        # Losing l1 must NOT affect l2
        disp.handle_lease_lost("del_same", "l1")
        assert disp._active_leases[("del_same", "l1")].lost.is_set() is True
        assert disp._active_leases[("del_same", "l2")].lost.is_set() is False
        release.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=5.0)
        assert disp.active_lease_count == 0
    finally:
        await store.close()


async def test_m12_ws_ping_updates_server_contact_and_lineage_conflict_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = FakeClock(1_760_000_000_000)
    pong_seen = asyncio.Event()

    async def _ws_handler(ws: Any) -> None:
        raw_hello = await ws.recv()
        hello = json.loads(raw_hello)
        await ws.send(
            json.dumps(
                {
                    "type": "bridge.welcome",
                    "protocol_version": 1,
                    "client_id": "workstation-1",
                    "connection_generation": 1,
                    "server_time_ms": clock.now_ms(),
                    "lease_ttl_ms": 90_000,
                    "req_id": hello["req_id"],
                }
            )
        )
        # Emit an ack_ok with lineage_conflict=True to verify warning log
        await ws.send(
            json.dumps(
                {
                    "type": "delivery.ack_ok",
                    "delivery_id": "del_lc",
                    "lease_id": "l_lc",
                    "lineage_conflict": True,
                    "req_id": "req_unused",
                }
            )
        )
        async for _ in ws:
            pass

    async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = ClientConfig(
            server_url=f"http://127.0.0.1:{port}",
            bridge_token="tok",
            client_id="workstation-1",
            state_dir=tmp_path / "state",
        )
        store = BridgeStateStore(cfg.bridge_db_path, clock=clock)
        await store.open()
        client = BridgeDaemonClient(
            cfg,
            state_store=store,
            adapters={},
            clock=clock,
            ws_ping_interval_sec=0.05,
        )
        client._last_connection_error_code = "stale_error"
        with caplog.at_level(logging.WARNING, logger="local_artifacts.bridge.ws_client"):
            task = asyncio.create_task(client.run())
            try:
                await wait_until(lambda: client.connected, description="ws connected")
                assert client.last_connection_error_code == ""
                initial_contact = client.last_server_contact_ms
                assert initial_contact is not None
                assert client.last_lease_heartbeat_ms is None
                clock.advance_ms(5_000)
                await wait_until(
                    lambda: (client.last_server_contact_ms or 0) > initial_contact,
                    description="ws pong advances last_server_contact_ms",
                )
                pong_seen.set()
                snap = await client.health_snapshot()
                assert snap["last_server_contact_ms"] == client.last_server_contact_ms
                assert snap["last_lease_heartbeat_ms"] is None
                assert snap["last_successful_heartbeat_ms"] == snap["last_server_contact_ms"]
                assert any("lineage_conflict=True" in r.message for r in caplog.records)
            finally:
                client.request_stop()
                await asyncio.wait_for(task, timeout=3.0)
                await store.close()
    assert pong_seen.is_set()
    # Sleep/resume max_mono_delta override works
    assert detect_sleep_resume_jump(0.0, 100.0, 25.0, 125.0, max_mono_delta=20.0) is True
    assert detect_sleep_resume_jump(0.0, 100.0, 25.0, 125.0, max_mono_delta=120.0) is False


async def test_h18_secret_filter_error_safety_and_health_server_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SecretRedactingFilter must redact even when record.getMessage() raises TypeError
    filt = SecretRedactingFilter(secrets=("top-secret-value-123",))
    bad_record = logging.LogRecord(
        name="local_artifacts.bridge.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="token=%s extra=%d Bearer rawbearertok top-secret-value-123",
        args=("only_one_arg",),
        exc_info=None,
    )
    assert filt.filter(bad_record) is True
    assert "rawbearertok" not in str(bad_record.msg)
    assert "top-secret-value-123" not in str(bad_record.msg)
    assert bad_record.args == ()

    # /health rejects non-loopback Host header and returns HTTP 500 on snapshot failure
    should_fail = [False]

    async def _snap() -> dict[str, Any]:
        if should_fail[0]:
            raise RuntimeError("db exploded")
        return {"ok": True, "connected": True}

    server = await start_health_server(0, _snap)
    port = server.sockets[0].getsockname()[1]
    try:
        async with httpx.AsyncClient() as client:
            ok_resp = await client.get(f"http://127.0.0.1:{port}/health")
            assert ok_resp.status_code == 200

            evil_resp = await client.get(
                f"http://127.0.0.1:{port}/health",
                headers={"Host": "evil.example.com"},
            )
            assert evil_resp.status_code == 400

            lh_resp = await client.get(
                f"http://127.0.0.1:{port}/health",
                headers={"Host": f"localhost:{port}"},
            )
            assert lh_resp.status_code == 200

            should_fail[0] = True
            err_resp = await client.get(f"http://127.0.0.1:{port}/health")
            assert err_resp.status_code == 500
            assert err_resp.json()["error"] == "internal_error"
    finally:
        server.close()
        await server.wait_closed()


def test_h15_pythonw_stderr_none_logs_startup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # H15: main() handles sys.stderr=None (pythonw.exe) and logs startup failure cleanly
    monkeypatch.setenv("LOCAL_ARTIFACTS_STATE_DIR", str(tmp_path / "pw_state"))
    monkeypatch.setattr("sys.stderr", None)
    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("client_id = ''\nbridge_token = ''\n", encoding="utf-8")
    rc = bridge_main(["--config", str(bad_cfg)])
    assert rc == 1
    log_file = tmp_path / "pw_state" / "logs" / "bridge.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8").lower()
    assert "unhandled error" in log_text
    assert "client_id is required" in log_text

