"""Tests for BridgeStateStore, DeliveryDispatcher, BridgeDaemonClient WS/HTTP, and main daemon."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets
from conftest import FakeWakeAdapter

from local_artifacts.bridge.dispatcher import DeliveryDispatcher
from local_artifacts.bridge.main import (
    SingleInstanceLock,
    configure_bridge_logging,
    start_health_server,
)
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
        await asyncio.sleep(0.08)
        a1_before_loss = hb_events.count("del_a1:l1")
        a2_before_loss = hb_events.count("del_a2:l2")
        assert a1_before_loss >= 1
        assert a2_before_loss >= 1  # queued frame heartbeats while waiting on binding lock
        dispatcher.handle_lease_lost("del_a1", "l1")
        await asyncio.sleep(0.08)
        assert hb_events.count("del_a1:l1") == a1_before_loss  # del_a1 stopped immediately on lease_lost
        assert hb_events.count("del_a2:l2") > a2_before_loss  # del_a2 kept heartbeating while queued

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
            await asyncio.sleep(0.15)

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


async def test_state_store_reconcile_via_http(tmp_path: Path) -> None:
    store = BridgeStateStore(tmp_path / "bridge_state.db")
    await store.open()
    try:
        def _handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["Authorization"] == "Bearer agent-tok"
            assert request.url.path == "/api/v1/events/evt_99"
            return httpx.Response(200, json={"event_id": "evt_99", "acked_by_agent_at_ms": 12345})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
            acked, data, err = await store.query_event_ack_status(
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
            acked2, data2, err2 = await store.query_event_ack_status(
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
    finally:
        await store.close()


async def test_confirm_generation_migration_and_single_retry_gate(tmp_path: Path) -> None:
    import sqlite3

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
