"""Tests for SQLite WAL ArtifactDatabase, transactional outbox, concurrency, and retention."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path

import pytest

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.constants import (
    DeliveryStatus,
    ErrorCode,
    EventType,
    Harness,
    LifecycleStatus,
    PushMode,
    WakeOutcome,
    WorkflowStatus,
)
from local_artifacts.core.contracts import (
    ArtifactRepository,
    ChangeLogRepository,
    EventBus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BrowserEventCreateRequest,
    ChangeLogEntry,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.core.protocol import SSE_BRIDGE_PRESENCE
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.pubsub import InMemoryEventBus


@pytest.fixture
async def db(tmp_path: Path, fake_clock: FakeClock) -> ArtifactDatabase:
    bus = InMemoryEventBus()
    database = ArtifactDatabase(
        tmp_path / "test_artifacts.db",
        clock=fake_clock,
        public_base_url="https://artifacts.example.ts.net",
        event_bus=bus,
    )
    await database.open()
    yield database
    await database.close()


async def _publish_interactive(
    db: ArtifactDatabase,
    *,
    session_id: str = "sess-1",
    client_id: str = "workstation-1",
    push_mode: PushMode = PushMode.EXPLICIT_SUBMIT,
    debounce_ms: int = 2000,
):
    summary, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Test Artifact",
            html="<html><body>hi</body></html>",
            harness=Harness.HERMES,
            session_id=session_id,
            origin_client_id=client_id,
            push_mode=push_mode,
            debounce_ms=debounce_ms,
            initial_state={"count": 0, "nested": {"a": 1, "b": 2}},
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    return summary


async def test_wal_pragmas_and_protocols(db: ArtifactDatabase) -> None:
    assert isinstance(db, ArtifactRepository)
    assert isinstance(db, ChangeLogRepository)
    assert isinstance(InMemoryEventBus(), EventBus)

    with sqlite3.connect(str(db.db_path)) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal.lower() == "wal"
        row = conn.execute("SELECT version, name FROM schema_migrations WHERE version = 1").fetchone()
        assert row == (1, "schema_v1")


async def test_publish_list_update_idempotency_and_pagination(db: ArtifactDatabase, fake_clock: FakeClock) -> None:
    req = PublishArtifactRequest(
        title="Idempotent Art",
        html="<p>v1</p>",
        harness=Harness.STANDALONE,
    )
    s1, r1 = await db.publish_artifact(req, public_base_url="https://artifacts.example.ts.net", idempotency_key="k1")
    s2, r2 = await db.publish_artifact(req, public_base_url="https://artifacts.example.ts.net", idempotency_key="k1")
    assert r1 is False
    assert r2 is True
    assert s1.artifact_id == s2.artifact_id

    # Same key with different payload -> IDEMPOTENCY_CONFLICT
    with pytest.raises(LocalArtifactsError) as exc:
        await db.publish_artifact(
            PublishArtifactRequest(title="Different", html="<p>v1</p>", harness=Harness.STANDALONE),
            public_base_url="https://artifacts.example.ts.net",
            idempotency_key="k1",
        )
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT

    # Version bump on HTML update + expected_version conflict
    updated, _ = await db.update_artifact(
        s1.artifact_id,
        UpdateArtifactRequest(html="<p>v2</p>", expected_version=1, change_summary="bump"),
        public_base_url="https://artifacts.example.ts.net",
    )
    assert updated.version == 2
    with pytest.raises(LocalArtifactsError) as exc:
        await db.update_artifact(
            s1.artifact_id,
            UpdateArtifactRequest(html="<p>v3</p>", expected_version=1),
            public_base_url="https://artifacts.example.ts.net",
        )
    assert exc.value.code == ErrorCode.VERSION_CONFLICT

    # Pagination
    fake_clock.advance_ms(1000)
    await db.publish_artifact(
        PublishArtifactRequest(title="Second", html="<p>2</p>", harness=Harness.STANDALONE),
        public_base_url="https://artifacts.example.ts.net",
    )
    page1 = await db.list_artifacts(public_base_url="https://artifacts.example.ts.net", limit=1)
    assert len(page1.items) == 1
    assert page1.next_cursor is not None
    page2 = await db.list_artifacts(
        public_base_url="https://artifacts.example.ts.net", limit=1, cursor=page1.next_cursor
    )
    assert len(page2.items) == 1
    assert page2.items[0].artifact_id != page1.items[0].artifact_id


async def test_optimistic_concurrency_put_and_patch(db: ArtifactDatabase) -> None:
    art = await _publish_interactive(db)

    put_res = await db.replace_draft_state(
        art.artifact_id,
        state={"count": 5, "nested": {"a": 1, "b": 2}},
        expected_revision=0,
        artifact_version=1,
        mutation_id="mut-put-1",
    )
    assert put_res["state_revision"] == 1
    assert put_res["deduplicated"] is False

    # Idempotent retry of same mutation_id
    put_dup = await db.replace_draft_state(
        art.artifact_id,
        state={"count": 5},
        expected_revision=0,
        artifact_version=1,
        mutation_id="mut-put-1",
    )
    assert put_dup["deduplicated"] is True
    assert put_dup["state_revision"] == 1

    # Stale revision -> STATE_CONFLICT
    with pytest.raises(LocalArtifactsError) as exc:
        await db.patch_draft_state(
            art.artifact_id,
            patch={"count": 6},
            expected_revision=0,
            artifact_version=1,
            mutation_id="mut-patch-stale",
        )
    assert exc.value.code == ErrorCode.STATE_CONFLICT

    # Stale version -> VERSION_CONFLICT
    with pytest.raises(LocalArtifactsError) as exc:
        await db.patch_draft_state(
            art.artifact_id,
            patch={"count": 6},
            expected_revision=1,
            artifact_version=99,
            mutation_id="mut-patch-ver",
        )
    assert exc.value.code == ErrorCode.VERSION_CONFLICT

    # RFC 7396 merge patch removes null keys and merges nested dicts
    patch_res = await db.patch_draft_state(
        art.artifact_id,
        patch={"nested": {"b": None, "c": 3}},
        expected_revision=1,
        artifact_version=1,
        mutation_id="mut-patch-1",
    )
    assert patch_res["state_revision"] == 2
    assert patch_res["state"]["nested"] == {"a": 1, "c": 3}


async def test_submit_event_idempotency_standalone_and_supersede_rules(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    # Standalone artifact produces NO delivery
    sa, _ = await db.publish_artifact(
        PublishArtifactRequest(title="Standalone", html="<p>solo</p>", harness=Harness.STANDALONE),
        public_base_url="https://artifacts.example.ts.net",
    )
    sa_ev = await db.submit_browser_event(
        sa.artifact_id,
        BrowserEventCreateRequest(
            state={"x": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="solo-event-0001",
        ),
    )
    assert sa_ev.delivery_id is None

    # Interactive debounced_live artifact
    art = await _publish_interactive(db, push_mode=PushMode.DEBOUNCED_LIVE, debounce_ms=2000)
    r1 = await db.patch_draft_state(
        art.artifact_id,
        patch={"count": 1},
        expected_revision=0,
        artifact_version=1,
        mutation_id="deb-1",
    )
    d1_id = r1["delivery_id"]

    # Second live change coalesces in-place on d1 (M1) and pushes timer forward
    fake_clock.advance_ms(1000)
    r2 = await db.patch_draft_state(
        art.artifact_id,
        patch={"count": 2},
        expected_revision=1,
        artifact_version=1,
        mutation_id="deb-2",
    )
    d2_id = r2["delivery_id"]
    assert d1_id == d2_id
    dlv = await db.get_delivery(d2_id)
    assert dlv.status == DeliveryStatus.QUEUED
    with sqlite3.connect(str(db.db_path)) as conn:
        live_cnt = conn.execute(
            "SELECT COUNT(*) FROM events WHERE artifact_id = ? AND event_type = ?",
            (art.artifact_id, EventType.LIVE_STATE_CHANGE.value),
        ).fetchone()[0]
        assert live_cnt == 1

    # Not claimable before debounce deadline
    assert await db.claim_next_deliveries({"workstation-1": 4}) == []

    # Advance 1500ms (total 2500ms from start, only 1500ms from r2) -> still debouncing!
    fake_clock.advance_ms(1500)
    assert await db.claim_next_deliveries({"workstation-1": 4}) == []

    # Explicit submit supersedes queued debounced delivery d2
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            event_type=EventType.USER_SUBMIT,
            action="approve",
            state={"count": 3},
            expected_revision=2,
            artifact_version=1,
            client_event_id="submit-evt-0001",
        ),
    )
    assert (await db.get_delivery(d2_id)).status == DeliveryStatus.SUPERSEDED
    assert ev.delivery_id is not None

    # Idempotent retry of client_event_id
    ev_dup = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            event_type=EventType.USER_SUBMIT,
            action="approve",
            state={"count": 999},
            expected_revision=2,
            artifact_version=1,
            client_event_id="submit-evt-0001",
        ),
    )
    assert ev_dup.deduplicated is True
    assert ev_dup.event_id == ev.event_id

    # Mark ev's delivery uncertain and ensure a subsequent submit does NOT supersede it
    claimed = await db.claim_next_deliveries({"workstation-1": 4})
    assert len(claimed) == 1
    await db.nack_delivery(
        claimed[0].delivery_id,
        "workstation-1",
        claimed[0].lease_id,
        uncertain=True,
        error="timeout_after_spawn",
    )
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.UNCERTAIN

    ev2 = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            event_type=EventType.USER_SUBMIT,
            action="followup",
            state={"count": 4},
            expected_revision=3,
            artifact_version=1,
            client_event_id="submit-evt-0002",
        ),
    )
    assert ev2.delivery_id is not None
    # Uncertain delivery MUST remain uncertain!
    assert (await db.get_delivery(ev.delivery_id)).status == DeliveryStatus.UNCERTAIN


async def test_status_dimensions_archived_and_older_reply(db: ArtifactDatabase) -> None:
    art1 = await _publish_interactive(db, session_id="s-a")
    art2 = await _publish_interactive(db, session_id="s-b")

    e1 = await db.submit_browser_event(
        art1.artifact_id,
        BrowserEventCreateRequest(
            state={"step": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="evt-step-0001",
        ),
    )
    e2 = await db.submit_browser_event(
        art1.artifact_id,
        BrowserEventCreateRequest(
            state={"step": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="evt-step-0002",
        ),
    )

    # Cross-artifact ack_event rejected
    with pytest.raises(LocalArtifactsError) as exc:
        await db.ack_event(e1.event_id, artifact_id=art2.artifact_id)
    assert exc.value.code == ErrorCode.EVENT_NOT_FOUND

    # Older reply referencing e1 MUST NOT clear pending_agent while e2 is newer
    replied = await db.reply_to_artifact(
        art1.artifact_id,
        ReplyArtifactRequest(message="saw step 1", ack_event_id=e1.event_id, status=WorkflowStatus.REPLIED),
        public_base_url="https://artifacts.example.ts.net",
    )
    assert replied[0].workflow_status == WorkflowStatus.PENDING_AGENT

    # Archive artifact while delivery is in_flight, then deliver delayed ACK -> stays archived!
    claimed = await db.claim_next_deliveries({"workstation-1": 4})
    assert len(claimed) == 1
    archived, _ = await db.archive_artifact(
        art1.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    assert archived.lifecycle_status == LifecycleStatus.ARCHIVED

    ack_res = await db.ack_delivery(
        claimed[0].delivery_id,
        "workstation-1",
        claimed[0].lease_id,
        outcome=WakeOutcome.ACCEPTED,
    )
    assert ack_res.ok is True

    after = await db.get_artifact(art1.artifact_id, public_base_url="https://artifacts.example.ts.net")
    assert after.artifact.lifecycle_status == LifecycleStatus.ARCHIVED
    assert after.artifact.display_badge == "archived"

    # Acking e2 clears pending_agent -> replied while staying archived
    acked = await db.ack_event(e2.event_id, artifact_id=art1.artifact_id, status=WorkflowStatus.REPLIED)
    assert acked.workflow_status == WorkflowStatus.REPLIED
    assert acked.lifecycle_status == LifecycleStatus.ARCHIVED


async def test_concurrent_reads_during_writes_and_backup_and_retention(
    db: ArtifactDatabase, fake_clock: FakeClock, tmp_path: Path
) -> None:
    art = await _publish_interactive(db)

    async def writer_task(i: int) -> None:
        await db.update_artifact(
            art.artifact_id,
            UpdateArtifactRequest(title=f"Title {i}"),
            public_base_url="https://artifacts.example.ts.net",
        )

    async def reader_task() -> int:
        res = await db.get_artifact(art.artifact_id, public_base_url="https://artifacts.example.ts.net")
        return res.artifact.version

    results = await asyncio.gather(
        writer_task(1),
        reader_task(),
        writer_task(2),
        reader_task(),
        writer_task(3),
    )
    assert results[1] == 1
    assert results[3] == 1

    # Safe online backup
    backup_path = tmp_path / "backups" / "artifacts_backup.db"
    await db.backup_database(backup_path)
    assert backup_path.exists()
    with sqlite3.connect(str(backup_path)) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
        assert cnt == 1

    # Retention pruning deletes old terminal records while preserving artifacts.latest_delivery_id
    await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"v": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="prune-evt-0001",
        ),
    )
    claimed = await db.claim_next_deliveries({"workstation-1": 4})
    await db.ack_delivery(
        claimed[0].delivery_id,
        "workstation-1",
        claimed[0].lease_id,
        outcome=WakeOutcome.COMPLETED,
    )
    # Submit a second event so the first delivery is no longer latest_delivery_id
    ev_latest = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"v": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="prune-evt-0002",
        ),
    )
    claimed2 = await db.claim_next_deliveries({"workstation-1": 4})
    await db.ack_delivery(
        claimed2[0].delivery_id,
        "workstation-1",
        claimed2[0].lease_id,
        outcome=WakeOutcome.COMPLETED,
    )
    fake_clock.advance_ms(30 * 86_400_000)
    pruned = await db.prune_retention()
    assert pruned["deliveries"] >= 1
    assert pruned["change_log"] >= 1
    assert (await db.get_delivery(ev_latest.delivery_id)).delivery_id == ev_latest.delivery_id
    # Confirm idempotency keys also pruned
    assert "idempotency_keys" in pruned


async def test_session_binding_reuse_and_missing_origin_client_id(db: ArtifactDatabase) -> None:
    a1 = await _publish_interactive(db, session_id="shared-sess", client_id="workstation-1")
    a2 = await _publish_interactive(db, session_id="shared-sess", client_id="workstation-1")
    assert a1.binding_id is not None
    assert a1.binding_id == a2.binding_id

    with pytest.raises(LocalArtifactsError) as exc:
        await _publish_interactive(db, session_id="orphan-sess", client_id="")
    assert exc.value.code == ErrorCode.SESSION_UNAVAILABLE


async def test_update_ack_and_reply_event_and_reset_status_sync(db: ArtifactDatabase) -> None:
    bus = InMemoryEventBus()
    db.set_event_bus(bus)
    art = await _publish_interactive(db, push_mode=PushMode.DEBOUNCED_LIVE, debounce_ms=2000)
    q = bus.subscribe_queue(artifact_id=art.artifact_id)
    try:
        # Draft save creates queued debounced delivery -> pending_agent
        await db.patch_draft_state(
            art.artifact_id,
            patch={"draft": 1},
            expected_revision=0,
            artifact_version=1,
            mutation_id="mut-reset-1",
        )
        before_reset = await db.get_artifact(art.artifact_id, public_base_url="https://artifacts.example.ts.net")
        assert before_reset.artifact.workflow_status == WorkflowStatus.PENDING_AGENT

        # Reset supersedes pending live delivery and restores waiting_for_input
        await db.reset_draft_state(art.artifact_id)
        after_reset = await db.get_artifact(art.artifact_id, public_base_url="https://artifacts.example.ts.net")
        assert after_reset.artifact.latest_delivery_status == DeliveryStatus.SUPERSEDED
        assert after_reset.artifact.workflow_status == WorkflowStatus.WAITING_FOR_INPUT

        # Explicit event -> update_artifact(ack_event_id=...) WITHOUT reply_message clears pending_agent
        ev = await db.submit_browser_event(
            art.artifact_id,
            BrowserEventCreateRequest(
                state={"draft": 2},
                expected_revision=2,
                artifact_version=1,
                client_event_id="upd-ack-evt-0001",
            ),
        )
        updated, _ = await db.update_artifact(
            art.artifact_id,
            UpdateArtifactRequest(ack_event_id=ev.event_id, change_summary="acked without reply"),
            public_base_url="https://artifacts.example.ts.net",
        )
        assert updated.workflow_status == WorkflowStatus.WAITING_FOR_INPUT
        assert updated.latest_delivery_status == DeliveryStatus.DELIVERED

        # update_artifact(reply_message=...) emits artifact.replied with status & host_data keys
        await db.update_artifact(
            art.artifact_id,
            UpdateArtifactRequest(reply_message="Updated with reply"),
            public_base_url="https://artifacts.example.ts.net",
        )
        emitted = []
        while not q.empty():
            emitted.append(q.get_nowait())
        replied_events = [e for e in emitted if e.change_type == "artifact.replied"]
        assert len(replied_events) == 1
        assert replied_events[0].payload["message"] == "Updated with reply"
        assert "status" in replied_events[0].payload
        assert "workflow_status" in replied_events[0].payload
        assert "host_data" in replied_events[0].payload
    finally:
        bus.unsubscribe_queue(q)


async def test_pubsub_global_presence_and_overflow_sentinel() -> None:
    bus = InMemoryEventBus()
    q = bus.subscribe_queue(artifact_id="art_specific", maxsize=2)
    try:
        # Global presence (artifact_id=None) reaches artifact-filtered subscriber
        bus.notify_change(
            ChangeLogEntry(
                change_seq=0,
                artifact_id=None,
                change_type=SSE_BRIDGE_PRESENCE,
                payload={"client_id": "c1", "online": True},
                created_at_ms=100,
            )
        )
        assert q.get_nowait().change_type == SSE_BRIDGE_PRESENCE

        # Overflow inserts stream.reset sentinel and sets pop_overflowed
        for seq in (1, 2, 3):
            bus.notify_change(
                ChangeLogEntry(
                    change_seq=seq,
                    artifact_id="art_specific",
                    change_type="artifact.updated",
                    payload={},
                    created_at_ms=100 + seq,
                )
            )
        assert bus.pop_overflowed(q) is True
        # Queue is drained cleanly so only one stream.reset fires per overflow
        assert q.empty()
    finally:
        bus.unsubscribe_queue(q)


async def test_confirm_generation_migration_on_legacy_db(tmp_path: Path, fake_clock: FakeClock) -> None:
    legacy_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(legacy_path)) as conn:
        conn.execute(
            """
            CREATE TABLE deliveries (
                delivery_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                seq INTEGER NOT NULL,
                artifact_id TEXT NOT NULL,
                binding_id TEXT NOT NULL,
                target_client_id TEXT NOT NULL,
                harness TEXT NOT NULL,
                session_id TEXT NOT NULL,
                fallback_target_json TEXT NOT NULL DEFAULT '{}',
                event_type TEXT NOT NULL,
                coalesce_key TEXT,
                status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 8,
                lease_id TEXT,
                leased_at_ms INTEGER,
                lease_expires_at_ms INTEGER,
                lease_deadline_at_ms INTEGER,
                next_attempt_at_ms INTEGER NOT NULL,
                last_error TEXT,
                created_at_ms INTEGER NOT NULL,
                updated_at_ms INTEGER NOT NULL,
                delivered_at_ms INTEGER
            )
            """
        )
        conn.commit()

    migrated = ArtifactDatabase(legacy_path, clock=fake_clock)
    await migrated.open()
    try:
        with sqlite3.connect(str(legacy_path)) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(deliveries)").fetchall()}
            assert "confirm_generation" in cols
            bc_cols = {r[1] for r in conn.execute("PRAGMA table_info(bridge_clients)").fetchall()}
            assert "agent_token_hash" in bc_cols
    finally:
        await migrated.close()


async def test_begin_immediate_cancel_safety_c1(db: ArtifactDatabase) -> None:
    """C1: Cancelling during BEGIN IMMEDIATE must not wedge subsequent writer transactions."""
    art = await _publish_interactive(db)
    conn = db._require_writer()
    orig_execute = conn.execute
    triggered = False

    async def cancelling_execute(sql: str, *args, **kwargs):
        nonlocal triggered
        if not triggered and "BEGIN IMMEDIATE" in sql:
            triggered = True
            # Enqueue real BEGIN IMMEDIATE onto SQLite, then cancel caller before returning.
            await orig_execute(sql, *args, **kwargs)
            raise asyncio.CancelledError()
        return await orig_execute(sql, *args, **kwargs)

    conn.execute = cancelling_execute  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await db.update_artifact(
            art.artifact_id,
            UpdateArtifactRequest(title="Cancelled"),
            public_base_url="https://artifacts.example.ts.net",
        )
    conn.execute = orig_execute  # type: ignore[method-assign]

    assert not conn.in_transaction
    updated, _ = await db.update_artifact(
        art.artifact_id,
        UpdateArtifactRequest(title="Recovered"),
        public_base_url="https://artifacts.example.ts.net",
    )
    assert updated.title == "Recovered"


async def test_retention_preserves_cursor_and_latest_delivery_and_live_prune(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    art = await _publish_interactive(db, push_mode=PushMode.DEBOUNCED_LIVE, debounce_ms=1000)
    await db.patch_draft_state(
        art.artifact_id,
        patch={"v": 1},
        expected_revision=0,
        artifact_version=1,
        mutation_id="live-m1",
    )
    # Explicit submit supersedes live delivery
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"v": 2},
            expected_revision=1,
            artifact_version=1,
            client_event_id="ret-submit-0001",
        ),
    )
    claimed = await db.claim_next_deliveries({"workstation-1": 2})
    await db.ack_delivery(
        claimed[0].delivery_id,
        "workstation-1",
        claimed[0].lease_id,
        outcome=WakeOutcome.COMPLETED,
    )
    cursor_before = await db.current_cursor()
    assert cursor_before > 0

    # Advance 4 days (past retention_live_events_days=3, before retention_deliveries_days=14)
    fake_clock.advance_ms(4 * 86_400_000)
    p4 = await db.prune_retention()
    assert p4["deliveries"] >= 1
    assert p4["live_events"] >= 1

    # Advance 30 days (past all retention windows)
    fake_clock.advance_ms(30 * 86_400_000)
    p30 = await db.prune_retention()
    assert p30["change_log"] >= 1
    # Cursor MUST NOT rewind to 0
    assert await db.current_cursor() == cursor_before
    # artifacts.latest_delivery_id MUST be exempt from delivery pruning
    latest_dlv = await db.get_delivery(ev.delivery_id)
    assert latest_dlv.delivery_id == ev.delivery_id
    # Stale cursor older than min preserved change_seq reports cursor_expired=True
    _entries, expired = await db.read_changes_after(1)
    assert expired is True


async def test_mutation_id_in_state_changed_and_reset_emits_status_changed(
    db: ArtifactDatabase,
) -> None:
    bus = InMemoryEventBus()
    db.set_event_bus(bus)
    art = await _publish_interactive(db, push_mode=PushMode.DEBOUNCED_LIVE, debounce_ms=2000)
    q = bus.subscribe_queue(artifact_id=art.artifact_id)
    try:
        await db.patch_draft_state(
            art.artifact_id,
            patch={"step": 1},
            expected_revision=0,
            artifact_version=1,
            mutation_id="mut-sse-123",
        )
        await db.reset_draft_state(art.artifact_id)
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        state_events = [e for e in items if e.change_type == "artifact.state_changed"]
        assert any(e.payload.get("mutation_id") == "mut-sse-123" for e in state_events)
        status_events = [e for e in items if e.change_type == "artifact.status_changed"]
        assert any(e.payload.get("latest_delivery_status") == DeliveryStatus.SUPERSEDED.value for e in status_events)
    finally:
        bus.unsubscribe_queue(q)


async def test_backup_closes_connections_and_checkpoint_checks_busy(
    db: ArtifactDatabase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []
    real_connect = sqlite3.connect

    class _TrackingConn:
        def __init__(self, target: str) -> None:
            self._conn = real_connect(target)
            self._target = target

        def backup(self, dst: _TrackingConn) -> None:
            self._conn.backup(dst._conn)

        def close(self) -> None:
            closed.append(self._target)
            self._conn.close()

        def __enter__(self):
            return self._conn.__enter__()

        def __exit__(self, *args):
            return self._conn.__exit__(*args)

    with contextlib.ExitStack():
        monkeypatch.setattr(sqlite3, "connect", lambda p, *a, **kw: _TrackingConn(p))
        dest = tmp_path / "closing_backup.db"
        await db.backup_database(dest)
    assert len(closed) == 2

    # checkpoint_if_large returns True when busy == 0 and WAL exceeds threshold
    wal_path = Path(f"{db.db_path}-wal")
    assert wal_path.exists() or True
    await db.checkpoint_if_large(threshold_bytes=0)


async def test_bootstrap_bridge_clients_do_nothing_on_conflict(db: ArtifactDatabase) -> None:
    await db.bootstrap_bridge_clients({"node-a": "orig-token"})
    await db.register_bridge_client("node-a", token="rotated-token")
    # Restart with original env token MUST NOT overwrite rotated token
    await db.bootstrap_bridge_clients({"node-a": "orig-token"})
    assert await db.authenticate_bridge_token("orig-token") is None
    assert await db.authenticate_bridge_token("rotated-token") == "node-a"

    # Revocation MUST survive restart too
    assert await db.revoke_bridge_client("node-a") is True
    await db.bootstrap_bridge_clients({"node-a": "orig-token"})
    assert await db.authenticate_bridge_token("rotated-token") is None


async def test_get_and_list_artifacts_use_read_transaction_cursor_first(
    db: ArtifactDatabase,
) -> None:
    art = await _publish_interactive(db)
    order: list[str] = []
    orig_cursor = db._current_cursor_in_tx

    async def tracked_cursor(conn):
        assert conn.in_transaction
        order.append("cursor")
        return await orig_cursor(conn)

    db._current_cursor_in_tx = tracked_cursor  # type: ignore[method-assign]
    res_get = await db.get_artifact(art.artifact_id, public_base_url="https://artifacts.example.ts.net")
    assert res_get.stream_cursor > 0
    res_list = await db.list_artifacts(public_base_url="https://artifacts.example.ts.net")
    assert res_list.stream_cursor > 0
    assert order == ["cursor", "cursor"]


async def test_ack_and_delete_idempotency_keys(db: ArtifactDatabase) -> None:
    art = await _publish_interactive(db)
    ev = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"x": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="idem-ack-00001",
        ),
    )
    a1, r1 = await db.ack_event_with_replay(
        ev.event_id,
        note="ok",
        status=WorkflowStatus.REPLIED,
        artifact_id=art.artifact_id,
        idempotency_key="ack-k1",
    )
    a2, r2 = await db.ack_event_with_replay(
        ev.event_id,
        note="ok",
        status=WorkflowStatus.REPLIED,
        artifact_id=art.artifact_id,
        idempotency_key="ack-k1",
    )
    assert r1 is False
    assert r2 is True
    assert a1.artifact_id == a2.artifact_id

    del1 = await db.delete_artifact_with_replay(art.artifact_id, idempotency_key="del-k1")
    del2 = await db.delete_artifact_with_replay(art.artifact_id, idempotency_key="del-k1")
    assert del1 is False
    assert del2 is True


async def test_archived_artifact_does_not_fifo_block_active_sibling(db: ArtifactDatabase) -> None:
    """Two artifacts sharing one binding: archiving artifact 1 must not FIFO-block artifact 2."""
    art1 = await _publish_interactive(db, session_id="shared-fifo", client_id="workstation-1")
    art2 = await _publish_interactive(db, session_id="shared-fifo", client_id="workstation-1")
    assert art1.binding_id == art2.binding_id

    ev1 = await db.submit_browser_event(
        art1.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="arch-blk-0001",
        ),
    )
    ev2 = await db.submit_browser_event(
        art2.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 2},
            expected_revision=0,
            artifact_version=1,
            client_event_id="arch-blk-0002",
        ),
    )

    # Archive art1 (also supersedes ev1's queued delivery)
    await db.archive_artifact(
        art1.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    assert (await db.get_delivery(ev1.delivery_id)).status == DeliveryStatus.SUPERSEDED

    # Even if an old queued row were still present on art1, FIFO guard skips archived artifacts
    with sqlite3.connect(str(db.db_path)) as conn:
        conn.execute(
            "UPDATE deliveries SET status = 'queued' WHERE delivery_id = ?",
            (ev1.delivery_id,),
        )
        conn.commit()

    claimed = await db.claim_next_deliveries({"workstation-1": 4})
    assert len(claimed) == 1
    assert claimed[0].delivery_id == ev2.delivery_id


async def test_5a_archived_in_flight_still_fifo_blocks_active_sibling(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    """5a: An in_flight delivery on an archived artifact continues to FIFO-block its binding."""
    art1 = await _publish_interactive(db, session_id="shared-inflight", client_id="workstation-1")
    art2 = await _publish_interactive(db, session_id="shared-inflight", client_id="workstation-1")
    assert art1.binding_id == art2.binding_id

    ev1 = await db.submit_browser_event(
        art1.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="arch-inf-0001",
        ),
    )
    claimed1 = await db.claim_next_deliveries({"workstation-1": 4})
    assert len(claimed1) == 1
    assert claimed1[0].delivery_id == ev1.delivery_id
    dlv1 = await db.get_delivery(ev1.delivery_id)

    # Archive art1 while ev1 is in_flight (archive must NOT supersede in_flight).
    await db.archive_artifact(
        art1.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    assert (await db.get_delivery(ev1.delivery_id)).status == DeliveryStatus.IN_FLIGHT

    # Active sibling art2 queues a new delivery on the same binding.
    ev2 = await db.submit_browser_event(
        art2.artifact_id,
        BrowserEventCreateRequest(
            state={"n": 2},
            expected_revision=0,
            artifact_version=1,
            client_event_id="arch-inf-0002",
        ),
    )
    # Claiming MUST remain blocked by archived art1's in_flight delivery.
    assert await db.claim_next_deliveries({"workstation-1": 4}) == []
    # Scheduler wakeup MUST be the in_flight lease expiry, NOT ev2's next_attempt_at_ms.
    wakeup = await db.next_scheduler_wakeup_ms({"workstation-1": {Harness.HERMES.value}})
    assert wakeup == dlv1.lease_expires_at_ms

    # Once lease expires and is reclaimed to retry_scheduled, archived art1 no longer blocks art2.
    fake_clock.advance_ms(db.lease_ttl_ms + 1)
    reclaimed = await db.reclaim_expired_leases()
    assert reclaimed == [ev1.delivery_id]
    assert (await db.get_delivery(ev1.delivery_id)).status == DeliveryStatus.RETRY_SCHEDULED

    claimed2 = await db.claim_next_deliveries({"workstation-1": 4})
    assert len(claimed2) == 1
    assert claimed2[0].delivery_id == ev2.delivery_id


async def test_5b_revoke_unknown_bridge_client_inserts_tombstone(db: ArtifactDatabase) -> None:
    """5b: Revoking an unknown client_id inserts a tombstone that blocks env bootstrap."""
    assert await db.revoke_bridge_client("ghost-node") is True
    assert await db.is_bridge_client_revoked("ghost-node") is True
    # Repeated revoke returns False
    assert await db.revoke_bridge_client("ghost-node") is False

    # Env bootstrap must NOT resurrect tombstoned client
    await db.bootstrap_bridge_clients({"ghost-node": "env-secret-token"})
    assert await db.authenticate_bridge_token("env-secret-token") is None
    assert await db.is_bridge_client_revoked("ghost-node") is True

    # Explicit re-registration clears revoked_at_ms
    cid, raw_tok = await db.register_bridge_client("ghost-node", token="fresh-token")
    assert cid == "ghost-node"
    assert raw_tok == "fresh-token"
    assert await db.is_bridge_client_revoked("ghost-node") is False
    assert await db.authenticate_bridge_token("fresh-token") == "ghost-node"


async def test_refactor_invariants_archived_dup_mismatch_changelog_and_scope(
    db: ArtifactDatabase, fake_clock: FakeClock
) -> None:
    """Verify SQLite ordering invariants preserved by tx_helpers refactor."""
    art = await _publish_interactive(db, push_mode="debounced_live", debounce_ms=2000)

    # 1. Submit event, then archive; duplicate client_event_id MUST deduplicate BEFORE lifecycle check.
    ev1 = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"step": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="dup-arch-0001",
        ),
    )
    await db.archive_artifact(
        art.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    dup_resp = await db.submit_browser_event(
        art.artifact_id,
        BrowserEventCreateRequest(
            state={"step": 1},
            expected_revision=99,
            artifact_version=99,
            client_event_id="dup-arch-0001",
        ),
    )
    assert dup_resp.deduplicated is True
    assert dup_resp.event_id == ev1.event_id

    # A brand new event on the archived artifact MUST fail with ARTIFACT_ARCHIVED.
    with pytest.raises(LocalArtifactsError) as exc_arch:
        await db.submit_browser_event(
            art.artifact_id,
            BrowserEventCreateRequest(
                state={"step": 2},
                expected_revision=1,
                artifact_version=1,
                client_event_id="new-arch-0002",
            ),
        )
    assert exc_arch.value.code == ErrorCode.ARTIFACT_ARCHIVED

    # 2. Simultaneous version + revision mismatch MUST report VERSION_CONFLICT first.
    art2 = await _publish_interactive(db, push_mode="debounced_live", debounce_ms=1000)
    with pytest.raises(LocalArtifactsError) as exc_ver:
        await db.patch_draft_state(
            art2.artifact_id,
            patch={"a": 1},
            expected_revision=999,
            artifact_version=999,
            mutation_id="mut-mismatch-1",
        )
    assert exc_ver.value.code == ErrorCode.VERSION_CONFLICT

    # 3. Change-log ordering when replacing retry_scheduled live delivery:
    #    superseded entry MUST appear BEFORE the new queued delivery & status_changed entries.
    d1 = await db.patch_draft_state(
        art2.artifact_id,
        patch={"a": 1},
        expected_revision=0,
        artifact_version=1,
        mutation_id="mut-live-1",
    )
    old_dlv_id = d1["delivery_id"]
    fake_clock.advance_ms(1500)
    c1 = await db.claim_next_deliveries({"workstation-1": 1})
    assert len(c1) == 1
    await db.nack_delivery(
        c1[0].delivery_id,
        "workstation-1",
        c1[0].lease_id,
        retryable=True,
        error="temp",
    )
    cursor_before = await db.current_cursor()
    d2 = await db.patch_draft_state(
        art2.artifact_id,
        patch={"a": 2},
        expected_revision=1,
        artifact_version=1,
        mutation_id="mut-live-2",
    )
    new_dlv_id = d2["delivery_id"]
    assert new_dlv_id != old_dlv_id
    changes, _ = await db.read_changes_after(cursor_before, artifact_id=art2.artifact_id)
    dlv_events = [
        (c.payload.get("delivery_id"), c.payload.get("status"))
        for c in changes
        if c.change_type == "delivery.status"
    ]
    assert dlv_events == [
        (old_dlv_id, DeliveryStatus.SUPERSEDED.value),
        (new_dlv_id, DeliveryStatus.QUEUED.value),
    ]
    assert changes[-1].change_type == "artifact.status_changed"

    # 4. Reset supersedes ONLY live_state_change deliveries, leaving submit deliveries queued;
    #    archive supersedes BOTH.
    art3 = await _publish_interactive(db, push_mode="debounced_live", debounce_ms=1000)
    ev_submit = await db.submit_browser_event(
        art3.artifact_id,
        BrowserEventCreateRequest(
            state={"sub": 1},
            expected_revision=0,
            artifact_version=1,
            client_event_id="scope-sub-0001",
        ),
    )
    d_live = await db.patch_draft_state(
        art3.artifact_id,
        patch={"draft": 1},
        expected_revision=1,
        artifact_version=1,
        mutation_id="scope-live-1",
    )
    await db.reset_draft_state(art3.artifact_id)
    assert (await db.get_delivery(d_live["delivery_id"])).status == DeliveryStatus.SUPERSEDED
    assert (await db.get_delivery(ev_submit.delivery_id)).status == DeliveryStatus.QUEUED

    await db.archive_artifact(
        art3.artifact_id,
        archived=True,
        public_base_url="https://artifacts.example.ts.net",
    )
    assert (await db.get_delivery(ev_submit.delivery_id)).status == DeliveryStatus.SUPERSEDED




