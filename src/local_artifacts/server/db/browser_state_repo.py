"""Browser draft state mutations, debounced live coalescing, submit events, and manual retry."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    MAX_PAYLOAD_BYTES,
    MAX_STATE_BYTES,
    DeliveryStatus,
    ErrorCode,
    EventType,
    LifecycleStatus,
    PushMode,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BrowserEventCreateRequest,
    BrowserEventResponse,
    BrowserRetryDeliveryRequest,
    ChangeLogEntry,
    DeliveryRecord,
    derive_display_badge,
)
from local_artifacts.core.protocol import (
    SSE_ARTIFACT_STATUS_CHANGED,
    SSE_DELIVERY_STATUS,
    SSE_STATE_CHANGED,
)
from local_artifacts.core.security import generate_id, rfc7396_merge_patch
from local_artifacts.server.db.schema import _encode_json_bounded


class BrowserStateRepoMixin:
    """Implements draft state updates, debounced live coalescing, event submission, and retry."""

    clock: Clock
    max_delivery_attempts: int

    async def _supersede_pending_live_deliveries(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        binding_id: str,
        now_ms: int,
        *,
        coalesce_key: str | None = None,
        event_type_filter: str | None = EventType.LIVE_STATE_CHANGE.value,
    ) -> list[ChangeLogEntry]:
        """Supersede queued/retry_scheduled deliveries. Never touches uncertain/in_flight."""
        if coalesce_key is not None:
            cur = await conn.execute(
                """
                SELECT delivery_id, event_id FROM deliveries
                WHERE coalesce_key = ?
                  AND status IN ('queued', 'retry_scheduled')
                """,
                (coalesce_key,),
            )
        elif event_type_filter is not None:
            cur = await conn.execute(
                """
                SELECT delivery_id, event_id FROM deliveries
                WHERE artifact_id = ?
                  AND binding_id = ?
                  AND event_type = ?
                  AND status IN ('queued', 'retry_scheduled')
                """,
                (artifact_id, binding_id, event_type_filter),
            )
        else:
            cur = await conn.execute(
                """
                SELECT delivery_id, event_id FROM deliveries
                WHERE artifact_id = ?
                  AND status IN ('queued', 'retry_scheduled')
                """,
                (artifact_id,),
            )
        rows = await cur.fetchall()
        changes: list[ChangeLogEntry] = []
        for row in rows:
            did = row["delivery_id"]
            eid = row["event_id"]
            await conn.execute(
                """
                UPDATE deliveries
                SET status = 'superseded', updated_at_ms = ?
                WHERE delivery_id = ? AND status IN ('queued', 'retry_scheduled')
                """,
                (now_ms, did),
            )
            await conn.execute(
                "UPDATE events SET superseded_at_ms = ? WHERE event_id = ?",
                (now_ms, eid),
            )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_DELIVERY_STATUS,
                    {"delivery_id": did, "event_id": eid, "status": DeliveryStatus.SUPERSEDED.value},
                    now_ms,
                )
            )
        return changes

    async def _schedule_debounced_live_delivery(
        self,
        conn: aiosqlite.Connection,
        artifact_row: aiosqlite.Row,
        state_json: str,
        state_revision: int,
        now_ms: int,
        actor: str,
    ) -> tuple[str | None, list[ChangeLogEntry]]:
        """Persist or coalesce in-place a trailing-edge debounced live delivery inside the active tx."""
        binding_id = artifact_row["binding_id"]
        if (
            artifact_row["push_mode"] != PushMode.DEBOUNCED_LIVE.value
            or not binding_id
            or not int(artifact_row["await_input"])
            or artifact_row["lifecycle_status"] != LifecycleStatus.ACTIVE.value
        ):
            return None, []

        artifact_id = artifact_row["artifact_id"]
        version = int(artifact_row["current_version"])
        debounce_ms = int(artifact_row["debounce_ms"])
        due_at_ms = now_ms + debounce_ms
        coalesce_key = f"live:{artifact_id}:{binding_id}:{EventType.LIVE_STATE_CHANGE.value}"
        changes: list[ChangeLogEntry] = []

        # M1: Coalesce an existing queued live event/delivery IN PLACE to avoid inserting
        # a new 256 KiB event row on every draft save.
        cur_q = await conn.execute(
            """
            SELECT delivery_id, event_id, seq
            FROM deliveries
            WHERE coalesce_key = ? AND status = 'queued'
            ORDER BY seq DESC
            LIMIT 1
            """,
            (coalesce_key,),
        )
        existing_q = await cur_q.fetchone()
        if existing_q is not None:
            delivery_id = str(existing_q["delivery_id"])
            event_id = str(existing_q["event_id"])
            event_seq = int(existing_q["seq"])
            await conn.execute(
                """
                UPDATE events
                SET artifact_version = ?,
                    payload_json = '{}',
                    state_snapshot_json = ?,
                    state_revision = ?,
                    actor = ?,
                    created_at_ms = ?
                WHERE event_id = ?
                """,
                (version, state_json, state_revision, actor, now_ms, event_id),
            )
            await conn.execute(
                """
                UPDATE deliveries
                SET next_attempt_at_ms = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ? AND status = 'queued'
                """,
                (due_at_ms, now_ms, delivery_id),
            )
            await conn.execute(
                """
                UPDATE artifacts
                SET workflow_status = 'pending_agent',
                    latest_user_event_seq = ?,
                    latest_delivery_id = ?,
                    latest_delivery_status = 'queued',
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (event_seq, delivery_id, now_ms, artifact_id),
            )
            await conn.execute(
                """
                UPDATE artifact_state
                SET debounce_due_at_ms = ?, debounce_dirty = 1
                WHERE artifact_id = ?
                """,
                (due_at_ms, artifact_id),
            )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_DELIVERY_STATUS,
                    {
                        "delivery_id": delivery_id,
                        "event_id": event_id,
                        "status": DeliveryStatus.QUEUED.value,
                        "next_attempt_at_ms": due_at_ms,
                        "coalesce_key": coalesce_key,
                        "coalesced": True,
                    },
                    now_ms,
                )
            )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_ARTIFACT_STATUS_CHANGED,
                    {
                        "workflow_status": WorkflowStatus.PENDING_AGENT.value,
                        "latest_delivery_status": DeliveryStatus.QUEUED.value,
                        "latest_user_event_seq": event_seq,
                    },
                    now_ms,
                )
            )
            return delivery_id, changes

        # No queued live delivery exists; supersede any retry_scheduled live deliveries before creating a new one.
        changes.extend(
            await self._supersede_pending_live_deliveries(
                conn,
                artifact_id,
                binding_id,
                now_ms,
                coalesce_key=coalesce_key,
            )
        )

        cur_b = await conn.execute(
            "SELECT client_id, harness, current_session_id FROM session_bindings WHERE binding_id = ?",
            (binding_id,),
        )
        binding = await cur_b.fetchone()
        if binding is None:
            return None, changes

        event_id = generate_id("evt")
        delivery_id = generate_id("dlv")
        cur_e = await conn.execute(
            """
            INSERT INTO events (
                event_id, artifact_id, artifact_version, event_type, action,
                payload_json, state_snapshot_json, state_revision, client_event_id,
                actor, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                artifact_id,
                version,
                EventType.LIVE_STATE_CHANGE.value,
                "state_change",
                "{}",
                state_json,
                state_revision,
                None,
                actor,
                now_ms,
            ),
        )
        event_seq = int(cur_e.lastrowid)

        await conn.execute(
            """
            INSERT INTO deliveries (
                delivery_id, event_id, seq, artifact_id, binding_id,
                target_client_id, harness, session_id, fallback_target_json,
                event_type, coalesce_key, status, attempt_count, max_attempts,
                next_attempt_at_ms, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
            """,
            (
                delivery_id,
                event_id,
                event_seq,
                artifact_id,
                binding_id,
                binding["client_id"],
                binding["harness"],
                binding["current_session_id"],
                artifact_row["fallback_target_json"],
                EventType.LIVE_STATE_CHANGE.value,
                coalesce_key,
                self.max_delivery_attempts,
                due_at_ms,
                now_ms,
                now_ms,
            ),
        )
        await conn.execute(
            """
            UPDATE artifacts
            SET workflow_status = 'pending_agent',
                latest_user_event_seq = ?,
                latest_delivery_id = ?,
                latest_delivery_status = 'queued',
                updated_at_ms = ?
            WHERE artifact_id = ?
            """,
            (event_seq, delivery_id, now_ms, artifact_id),
        )
        await conn.execute(
            """
            UPDATE artifact_state
            SET debounce_due_at_ms = ?, debounce_dirty = 1
            WHERE artifact_id = ?
            """,
            (due_at_ms, artifact_id),
        )
        changes.append(
            await self._insert_change(
                conn,
                artifact_id,
                SSE_DELIVERY_STATUS,
                {
                    "delivery_id": delivery_id,
                    "event_id": event_id,
                    "status": DeliveryStatus.QUEUED.value,
                    "next_attempt_at_ms": due_at_ms,
                    "coalesce_key": coalesce_key,
                },
                now_ms,
            )
        )
        changes.append(
            await self._insert_change(
                conn,
                artifact_id,
                SSE_ARTIFACT_STATUS_CHANGED,
                {
                    "workflow_status": WorkflowStatus.PENDING_AGENT.value,
                    "latest_delivery_status": DeliveryStatus.QUEUED.value,
                    "latest_user_event_seq": event_seq,
                },
                now_ms,
            )
        )
        return delivery_id, changes

    async def _save_draft_state_common(
        self,
        artifact_id: str,
        *,
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        compute_new_state: Callable[[dict[str, Any]], dict[str, Any]],
        actor: str,
    ) -> dict[str, Any]:
        changes: list[ChangeLogEntry] = []
        scheduled_delivery_id: str | None = None

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur_a = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur_a.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )
            if art["lifecycle_status"] == LifecycleStatus.ARCHIVED.value:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_ARCHIVED,
                    f"Artifact {artifact_id!r} is archived and read-only.",
                )

            cur_s = await conn.execute(
                "SELECT * FROM artifact_state WHERE artifact_id = ?",
                (artifact_id,),
            )
            st = await cur_s.fetchone()
            current_state = json.loads(st["draft_state_json"])
            current_rev = int(st["state_revision"])

            # Idempotent retry of the exact same mutation_id
            if st["last_mutation_id"] and st["last_mutation_id"] == mutation_id:
                return {
                    "ok": True,
                    "state": current_state,
                    "state_revision": current_rev,
                    "artifact_version": int(art["current_version"]),
                    "deduplicated": True,
                }

            current_version = int(art["current_version"])
            if artifact_version != current_version:
                raise LocalArtifactsError(
                    ErrorCode.VERSION_CONFLICT,
                    f"Artifact version mismatch: expected {current_version}, got {artifact_version}.",
                    details={"current_version": current_version, "artifact_version": artifact_version},
                )
            if expected_revision != current_rev:
                raise LocalArtifactsError(
                    ErrorCode.STATE_CONFLICT,
                    f"State revision conflict: expected {current_rev}, got {expected_revision}.",
                    details={"current_revision": current_rev, "expected_revision": expected_revision},
                )

            new_state = compute_new_state(current_state)
            new_state_json = _encode_json_bounded(new_state, MAX_STATE_BYTES, "draft_state")
            new_rev = current_rev + 1

            await conn.execute(
                """
                UPDATE artifact_state
                SET draft_state_json = ?, state_revision = ?, last_mutation_id = ?, updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (new_state_json, new_rev, mutation_id, now_ms, artifact_id),
            )
            await conn.execute(
                "UPDATE artifacts SET updated_at_ms = ? WHERE artifact_id = ?",
                (now_ms, artifact_id),
            )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_STATE_CHANGED,
                    {
                        "state_revision": new_rev,
                        "source": "browser",
                        "actor": actor,
                        "mutation_id": mutation_id,
                    },
                    now_ms,
                )
            )
            scheduled_delivery_id, debounce_changes = await self._schedule_debounced_live_delivery(
                conn, art, new_state_json, new_rev, now_ms, actor
            )
            changes.extend(debounce_changes)

        self._emit_entries(changes, wake_scheduler=scheduled_delivery_id is not None)
        result: dict[str, Any] = {
            "ok": True,
            "state": new_state,
            "state_revision": new_rev,
            "artifact_version": current_version,
            "deduplicated": False,
        }
        if scheduled_delivery_id is not None:
            result["delivery_id"] = scheduled_delivery_id
        return result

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
        return await self._save_draft_state_common(
            artifact_id,
            expected_revision=expected_revision,
            artifact_version=artifact_version,
            mutation_id=mutation_id,
            compute_new_state=lambda _cur: state,
            actor=actor,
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
        return await self._save_draft_state_common(
            artifact_id,
            expected_revision=expected_revision,
            artifact_version=artifact_version,
            mutation_id=mutation_id,
            compute_new_state=lambda cur: rfc7396_merge_patch(cur, patch),
            actor=actor,
        )

    async def reset_draft_state(
        self,
        artifact_id: str,
        *,
        hard: bool = False,
        actor: str = "",
    ) -> dict[str, Any]:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur_a = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur_a.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )
            if art["lifecycle_status"] == LifecycleStatus.ARCHIVED.value:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_ARCHIVED,
                    f"Artifact {artifact_id!r} is archived and read-only.",
                )
            cur_s = await conn.execute(
                "SELECT * FROM artifact_state WHERE artifact_id = ?",
                (artifact_id,),
            )
            st = await cur_s.fetchone()
            target_json = "{}" if hard else st["last_submitted_state_json"]
            new_rev = int(st["state_revision"]) + 1
            await conn.execute(
                """
                UPDATE artifact_state
                SET draft_state_json = ?, state_revision = ?,
                    debounce_due_at_ms = NULL, debounce_dirty = 0, updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (target_json, new_rev, now_ms, artifact_id),
            )
            if art["binding_id"]:
                changes.extend(
                    await self._supersede_pending_live_deliveries(
                        conn, artifact_id, art["binding_id"], now_ms
                    )
                )
            if art["latest_delivery_id"]:
                cur_d = await conn.execute(
                    "SELECT status FROM deliveries WHERE delivery_id = ?",
                    (art["latest_delivery_id"],),
                )
                drow = await cur_d.fetchone()
                if drow is not None and drow["status"] == DeliveryStatus.SUPERSEDED.value:
                    prev_wf = str(art["workflow_status"])
                    new_wf = (
                        (
                            WorkflowStatus.WAITING_FOR_INPUT.value
                            if bool(art["await_input"])
                            else WorkflowStatus.IDLE.value
                        )
                        if prev_wf == WorkflowStatus.PENDING_AGENT.value
                        else prev_wf
                    )
                    await conn.execute(
                        """
                        UPDATE artifacts
                        SET latest_delivery_status = 'superseded',
                            workflow_status = ?,
                            updated_at_ms = ?
                        WHERE artifact_id = ?
                        """,
                        (new_wf, now_ms, artifact_id),
                    )
                    changes.append(
                        await self._insert_change(
                            conn,
                            artifact_id,
                            SSE_ARTIFACT_STATUS_CHANGED,
                            {
                                "workflow_status": new_wf,
                                "latest_delivery_status": DeliveryStatus.SUPERSEDED.value,
                                "display_badge": derive_display_badge(
                                    LifecycleStatus(art["lifecycle_status"]),
                                    WorkflowStatus(new_wf),
                                    DeliveryStatus.SUPERSEDED,
                                ),
                            },
                            now_ms,
                        )
                    )
            await conn.execute(
                """
                INSERT INTO events (
                    event_id, artifact_id, artifact_version, event_type, action,
                    payload_json, state_snapshot_json, state_revision, actor, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    generate_id("evt"),
                    artifact_id,
                    int(art["current_version"]),
                    EventType.DRAFT_RESET.value,
                    "hard_reset" if hard else "reset",
                    "{}",
                    target_json,
                    new_rev,
                    actor,
                    now_ms,
                ),
            )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_STATE_CHANGED,
                    {"state_revision": new_rev, "source": "reset", "hard": hard},
                    now_ms,
                )
            )
        self._emit_entries(changes)
        return {
            "ok": True,
            "state": json.loads(target_json),
            "state_revision": new_rev,
            "artifact_version": int(art["current_version"]),
        }

    async def submit_browser_event(
        self,
        artifact_id: str,
        req: BrowserEventCreateRequest,
        *,
        actor: str = "",
    ) -> BrowserEventResponse:
        state_json = _encode_json_bounded(req.state, MAX_STATE_BYTES, "state")
        payload_json = _encode_json_bounded(req.payload, MAX_PAYLOAD_BYTES, "payload")
        changes: list[ChangeLogEntry] = []
        created_delivery_id: str | None = None

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()

            # 1. Idempotency check on (artifact_id, client_event_id)
            cur_dup = await conn.execute(
                """
                SELECT e.event_id, e.state_revision, d.delivery_id, d.status AS dlv_status,
                       a.workflow_status
                FROM events e
                LEFT JOIN deliveries d ON d.event_id = e.event_id
                JOIN artifacts a ON a.artifact_id = e.artifact_id
                WHERE e.artifact_id = ? AND e.client_event_id = ?
                """,
                (artifact_id, req.client_event_id),
            )
            dup = await cur_dup.fetchone()
            if dup is not None:
                return BrowserEventResponse(
                    ok=True,
                    event_id=dup["event_id"],
                    delivery_id=dup["delivery_id"],
                    state_revision=int(dup["state_revision"]),
                    workflow_status=WorkflowStatus(dup["workflow_status"]),
                    latest_delivery_status=(
                        DeliveryStatus(dup["dlv_status"]) if dup["dlv_status"] else None
                    ),
                    deduplicated=True,
                )

            # 2. Fetch artifact and validate lifecycle / version / state revision
            cur_a = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur_a.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )
            if art["lifecycle_status"] == LifecycleStatus.ARCHIVED.value:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_ARCHIVED,
                    f"Artifact {artifact_id!r} is archived and read-only.",
                )
            current_version = int(art["current_version"])
            if req.artifact_version != current_version:
                raise LocalArtifactsError(
                    ErrorCode.VERSION_CONFLICT,
                    f"Artifact version mismatch: expected {current_version}, got {req.artifact_version}.",
                    details={"current_version": current_version, "artifact_version": req.artifact_version},
                )
            cur_s = await conn.execute(
                "SELECT state_revision FROM artifact_state WHERE artifact_id = ?",
                (artifact_id,),
            )
            st = await cur_s.fetchone()
            current_rev = int(st["state_revision"])
            if req.expected_revision != current_rev:
                raise LocalArtifactsError(
                    ErrorCode.STATE_CONFLICT,
                    f"State revision conflict: expected {current_rev}, got {req.expected_revision}.",
                    details={"current_revision": current_rev, "expected_revision": req.expected_revision},
                )

            new_rev = current_rev + 1

            # 3. Update draft & last_submitted state
            await conn.execute(
                """
                UPDATE artifact_state
                SET draft_state_json = ?,
                    last_submitted_state_json = ?,
                    state_revision = ?,
                    debounce_due_at_ms = NULL,
                    debounce_dirty = 0,
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (state_json, state_json, new_rev, now_ms, artifact_id),
            )

            # 4. Insert event
            event_id = generate_id("evt")
            cur_e = await conn.execute(
                """
                INSERT INTO events (
                    event_id, artifact_id, artifact_version, event_type, action,
                    payload_json, state_snapshot_json, state_revision, client_event_id,
                    actor, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    artifact_id,
                    current_version,
                    req.event_type.value,
                    req.action,
                    payload_json,
                    state_json,
                    new_rev,
                    req.client_event_id,
                    actor,
                    now_ms,
                ),
            )
            event_seq = int(cur_e.lastrowid)

            binding_id = art["binding_id"]
            await_input = bool(art["await_input"])
            new_workflow = art["workflow_status"]
            new_dlv_status: DeliveryStatus | None = None

            # 5 & 6. Supersede pending live deliveries (never uncertain!) and enqueue new delivery
            if binding_id and await_input:
                changes.extend(
                    await self._supersede_pending_live_deliveries(conn, artifact_id, binding_id, now_ms)
                )
                cur_b = await conn.execute(
                    "SELECT client_id, harness, current_session_id FROM session_bindings WHERE binding_id = ?",
                    (binding_id,),
                )
                binding = await cur_b.fetchone()
                if binding is not None:
                    created_delivery_id = generate_id("dlv")
                    coalesce_key = (
                        f"live:{artifact_id}:{binding_id}:{EventType.LIVE_STATE_CHANGE.value}"
                        if req.event_type == EventType.LIVE_STATE_CHANGE
                        else None
                    )
                    next_attempt_at_ms = (
                        now_ms + int(art["debounce_ms"])
                        if req.event_type == EventType.LIVE_STATE_CHANGE
                        else now_ms
                    )
                    await conn.execute(
                        """
                        INSERT INTO deliveries (
                            delivery_id, event_id, seq, artifact_id, binding_id,
                            target_client_id, harness, session_id, fallback_target_json,
                            event_type, coalesce_key, status, attempt_count, max_attempts,
                            next_attempt_at_ms, created_at_ms, updated_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
                        """,
                        (
                            created_delivery_id,
                            event_id,
                            event_seq,
                            artifact_id,
                            binding_id,
                            binding["client_id"],
                            binding["harness"],
                            binding["current_session_id"],
                            art["fallback_target_json"],
                            req.event_type.value,
                            coalesce_key,
                            self.max_delivery_attempts,
                            next_attempt_at_ms,
                            now_ms,
                            now_ms,
                        ),
                    )
                    new_workflow = WorkflowStatus.PENDING_AGENT.value
                    new_dlv_status = DeliveryStatus.QUEUED

            await conn.execute(
                """
                UPDATE artifacts
                SET workflow_status = ?,
                    latest_user_event_seq = ?,
                    latest_delivery_id = COALESCE(?, latest_delivery_id),
                    latest_delivery_status = COALESCE(?, latest_delivery_status),
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (
                    new_workflow,
                    event_seq,
                    created_delivery_id,
                    new_dlv_status.value if new_dlv_status else None,
                    now_ms,
                    artifact_id,
                ),
            )

            # 7. Insert change_log entries
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_STATE_CHANGED,
                    {
                        "state_revision": new_rev,
                        "source": "event",
                        "event_id": event_id,
                        "mutation_id": req.client_event_id,
                    },
                    now_ms,
                )
            )
            if created_delivery_id is not None:
                changes.append(
                    await self._insert_change(
                        conn,
                        artifact_id,
                        SSE_DELIVERY_STATUS,
                        {
                            "delivery_id": created_delivery_id,
                            "event_id": event_id,
                            "status": DeliveryStatus.QUEUED.value,
                        },
                        now_ms,
                    )
                )
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_ARTIFACT_STATUS_CHANGED,
                    {
                        "workflow_status": new_workflow,
                        "latest_delivery_status": new_dlv_status.value if new_dlv_status else None,
                        "latest_user_event_seq": event_seq,
                    },
                    now_ms,
                )
            )

        self._emit_entries(changes, wake_scheduler=created_delivery_id is not None)
        return BrowserEventResponse(
            ok=True,
            event_id=event_id,
            delivery_id=created_delivery_id,
            state_revision=new_rev,
            workflow_status=WorkflowStatus(new_workflow),
            latest_delivery_status=new_dlv_status,
            deduplicated=False,
        )

    async def retry_delivery(
        self,
        artifact_id: str,
        req: BrowserRetryDeliveryRequest,
        *,
        actor: str = "",
    ) -> DeliveryRecord:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur_a = await conn.execute(
                "SELECT lifecycle_status FROM artifacts WHERE artifact_id = ?",
                (artifact_id,),
            )
            art = await cur_a.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND,
                    f"Artifact {artifact_id!r} not found.",
                )
            if art["lifecycle_status"] == LifecycleStatus.ARCHIVED.value:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_ARCHIVED,
                    f"Artifact {artifact_id!r} is archived and read-only.",
                )

            cur = await conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ? AND artifact_id = ?",
                (req.delivery_id, artifact_id),
            )
            dlv = await cur.fetchone()
            if dlv is None:
                raise LocalArtifactsError(
                    ErrorCode.DELIVERY_NOT_FOUND,
                    f"Delivery {req.delivery_id!r} not found for artifact {artifact_id!r}.",
                )
            status = dlv["status"]
            if status == DeliveryStatus.UNCERTAIN.value and not req.confirm_uncertain:
                raise LocalArtifactsError(
                    ErrorCode.DELIVERY_UNCERTAIN,
                    "Delivery outcome is uncertain; confirm_uncertain=true is required to retry.",
                )
            if status not in {
                DeliveryStatus.UNCERTAIN.value,
                DeliveryStatus.DEAD_LETTER.value,
                DeliveryStatus.RETRY_SCHEDULED.value,
            }:
                raise LocalArtifactsError(
                    ErrorCode.LEASE_CONFLICT,
                    f"Cannot manually retry delivery in status {status!r}.",
                )
            new_max_attempts = max(int(dlv["max_attempts"]), int(dlv["attempt_count"]) + 1)
            new_confirm_gen = int(dlv["confirm_generation"])
            if status == DeliveryStatus.UNCERTAIN.value and req.confirm_uncertain:
                new_confirm_gen += 1
            await conn.execute(
                """
                UPDATE deliveries
                SET status = 'queued',
                    next_attempt_at_ms = ?,
                    lease_id = NULL,
                    leased_at_ms = NULL,
                    lease_expires_at_ms = NULL,
                    lease_deadline_at_ms = NULL,
                    max_attempts = ?,
                    confirm_generation = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                """,
                (now_ms, new_max_attempts, new_confirm_gen, now_ms, req.delivery_id),
            )
            await conn.execute(
                """
                UPDATE artifacts
                SET latest_delivery_status = 'queued',
                    workflow_status = 'pending_agent',
                    updated_at_ms = ?
                WHERE artifact_id = ? AND latest_delivery_id = ?
                """,
                (now_ms, artifact_id, req.delivery_id),
            )
            cur_u = await conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id = ?", (req.delivery_id,)
            )
            updated = self._row_to_delivery(await cur_u.fetchone())
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_DELIVERY_STATUS,
                    {
                        "delivery_id": req.delivery_id,
                        "status": DeliveryStatus.QUEUED.value,
                        "actor": actor,
                    },
                    now_ms,
                )
            )
        self._emit_entries(changes, wake_scheduler=True)
        return updated
