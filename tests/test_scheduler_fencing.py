"""Tests for per-binding FIFO, lease fencing, lineage rotation, scheduler, and WS bridge hub."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import (
    PROTOCOL_VERSION,
    DeliveryStatus,
    ErrorCode,
    Harness,
    WakeOutcome,
    WorkflowStatus,
)
from local_artifacts.core.contracts import BridgeRegistry
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BrowserEventCreateRequest,
    BrowserRetryDeliveryRequest,
    PublishArtifactRequest,
)
from local_artifacts.server.app import create_app
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.pubsub import InMemoryEventBus
from local_artifacts.server.routes_bridge import LiveBridgeRegistry
from local_artifacts.server.scheduler import DeliveryScheduler


@pytest.fixture
async def db(tmp_path: Path, fake_clock: FakeClock) -> ArtifactDatabase:
    database = ArtifactDatabase(
        tmp_path / "sched.db",
        clock=fake_clock,
        lease_ttl_ms=10_000,
        lease_max_duration_ms=30_000,
        max_delivery_attempts=2,
        retry_base_ms=1_000,
        retry_max_ms=5_000,
        public_base_url="https://artifacts.example.ts.net",
        event_bus=InMemoryEventBus(),
    )
    await database.open()
    await database.bootstrap_bridge_clients({"workstation-1": "tok-1", "workstation-2": "tok-2"})
    yield database
    await database.close()


async def test_per_binding_fifo_and_lease_fencing_and_lineage_rotation(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="FIFO Art",
            html="<p>fifo</p>",
            harness=Harness.HERMES,
            session_id="sess-orig",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )

    ev1 = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="fifo-evt-0001",
        ),
    )
    ev2 = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="fifo-evt-0002",
        ),
    )

    # Even with 8 credits, only 1 in_flight delivery per binding_id is claimed!
    batch1 = await db.claim_next_deliveries({"workstation-1": 8})
    assert len(batch1) == 1
    assert batch1[0].delivery_id == ev1.delivery_id
    assert batch1[0].target.binding_revision == 1
    assert batch1[0].target.session_id == "sess-orig"

    # Second claim while ev1 is in_flight yields nothing for this binding
    assert await db.claim_next_deliveries({"workstation-1": 8}) == []

    # Heartbeat with wrong client or wrong lease_id is rejected
    assert (await db.heartbeat_delivery(ev1.delivery_id, "workstation-2", batch1[0].lease_id)).ok is False
    assert (await db.heartbeat_delivery(ev1.delivery_id, "workstation-1", "bad-lease")).ok is False

    # Valid heartbeat extends lease
    fake_clock.advance_ms(5_000)
    hb = await db.heartbeat_delivery(ev1.delivery_id, "workstation-1", batch1[0].lease_id)
    assert hb.ok is True
    assert hb.lease_expires_at_ms == fake_clock.now_ms() + 10_000

    # ACK with resolved_session_id rotates session lineage via CAS
    ack1 = await db.ack_delivery(
        ev1.delivery_id,
        "workstation-1",
        batch1[0].lease_id,
        resolved_session_id="sess-rotated",
        expected_binding_revision=1,
        outcome=WakeOutcome.ACCEPTED,
    )
    assert ack1.ok is True
    assert ack1.deduplicated is False
    assert ack1.binding_revision == 2

    # Duplicate ACK for the exact same completed lease_id returns deduplicated=True
    ack1_dup = await db.ack_delivery(
        ev1.delivery_id,
        "workstation-1",
        batch1[0].lease_id,
        outcome=WakeOutcome.ACCEPTED,
    )
    assert ack1_dup.ok is True
    assert ack1_dup.deduplicated is True
    assert ack1_dup.binding_revision == 2

    # Now ev2 becomes eligible and carries the rotated session_id and binding_revision=2!
    batch2 = await db.claim_next_deliveries({"workstation-1": 8})
    assert len(batch2) == 1
    assert batch2[0].delivery_id == ev2.delivery_id
    assert batch2[0].target.session_id == "sess-rotated"
    assert batch2[0].target.binding_revision == 2


async def test_lease_expiry_reclaim_backoff_dead_letter_and_uncertain_retry(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Retry Art",
            html="<p>r</p>",
            harness=Harness.CODEX,
            session_id="sess-r",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="retry-evt-0001",
        ),
    )

    c1 = await db.claim_next_deliveries({"workstation-1": 1})
    assert len(c1) == 1

    # Advance past lease TTL -> reclaim transitions to retry_scheduled
    fake_clock.advance_ms(11_000)
    # Late ACK after lease expiry must fail
    late = await db.ack_delivery(c1[0].delivery_id, "workstation-1", c1[0].lease_id)
    assert late.ok is False

    reclaimed = await db.reclaim_expired_leases()
    assert reclaimed == [ev.delivery_id]
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.RETRY_SCHEDULED

    # Advance past retry backoff -> attempt 2
    fake_clock.advance_ms(2_000)
    c2 = await db.claim_next_deliveries({"workstation-1": 1})
    assert len(c2) == 1
    assert c2[0].attempt == 2

    # Second expiry exhausts max_attempts=2 -> dead_letter
    fake_clock.advance_ms(11_000)
    await db.reclaim_expired_leases()
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.DEAD_LETTER

    # Manual retry from dead_letter re-queues it
    retried = await db.retry_delivery(
        art.artifact_id,
        BrowserRetryDeliveryRequest(delivery_id=ev.delivery_id),
    )
    assert retried.status == DeliveryStatus.QUEUED

    c3 = await db.claim_next_deliveries({"workstation-1": 1})
    assert len(c3) == 1
    await db.nack_delivery(
        c3[0].delivery_id,
        "workstation-1",
        c3[0].lease_id,
        uncertain=True,
        error="ambiguous_exit",
    )
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.UNCERTAIN

    # Retrying uncertain without confirm_uncertain=True fails with DELIVERY_UNCERTAIN
    with pytest.raises(LocalArtifactsError) as exc:
        await db.retry_delivery(
            art.artifact_id,
            BrowserRetryDeliveryRequest(delivery_id=ev.delivery_id, confirm_uncertain=False),
        )
    assert exc.value.code == ErrorCode.DELIVERY_UNCERTAIN

    # Retrying with confirm_uncertain=True succeeds
    confirmed = await db.retry_delivery(
        art.artifact_id,
        BrowserRetryDeliveryRequest(delivery_id=ev.delivery_id, confirm_uncertain=True),
    )
    assert confirmed.status == DeliveryStatus.QUEUED


def test_ws_bridge_auth_generation_fencing_and_http_fallback(
    server_config: ServerConfig, fake_clock: FakeClock, agent_headers: dict[str, str]
) -> None:
    cfg = server_config.model_copy(
        update={
            "bridge_tokens": {
                "workstation-1": "bridge-secret-1",
                "workstation-2": "bridge-secret-2",
            },
            "scheduler_tick_sec": 0.05,
        }
    )
    app = create_app(cfg, clock=fake_clock, extra_allowed_hosts=["testserver"])
    assert isinstance(app.state.bridges, LiveBridgeRegistry)
    assert isinstance(app.state.bridges, BridgeRegistry)

    with TestClient(app) as client:
        # 1. Bad token rejected
        with client.websocket_connect(
            "/api/v1/bridge/ws",
            headers={"Authorization": "Bearer wrong-token"},
        ) as ws:
            err = ws.receive_json()
            assert err["type"] == "bridge.error"
            assert err["code"] == ErrorCode.UNAUTHORIZED.value

        # 2. Mismatched hello.client_id rejected with CLIENT_ID_CONFLICT
        with client.websocket_connect(
            "/api/v1/bridge/ws",
            headers={"Authorization": "Bearer bridge-secret-1"},
        ) as ws:
            ws.send_json(
                {
                    "type": "bridge.hello",
                    "protocol_version": PROTOCOL_VERSION,
                    "client_id": "workstation-2",  # spoofing!
                    "harnesses": ["hermes"],
                    "max_in_flight": 4,
                    "req_id": "r-spoof",
                }
            )
            err = ws.receive_json()
            assert err["type"] == "bridge.error"
            assert err["code"] == ErrorCode.CLIENT_ID_CONFLICT.value

        # 3. Valid connect, publish + submit event, dispatch -> heartbeat -> ack roundtrip
        with client.websocket_connect(
            "/api/v1/bridge/ws",
            headers={"Authorization": "Bearer bridge-secret-1"},
        ) as ws1:
            ws1.send_json(
                {
                    "type": "bridge.hello",
                    "protocol_version": PROTOCOL_VERSION,
                    "client_id": "workstation-1",
                    "harnesses": ["hermes"],
                    "max_in_flight": 4,
                    "req_id": "hello-1",
                }
            )
            welcome1 = ws1.receive_json()
            assert welcome1["type"] == "bridge.welcome"
            assert welcome1["req_id"] == "hello-1"
            gen1 = welcome1["connection_generation"]

            # Second connection for same client_id increments generation and fences ws1
            with client.websocket_connect(
                "/api/v1/bridge/ws",
                headers={"Authorization": "Bearer bridge-secret-1"},
            ) as ws2:
                ws2.send_json(
                    {
                        "type": "bridge.hello",
                        "protocol_version": PROTOCOL_VERSION,
                        "client_id": "workstation-1",
                        "harnesses": ["hermes"],
                        "max_in_flight": 4,
                        "req_id": "hello-2",
                    }
                )
                welcome2 = ws2.receive_json()
                assert welcome2["type"] == "bridge.welcome"
                assert welcome2["connection_generation"] > gen1

                # Create artifact and submit event directly via repo + trigger scheduler
                art_resp = client.post(
                    "/api/v1/artifacts",
                    headers=agent_headers,
                    json={
                        "title": "WS Test",
                        "html": "<p>ws</p>",
                        "harness": "hermes",
                        "session_id": "sess-ws",
                        "origin_client_id": "workstation-1",
                    },
                )
                assert art_resp.status_code == 201
                art_id = art_resp.json()["artifact_id"]

                # Submit event using portal to call async repo method
                client.portal.call(
                    app.state.db.submit_browser_event,
                    art_id,
                    BrowserEventCreateRequest(
                        state={"ok": True},
                        expected_revision=0,
                        artifact_version=1,
                        client_event_id="ws-evt-00001",
                    ),
                )

                dispatch = ws2.receive_json()
                assert dispatch["type"] == "delivery.dispatch"
                did = dispatch["delivery_id"]
                lid = dispatch["lease_id"]

                # Heartbeat over WS
                ws2.send_json(
                    {
                        "type": "delivery.heartbeat",
                        "delivery_id": did,
                        "lease_id": lid,
                        "req_id": "hb-1",
                    }
                )
                hb_ok = ws2.receive_json()
                assert hb_ok["type"] == "delivery.heartbeat_ok"
                assert hb_ok["req_id"] == "hb-1"
                assert hb_ok["lease_expires_at_ms"] > fake_clock.now_ms()

                # ACK over HTTP fallback works and deduplicates subsequent WS ACK
                r_ack = client.post(
                    f"/api/v1/bridge/deliveries/{did}/ack",
                    headers={"Authorization": "Bearer bridge-secret-1"},
                    json={"lease_id": lid, "outcome": "accepted"},
                )
                assert r_ack.status_code == 200
                assert r_ack.json()["deduplicated"] is False

                ws2.send_json(
                    {
                        "type": "delivery.ack",
                        "delivery_id": did,
                        "lease_id": lid,
                        "outcome": "accepted",
                        "req_id": "ack-dup",
                    }
                )
                ack_ok = ws2.receive_json()
                assert ack_ok["type"] == "delivery.ack_ok"
                assert ack_ok["deduplicated"] is True
                assert ack_ok["req_id"] == "ack-dup"


async def test_mid_turn_agent_ack_preserves_lineage_rotation_and_conflict(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Lineage Mid-Turn",
            html="<p>lin</p>",
            harness=Harness.HERMES,
            session_id="sess-v1",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"go": True},
            expected_revision=0,
            artifact_version=1,
            client_event_id="mid-turn-evt-0001",
        ),
    )
    claimed = await db.claim_next_deliveries({"workstation-1": 1})
    assert len(claimed) == 1
    assert claimed[0].confirm_generation == 0

    # Agent ACKs mid-turn while CLI subprocess is still running (clears lease_id, sets delivered)
    await db.ack_event(ev.event_id, artifact_id=art.artifact_id, status=WorkflowStatus.REPLIED)
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.DELIVERED

    # Stale expected_binding_revision reports lineage_conflict=True while still completing ACK
    ack_conflict = await db.ack_delivery(
        ev.delivery_id,
        "workstation-1",
        claimed[0].lease_id,
        resolved_session_id="sess-v2",
        expected_binding_revision=99,
        outcome=WakeOutcome.ACCEPTED,
    )
    assert ack_conflict.ok is True
    assert ack_conflict.lineage_conflict is True
    assert ack_conflict.binding_revision == 1

    # Matching expected_binding_revision on a second event rotates cleanly even after mid-turn ACK
    ev2 = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"go": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="mid-turn-evt-0002",
        ),
    )
    c2 = await db.claim_next_deliveries({"workstation-1": 1})
    await db.ack_event(ev2.event_id, artifact_id=art.artifact_id, status=WorkflowStatus.REPLIED)
    ack_ok = await db.ack_delivery(
        ev2.delivery_id,
        "workstation-1",
        c2[0].lease_id,
        resolved_session_id="sess-v2",
        expected_binding_revision=1,
        outcome=WakeOutcome.ACCEPTED,
    )
    assert ack_ok.ok is True
    assert ack_ok.lineage_conflict is False
    assert ack_ok.binding_revision == 2


async def test_confirm_generation_increment_and_harness_filtering(
    db: ArtifactDatabase,
) -> None:
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Confirm Gen",
            html="<p>cg</p>",
            harness=Harness.CODEX,
            session_id="sess-cg",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="cg-evt-0000001",
        ),
    )
    # Filtered out when bridge only advertises hermes
    assert (
        await db.claim_next_deliveries(
            {"workstation-1": 2},
            client_harnesses={"workstation-1": {"hermes"}},
        )
        == []
    )
    c1 = await db.claim_next_deliveries(
        {"workstation-1": 2},
        client_harnesses={"workstation-1": {"codex"}},
    )
    assert len(c1) == 1
    assert c1[0].confirm_generation == 0

    await db.nack_delivery(c1[0].delivery_id, "workstation-1", c1[0].lease_id, uncertain=True, error="boom")
    await db.retry_delivery(
        art.artifact_id,
        BrowserRetryDeliveryRequest(delivery_id=ev.delivery_id, confirm_uncertain=True),
    )
    c2 = await db.claim_next_deliveries({"workstation-1": 2})
    assert len(c2) == 1
    assert c2[0].confirm_generation == 1


def test_bridge_scoped_reconciliation_and_client_id_headers(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(
        update={
            "bridge_tokens": {
                "workstation-1": "bridge-secret-1",
                "workstation-2": "bridge-secret-2",
            }
        }
    )
    app = create_app(cfg, clock=fake_clock, extra_allowed_hosts=["testserver"])
    with TestClient(app) as client:
        art_resp = client.post(
            "/api/v1/artifacts",
            headers=agent_headers,
            json={
                "title": "Recon",
                "html": "<p>r</p>",
                "harness": "hermes",
                "session_id": "sess-recon",
                "origin_client_id": "workstation-1",
            },
        )
        art_id = art_resp.json()["artifact_id"]
        ev = client.portal.call(
            app.state.db.submit_browser_event,
            art_id,
            BrowserEventCreateRequest(
                state={"k": "v"},
                expected_revision=0,
                artifact_version=1,
                client_event_id="recon-evt-0001",
            ),
        )

        # Agent token rejected on bridge reconciliation endpoint
        r_agent = client.get(f"/api/v1/bridge/events/{ev.event_id}", headers=agent_headers)
        assert r_agent.status_code == 401

        # Wrong bridge client cannot inspect another client's event
        r_other = client.get(
            f"/api/v1/bridge/events/{ev.event_id}",
            headers={"Authorization": "Bearer bridge-secret-2"},
        )
        assert r_other.status_code == 404

        # Mismatched X-Client-Id header rejected with CLIENT_ID_CONFLICT
        r_spoof = client.get(
            f"/api/v1/bridge/events/{ev.event_id}",
            headers={
                "Authorization": "Bearer bridge-secret-1",
                "X-Client-Id": "workstation-2",
            },
        )
        assert r_spoof.status_code == 409
        assert r_spoof.json()["error"]["code"] == ErrorCode.CLIENT_ID_CONFLICT.value

        # Owning bridge succeeds on both event and delivery endpoints
        r_ev = client.get(
            f"/api/v1/bridge/events/{ev.event_id}",
            headers={
                "Authorization": "Bearer bridge-secret-1",
                "X-Bridge-Client-Id": "workstation-1",
            },
        )
        assert r_ev.status_code == 200
        assert r_ev.json()["event_id"] == ev.event_id
        assert r_ev.json()["artifact_id"] == art_id
        assert r_ev.json()["delivery_id"] == ev.delivery_id
        assert r_ev.json()["acked_by_agent_at_ms"] is None

        r_dlv = client.get(
            f"/api/v1/bridge/deliveries/{ev.delivery_id}",
            headers={"Authorization": "Bearer bridge-secret-1"},
        )
        assert r_dlv.status_code == 200
        assert r_dlv.json()["delivery_id"] == ev.delivery_id


async def test_pre_welcome_ready_gate_and_empty_harnesses_c2(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    """C2: Unready WS connection must NOT be visible to scheduler or receive dispatch before welcome."""
    bus = InMemoryEventBus()
    reg = LiveBridgeRegistry(event_bus=bus, clock=fake_clock)
    sent_frames: list[dict] = []

    class _FakeWS:
        async def send_json(self, payload: dict) -> None:
            sent_frames.append(payload)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    conn = await reg.register(
        "workstation-1",
        _FakeWS(),  # type: ignore[arg-type]
        harnesses=[Harness.HERMES],
        max_in_flight=4,
    )
    assert conn.ready is False
    assert reg.connected_clients() == []
    assert reg.is_client_online("workstation-1") is False
    assert reg.max_in_flight("workstation-1") == 0

    # Once welcome completes, mark_ready exposes connection and emits presence
    q = bus.subscribe_queue()
    try:
        assert reg.mark_ready("workstation-1", conn.generation) is True
        assert reg.connected_clients() == ["workstation-1"]
        assert reg.is_client_online("workstation-1") is True
        assert q.get_nowait().change_type == "bridge.presence"
    finally:
        bus.unsubscribe_queue(q)

    # Unregistering with wrong generation is a no-op
    assert reg.unregister("workstation-1", conn.generation + 1) is False
    assert reg.is_client_online("workstation-1") is True
    assert reg.unregister("workstation-1", conn.generation) is True
    assert reg.is_client_online("workstation-1") is False

    # Empty advertised harnesses == [] must claim nothing
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Empty Harness Test",
            html="<p>eh</p>",
            harness=Harness.HERMES,
            session_id="sess-eh",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="eh-evt-0000001",
        ),
    )
    assert (
        await db.claim_next_deliveries(
            {"workstation-1": 2},
            client_harnesses={"workstation-1": set()},
        )
        == []
    )


async def test_archive_blocks_pending_wakes_and_retry_m11(db: ArtifactDatabase) -> None:
    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Archive Block",
            html="<p>ab</p>",
            harness=Harness.HERMES,
            session_id="sess-ab",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="ab-evt-0000001",
        ),
    )
    # Archive supersedes queued delivery and blocks manual retry
    await db.archive_artifact(
        art.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.SUPERSEDED
    assert await db.claim_next_deliveries({"workstation-1": 4}) == []

    with pytest.raises(LocalArtifactsError) as exc:
        await db.retry_delivery(
            art.artifact_id,
            BrowserRetryDeliveryRequest(delivery_id=ev.delivery_id),
        )
    assert exc.value.code == ErrorCode.ARTIFACT_ARCHIVED


def test_token_rotate_and_revoke_disconnect_ws_and_fail_leases_h4(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(
        update={
            "bridge_tokens": {"workstation-1": "bridge-secret-1"},
            "scheduler_tick_sec": 0.05,
        }
    )
    app = create_app(cfg, clock=fake_clock, extra_allowed_hosts=["testserver"])
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/api/v1/bridge/ws",
            headers={"Authorization": "Bearer bridge-secret-1"},
        ) as ws,
    ):
        ws.send_json(
            {
                "type": "bridge.hello",
                "protocol_version": PROTOCOL_VERSION,
                "client_id": "workstation-1",
                "harnesses": ["hermes"],
                "max_in_flight": 4,
            }
        )
        welcome = ws.receive_json()
        assert welcome["type"] == "bridge.welcome"

        art_resp = client.post(
            "/api/v1/artifacts",
            headers=agent_headers,
            json={
                "title": "Revoke Test",
                "html": "<p>rv</p>",
                "harness": "hermes",
                "session_id": "sess-rv",
                "origin_client_id": "workstation-1",
            },
        )
        art_id = art_resp.json()["artifact_id"]
        ev = client.portal.call(
            app.state.db.submit_browser_event,
            art_id,
            BrowserEventCreateRequest(
                state={"k": 1},
                expected_revision=0,
                artifact_version=1,
                client_event_id="rv-evt-0000001",
            ),
        )
        dispatch = ws.receive_json()
        assert dispatch["type"] == "delivery.dispatch"

        # Revoke disconnects live WS and marks active lease retry_scheduled
        r_rev = client.post(
            "/api/v1/admin/bridge-clients/workstation-1/revoke",
            headers=admin_headers,
        )
        assert r_rev.status_code == 200
        assert r_rev.json()["revoked"] is True
        assert r_rev.json()["disconnected"] is True
        assert r_rev.json()["failed_leases"] == 1

        dlv = client.portal.call(app.state.db.get_delivery, ev.delivery_id)
        assert dlv.status == DeliveryStatus.RETRY_SCHEDULED


async def test_scheduler_tick_releases_unsent_without_burning_attempt_and_lazy_idle_sleep(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    """Direct DeliveryScheduler unit test: unsent release + event-driven lazy idle sleep (#38)."""
    bus = InMemoryEventBus()
    reg = LiveBridgeRegistry(event_bus=bus, clock=fake_clock)
    scheduler = DeliveryScheduler(
        db=db,
        registry=reg,
        event_bus=bus,
        clock=fake_clock,
        tick_interval_sec=1.0,
        idle_sleep_sec=60.0,
    )

    # Idle -> ~60.0s wait
    idle_wait = await scheduler._compute_wait_sec()
    assert idle_wait == pytest.approx(60.0)

    # Immediate wakeup on event_bus.notify_scheduler()
    async def _trigger() -> None:
        await asyncio.sleep(0.01)
        bus.notify_scheduler()

    t = asyncio.create_task(_trigger())
    woke = await bus.wait_scheduler(5.0)
    await t
    assert woke is True

    # Failing WS connection -> dispatch returns False -> claim released without burning attempt_count
    class _FailingWS:
        async def send_json(self, _payload: dict) -> None:
            raise RuntimeError("socket gone")

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    conn = await reg.register(
        "workstation-1",
        _FailingWS(),  # type: ignore[arg-type]
        harnesses=[Harness.HERMES],
        max_in_flight=4,
    )
    reg.mark_ready("workstation-1", conn.generation)

    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Unsent Release",
            html="<p>ur</p>",
            harness=Harness.HERMES,
            session_id="sess-ur",
            origin_client_id="workstation-1",
            push_mode="debounced_live",
            debounce_ms=5_000,
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    ev_live = await db.patch_draft_state(
        art.artifact_id,
        patch={"a": 1},
        expected_revision=0,
        artifact_version=1,
        mutation_id="ur-deb-1",
    )
    # Scheduled 5s in the future -> _compute_wait_sec returns ~5.0s!
    wait_due = await scheduler._compute_wait_sec()
    assert wait_due == pytest.approx(5.0, abs=0.2)

    # Advance past debounce deadline -> tick_once attempts send, fails, releases without burning attempt_count
    fake_clock.advance_ms(6_000)
    res = await scheduler.tick_once()
    assert res["send_failed"] == 1
    assert res["dispatched"] == 0
    dlv = await db.get_delivery(ev_live["delivery_id"])
    assert dlv.status == DeliveryStatus.QUEUED
    assert dlv.attempt_count == 0
    assert dlv.next_attempt_at_ms == fake_clock.now_ms()

    # (d) After release_unsent_delivery failed & unregistered client, client is offline -> wait >= 59s
    assert reg.is_client_online("workstation-1") is False
    assert await scheduler._compute_wait_sec() >= 59.0


async def test_scheduler_lazy_wait_prevents_20hz_spin_loops(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    """Regression: queued deliveries that cannot currently be claimed must not cause 0.05s spin."""
    bus = InMemoryEventBus()
    reg = LiveBridgeRegistry(event_bus=bus, clock=fake_clock)
    scheduler = DeliveryScheduler(
        db=db,
        registry=reg,
        event_bus=bus,
        clock=fake_clock,
        tick_interval_sec=1.0,
        idle_sleep_sec=60.0,
    )

    class _DummyWS:
        async def send_json(self, _payload: dict) -> None:
            pass

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Spin Guard",
            html="<p>sg</p>",
            harness=Harness.CODEX,
            session_id="sess-sg",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="sg-evt-0000001",
        ),
    )

    # (a) Client offline with due queued delivery -> wait >= 59s
    assert await scheduler._compute_wait_sec() >= 59.0

    # (c) Connected client with missing harness -> wait >= 59s
    c_wrong_h = await reg.register(
        "workstation-1",
        _DummyWS(),  # type: ignore[arg-type]
        harnesses=[Harness.HERMES],
        max_in_flight=1,
    )
    reg.mark_ready("workstation-1", c_wrong_h.generation)
    assert await scheduler._compute_wait_sec() >= 59.0

    # (b) Matching harness: claim first delivery (lease_ttl_ms=10_000) and enqueue second FIFO-blocked
    c_ok = await reg.register(
        "workstation-1",
        _DummyWS(),  # type: ignore[arg-type]
        harnesses=[Harness.CODEX],
        max_in_flight=2,
    )
    reg.mark_ready("workstation-1", c_ok.generation)
    await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="sg-evt-0000002",
        ),
    )
    claimed = await db.claim_next_deliveries({"workstation-1": 2})
    assert len(claimed) == 1
    # Second delivery is due NOW but FIFO-blocked behind first in_flight lease (10s TTL)
    wait_blocked = await scheduler._compute_wait_sec()
    assert wait_blocked == pytest.approx(10.0, abs=0.2)

    # (c2) 0 available credits (max_in_flight=1 while 1 in_flight) -> still waits lease expiry
    c_full = await reg.register(
        "workstation-1",
        _DummyWS(),  # type: ignore[arg-type]
        harnesses=[Harness.CODEX],
        max_in_flight=1,
    )
    reg.mark_ready("workstation-1", c_full.generation)
    assert await scheduler._compute_wait_sec() == pytest.approx(10.0, abs=0.2)


