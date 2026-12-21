"""Artifact replies, snapshot reads, listing, acks, archiving, and deletion."""

from __future__ import annotations

import json
from typing import Any

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    MAX_PAYLOAD_BYTES,
    DeliveryStatus,
    ErrorCode,
    EventType,
    Harness,
    LifecycleStatus,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    ArtifactFullResponse,
    ArtifactListResponse,
    ArtifactSummary,
    ChangeLogEntry,
    DeliveryRecord,
    EventRecord,
    ReplyArtifactRequest,
)
from local_artifacts.core.protocol import (
    SSE_ARTIFACT_ARCHIVED,
    SSE_ARTIFACT_DELETED,
    SSE_ARTIFACT_REPLIED,
    SSE_ARTIFACT_STATUS_CHANGED,
)
from local_artifacts.core.security import generate_id, request_hash
from local_artifacts.server.db.schema import (
    _decode_cursor,
    _encode_cursor,
    _encode_json_bounded,
)

_LIST_ARTIFACTS_SQL = """
    SELECT a.*, sb.current_session_id AS session_id
    FROM artifacts a
    LEFT JOIN session_bindings sb ON sb.binding_id = a.binding_id
    WHERE (? IS NULL OR a.lifecycle_status = ?)
      AND (? IS NULL OR a.workflow_status = ?)
      AND (? IS NULL OR a.harness = ?)
      AND (? IS NULL OR sb.current_session_id = ?)
      AND (? IS NULL OR a.origin_client_id = ?)
      AND (? IS NULL OR a.updated_at_ms < ? OR (a.updated_at_ms = ? AND a.artifact_id < ?))
    ORDER BY a.updated_at_ms DESC, a.artifact_id DESC
    LIMIT ?
"""