async def test_scheduler_media_prune_error_isolated_from_dispatch(
    db: ArtifactDatabase,
    fake_clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #14: media orphan pruning errors must never interrupt delivery dispatch or retention."""
    bus = InMemoryEventBus()
    reg = LiveBridgeRegistry(event_bus=bus, clock=fake_clock)
    scheduler = DeliveryScheduler(
        db=db,
        registry=reg,
        event_bus=bus,
        clock=fake_clock,
        prune_interval_ms=10_000,
    )

    sent: list[dict] = []

    class _RecordingWS:
        async def send_json(self, payload: dict) -> None:
            sent.append(payload)

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    conn = await reg.register(
        "workstation-1",
        _RecordingWS(),  # type: ignore[arg-type]
        harnesses=[Harness.HERMES],
        max_in_flight=4,
    )
    reg.mark_ready("workstation-1", conn.generation)

    art, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="GC Isolation",
            html="<p>gc</p>",
            harness=Harness.HERMES,
            session_id="sess-gc",
            origin_client_id="workstation-1",
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="gc-evt-0000001",
        ),
    )

    async def _boom() -> None:
        raise OSError("simulated disk failure during media GC")

    monkeypatch.setattr(db, "prune_media_orphans", _boom, raising=False)
    fake_clock.advance_ms(11_000)

    res = await scheduler.tick_once()
    assert res["dispatched"] == 1
    assert res["media_pruned"] == 0
    assert len(sent) == 1
    assert scheduler._last_prune_ms == fake_clock.now_ms()