class ArtifactsLifecycleMixin:
    """Implements reply, read, list, ack, archive, and delete operations on SQLite WAL."""

    clock: Clock
    public_base_url: str

    async def reply_to_artifact(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]:
        req_hash = request_hash({"artifact_id": artifact_id, **req.model_dump(mode="json")})
        changes: list[ChangeLogEntry] = []

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cached = await self._check_idempotency(conn, "reply", idempotency_key, req_hash, now_ms)
            if cached is not None:
                return ArtifactSummary(**cached), True

            cur = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )

            latest_user_seq = int(art["latest_user_event_seq"])
            latest_handled_seq = int(art["latest_handled_event_seq"])
            new_workflow = art["workflow_status"]

            if req.ack_event_id:
                acked_seq = await self._mark_event_acked_in_tx(
                    conn, artifact_id, req.ack_event_id, note=req.message, now_ms=now_ms
                )
                latest_handled_seq = max(latest_handled_seq, acked_seq)
                # Older replies must never clear a newer pending user event.
                if latest_handled_seq >= latest_user_seq:
                    new_workflow = req.status.value
            else:
                latest_handled_seq = max(latest_handled_seq, latest_user_seq)
                new_workflow = req.status.value

            # Record agent reply event for timeline history
            event_id = generate_id("evt")
            payload: dict[str, Any] = {"message": req.message, "status": req.status.value}
            if req.host_data is not None:
                payload["host_data"] = req.host_data
            payload_json = _encode_json_bounded(payload, MAX_PAYLOAD_BYTES, "reply payload")
            await conn.execute(
                """
                INSERT INTO events (
                    event_id, artifact_id, artifact_version, event_type, action,
                    payload_json, state_snapshot_json, state_revision, actor, created_at_ms
                ) VALUES (?, ?, ?, ?, 'reply', ?, '{}', 0, ?, ?)
                """,
                (
                    event_id,
                    artifact_id,
                    int(art["current_version"]),
                    EventType.AGENT_REPLIED.value,
                    payload_json,
                    actor,
                    now_ms,
                ),
            )

            # Sync latest_delivery_status if the referenced delivery was transitioned to delivered
            latest_dlv_status = art["latest_delivery_status"]
            if art["latest_delivery_id"]:
                cur_d = await conn.execute(
                    "SELECT status FROM deliveries WHERE delivery_id = ?",
                    (art["latest_delivery_id"],),
                )
                drow = await cur_d.fetchone()
                if drow is not None:
                    latest_dlv_status = drow["status"]

            await conn.execute(
                """
                UPDATE artifacts
                SET workflow_status = ?,
                    latest_handled_event_seq = ?,
                    last_agent_reply = ?,
                    last_agent_reply_at_ms = ?,
                    latest_delivery_status = ?,
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (
                    new_workflow,
                    latest_handled_seq,
                    req.message,
                    now_ms,
                    latest_dlv_status,
                    now_ms,
                    artifact_id,
                ),
            )

            summary = await self._fetch_summary(conn, artifact_id, public_base_url)
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_ARTIFACT_REPLIED,
                    {
                        "artifact_id": artifact_id,
                        "event_id": event_id,
                        "message": req.message,
                        "status": req.status.value,
                        "workflow_status": summary.workflow_status.value,
                        "host_data": req.host_data,
                        "latest_handled_event_seq": summary.latest_handled_event_seq,
                        "display_badge": summary.display_badge,
                    },
                    now_ms,
                )
            )
            await self._store_idempotency(
                conn, "reply", idempotency_key, req_hash, summary.model_dump(mode="json"), now_ms
            )

        self._emit_entries(changes, wake_scheduler=bool(req.ack_event_id))
        return summary, False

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
        # Execute cursor read FIRST and all snapshot SELECTs inside one BEGIN DEFERRED transaction.
        async with self._read_transaction() as conn:
            cursor = await self._current_cursor_in_tx(conn)
            summary = await self._fetch_summary(conn, artifact_id, public_base_url)
            target_version = version if version is not None else summary.version

            cur_v = await conn.execute(
                """
                SELECT version, html, libraries_json, state_schema_version
                FROM artifact_versions
                WHERE artifact_id = ? AND version = ?
                """,
                (artifact_id, target_version),
            )
            vrow = await cur_v.fetchone()
            if vrow is None:
                raise LocalArtifactsError(
                    ErrorCode.VERSION_CONFLICT,
                    f"Version {target_version} not found for artifact {artifact_id!r}.",
                )

            cur_vs = await conn.execute(
                "SELECT version FROM artifact_versions WHERE artifact_id = ? ORDER BY version ASC",
                (artifact_id,),
            )
            versions = [int(r["version"]) for r in await cur_vs.fetchall()]

            cur_s = await conn.execute(
                """
                SELECT draft_state_json, last_submitted_state_json, state_revision
                FROM artifact_state
                WHERE artifact_id = ?
                """,
                (artifact_id,),
            )
            srow = await cur_s.fetchone()
            draft_state = json.loads(srow["draft_state_json"]) if srow else {}
            last_submitted = json.loads(srow["last_submitted_state_json"]) if srow else {}
            state_revision = int(srow["state_revision"]) if srow else 0

            recent_events: list[EventRecord] = []
            if include_events and events_limit > 0:
                cur_e = await conn.execute(
                    """
                    SELECT * FROM events
                    WHERE artifact_id = ?
                    ORDER BY seq DESC
                    LIMIT ?
                    """,
                    (artifact_id, events_limit),
                )
                recent_events = [self._row_to_event(r) for r in await cur_e.fetchall()]

            latest_delivery: DeliveryRecord | None = None
            cur_d = await conn.execute(
                """
                SELECT * FROM deliveries
                WHERE artifact_id = ?
                ORDER BY seq DESC, updated_at_ms DESC
                LIMIT 1
                """,
                (artifact_id,),
            )
            drow = await cur_d.fetchone()
            if drow is not None:
                latest_delivery = self._row_to_delivery(drow)

            cur_m = await conn.execute(
                """
                SELECT media_id, artifact_id, filename, mime_type, ext,
                       size_bytes, sha256, width, height, duration_ms, created_at_ms
                FROM artifact_media
                WHERE artifact_id = ?
                ORDER BY created_at_ms ASC, media_id ASC
                """,
                (artifact_id,),
            )
            media_items = [self._row_to_media_row(r).to_record(public_base_url) for r in await cur_m.fetchall()]

        return ArtifactFullResponse(
            artifact=summary,
            html=vrow["html"] if include_html else None,
            libraries=json.loads(vrow["libraries_json"]),
            state_schema_version=int(vrow["state_schema_version"]),
            draft_state=draft_state,
            last_submitted_state=last_submitted,
            state_revision=state_revision,
            recent_events=recent_events,
            latest_delivery=latest_delivery,
            versions=versions,
            media=media_items,
            stream_cursor=cursor,
        )

    async def list_artifacts(
        self,
        *,
        public_base_url: str,
        lifecycle_status: LifecycleStatus | None = None,
        workflow_status: WorkflowStatus | None = None,
        harness: Harness | None = None,
        session_id: str | None = None,
        origin_client_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> ArtifactListResponse:
        ls_val = lifecycle_status.value if lifecycle_status is not None else None
        ws_val = workflow_status.value if workflow_status is not None else None
        h_val = harness.value if harness is not None else None
        decoded = _decode_cursor(cursor)
        cur_ts: int | None = decoded[0] if decoded is not None else None
        cur_id: str | None = decoded[1] if decoded is not None else None
        bounded_limit = max(1, min(limit, 100))
        params = (
            ls_val,
            ls_val,
            ws_val,
            ws_val,
            h_val,
            h_val,
            session_id,
            session_id,
            origin_client_id,
            origin_client_id,
            cur_ts,
            cur_ts,
            cur_ts,
            cur_id,
            bounded_limit + 1,
        )

        # Single BEGIN DEFERRED transaction with stream_cursor sampled FIRST.
        async with self._read_transaction() as conn:
            stream_cursor = await self._current_cursor_in_tx(conn)
            cur = await conn.execute(_LIST_ARTIFACTS_SQL, params)
            rows = await cur.fetchall()

        has_more = len(rows) > bounded_limit
        page_rows = rows[:bounded_limit]
        items = [self._row_to_summary(r, public_base_url) for r in page_rows]
        next_cursor = (
            _encode_cursor(items[-1].updated_at_ms, items[-1].artifact_id)
            if has_more and items
            else None
        )
        return ArtifactListResponse(items=items, next_cursor=next_cursor, stream_cursor=stream_cursor)

    async def get_event(self, event_id: str) -> EventRecord:
        row = await self._read_fetchone("SELECT * FROM events WHERE event_id = ?", (event_id,))
        if row is None:
            raise LocalArtifactsError(ErrorCode.EVENT_NOT_FOUND, f"Event {event_id!r} not found.")
        return self._row_to_event(row)

    async def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: WorkflowStatus = WorkflowStatus.REPLIED,
        artifact_id: str | None = None,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> ArtifactSummary:
        summary, _replayed = await self.ack_event_with_replay(
            event_id,
            note=note,
            status=status,
            artifact_id=artifact_id,
            actor=actor,
            idempotency_key=idempotency_key,
        )
        return summary

    async def ack_event_with_replay(
        self,
        event_id: str,
        *,
        note: str = "",
        status: WorkflowStatus = WorkflowStatus.REPLIED,
        artifact_id: str | None = None,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]:
        req_hash = request_hash(
            {
                "event_id": event_id,
                "note": note,
                "status": status.value,
                "artifact_id": artifact_id,
            }
        )
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cached = await self._check_idempotency(conn, "ack", idempotency_key, req_hash, now_ms)
            if cached is not None:
                return ArtifactSummary(**cached), True

            cur_e = await conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,))
            ev = await cur_e.fetchone()
            if ev is None:
                raise LocalArtifactsError(ErrorCode.EVENT_NOT_FOUND, f"Event {event_id!r} not found.")
            ev_artifact_id = ev["artifact_id"]
            if artifact_id is not None and ev_artifact_id != artifact_id:
                raise LocalArtifactsError(
                    ErrorCode.EVENT_NOT_FOUND,
                    f"Event {event_id!r} does not belong to artifact {artifact_id!r}.",
                )

            cur_a = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (ev_artifact_id,))
            art = await cur_a.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {ev_artifact_id!r} not found."
                )

            acked_seq = await self._mark_event_acked_in_tx(
                conn, ev_artifact_id, event_id, note=note, now_ms=now_ms
            )
            latest_user_seq = int(art["latest_user_event_seq"])
            latest_handled_seq = max(int(art["latest_handled_event_seq"]), acked_seq)
            new_workflow = art["workflow_status"]
            if latest_handled_seq >= latest_user_seq:
                new_workflow = status.value

            latest_dlv_status = art["latest_delivery_status"]
            if art["latest_delivery_id"]:
                cur_d = await conn.execute(
                    "SELECT status FROM deliveries WHERE delivery_id = ?",
                    (art["latest_delivery_id"],),
                )
                drow = await cur_d.fetchone()
                if drow is not None:
                    latest_dlv_status = drow["status"]

            # Never modify lifecycle_status; archived artifacts stay archived.
            await conn.execute(
                """
                UPDATE artifacts
                SET workflow_status = ?,
                    latest_handled_event_seq = ?,
                    latest_delivery_status = ?,
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (new_workflow, latest_handled_seq, latest_dlv_status, now_ms, ev_artifact_id),
            )
            summary = await self._fetch_summary(conn, ev_artifact_id, self.public_base_url)
            changes.append(
                await self._insert_change(
                    conn,
                    ev_artifact_id,
                    SSE_ARTIFACT_STATUS_CHANGED,
                    {
                        "event_id": event_id,
                        "workflow_status": summary.workflow_status.value,
                        "latest_handled_event_seq": summary.latest_handled_event_seq,
                        "latest_delivery_status": (
                            summary.latest_delivery_status.value
                            if summary.latest_delivery_status
                            else None
                        ),
                        "display_badge": summary.display_badge,
                    },
                    now_ms,
                )
            )
            await self._store_idempotency(
                conn, "ack", idempotency_key, req_hash, summary.model_dump(mode="json"), now_ms
            )

        self._emit_entries(changes, wake_scheduler=True)
        return summary, False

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
        req_hash = request_hash(
            {"artifact_id": artifact_id, "archived": archived, "reason": reason}
        )
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cached = await self._check_idempotency(conn, "archive", idempotency_key, req_hash, now_ms)
            if cached is not None:
                return ArtifactSummary(**cached), True

            cur = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )
            new_lifecycle = LifecycleStatus.ARCHIVED.value if archived else LifecycleStatus.ACTIVE.value
            archived_at = now_ms if archived else None
            await conn.execute(
                """
                UPDATE artifacts
                SET lifecycle_status = ?, archived_at_ms = ?, updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (new_lifecycle, archived_at, now_ms, artifact_id),
            )

            # When archiving, supersede ALL pending queued/retry_scheduled deliveries (never in_flight/uncertain).
            if archived:
                superseded_changes = await self._supersede_pending_live_deliveries(
                    conn,
                    artifact_id,
                    art["binding_id"] or "",
                    now_ms,
                    event_type_filter=None,
                )
                changes.extend(superseded_changes)
                if superseded_changes and art["latest_delivery_id"]:
                    cur_d = await conn.execute(
                        "SELECT status FROM deliveries WHERE delivery_id = ?",
                        (art["latest_delivery_id"],),
                    )
                    drow = await cur_d.fetchone()
                    if drow is not None and drow["status"] == DeliveryStatus.SUPERSEDED.value:
                        new_wf = (
                            WorkflowStatus.WAITING_FOR_INPUT.value
                            if bool(art["await_input"])
                            else WorkflowStatus.IDLE.value
                        )
                        await conn.execute(
                            """
                            UPDATE artifacts
                            SET latest_delivery_status = 'superseded',
                                workflow_status = CASE
                                    WHEN workflow_status = 'pending_agent' THEN ?
                                    ELSE workflow_status
                                END,
                                updated_at_ms = ?
                            WHERE artifact_id = ?
                            """,
                            (new_wf, now_ms, artifact_id),
                        )

            summary = await self._fetch_summary(conn, artifact_id, public_base_url)
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_ARTIFACT_ARCHIVED,
                    {
                        "artifact_id": artifact_id,
                        "lifecycle_status": new_lifecycle,
                        "reason": reason,
                        "display_badge": summary.display_badge,
                    },
                    now_ms,
                )
            )
            await self._store_idempotency(
                conn, "archive", idempotency_key, req_hash, summary.model_dump(mode="json"), now_ms
            )

        self._emit_entries(changes, wake_scheduler=not archived)
        return summary, False

    async def delete_artifact(
        self,
        artifact_id: str,
        *,
        actor: str = "",
        idempotency_key: str | None = None,
    ) -> None:
        await self.delete_artifact_with_replay(
            artifact_id,
            actor=actor,
            idempotency_key=idempotency_key,
        )

    async def delete_artifact_with_replay(
        self,
        artifact_id: str,
        *,
        actor: str = "",
        scoped_client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool:
        req_hash = request_hash({"artifact_id": artifact_id})
        op = f"delete:{scoped_client_id}" if scoped_client_id is not None else "delete"
        changes: list[ChangeLogEntry] = []
        async with self.coordinator.lock():
            async with self._transaction() as conn:
                now_ms = self.clock.now_ms()
                cached = await self._check_idempotency(conn, op, idempotency_key, req_hash, now_ms)
                if cached is not None:
                    return True

                cur = await conn.execute(
                    "SELECT binding_id, origin_client_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    raise LocalArtifactsError(
                        ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                    )
                if scoped_client_id is not None and str(row["origin_client_id"] or "") != scoped_client_id:
                    raise LocalArtifactsError(
                        ErrorCode.FORBIDDEN_USER,
                        "Client-scoped agent token is not permitted to access another client's artifact.",
                    )
                binding_id = row["binding_id"]
                await conn.execute("DELETE FROM artifact_media WHERE artifact_id = ?", (artifact_id,))
                await conn.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))
                if binding_id:
                    cur_ref = await conn.execute(
                        "SELECT 1 FROM artifacts WHERE binding_id = ? LIMIT 1",
                        (binding_id,),
                    )
                    if await cur_ref.fetchone() is None:
                        cur_dlv = await conn.execute(
                            "SELECT 1 FROM deliveries WHERE binding_id = ? LIMIT 1",
                            (binding_id,),
                        )
                        if await cur_dlv.fetchone() is None:
                            await conn.execute(
                                "DELETE FROM session_bindings WHERE binding_id = ?",
                                (binding_id,),
                            )
                changes.append(
                    await self._insert_change(
                        conn,
                        artifact_id,
                        SSE_ARTIFACT_DELETED,
                        {"artifact_id": artifact_id, "actor": actor},
                        now_ms,
                    )
                )
                await self._store_idempotency(
                    conn,
                    op,
                    idempotency_key,
                    req_hash,
                    {"ok": True, "artifact_id": artifact_id, "deleted": True},
                    now_ms,
                )
            # Clean up media directory after SQLite delete commits; Windows sharing violations are deferred.
            await self.coordinator.remove_artifact_dir_safe(artifact_id)
        self._emit_entries(changes)
        return False

    # Type annotations for mixin composition (provided by Base/ArtifactsRepoMixin)
    _row_to_summary: Any
    _row_to_event: Any
    _row_to_delivery: Any
    _row_to_media_row: Any
    _fetch_summary: Any
    _mark_event_acked_in_tx: Any
    _transaction: Any
    _read_transaction: Any
    _read_fetchone: Any
    _current_cursor_in_tx: Any
    _check_idempotency: Any
    _store_idempotency: Any
    _insert_change: Any
    _emit_entries: Any
    _supersede_pending_live_deliveries: Any
    coordinator: Any
