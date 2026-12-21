"""Artifact creation, updates, ownership checks, and row mapping."""

from __future__ import annotations

import json
from collections.abc import Callable

import aiosqlite

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    MAX_STATE_BYTES,
    DeliveryStatus,
    ErrorCode,
    EventType,
    Harness,
    LifecycleStatus,
    PushMode,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    ArtifactSummary,
    ChangeLogEntry,
    DeliveryRecord,
    EventRecord,
    FallbackTarget,
    PublishArtifactRequest,
    UpdateArtifactRequest,
    derive_display_badge,
)
from local_artifacts.core.protocol import (
    SSE_ARTIFACT_PUBLISHED,
    SSE_ARTIFACT_REPLIED,
    SSE_ARTIFACT_UPDATED,
    SSE_STATE_CHANGED,
)
from local_artifacts.core.security import (
    canonical_json_dumps,
    generate_id,
    request_hash,
    rfc7396_merge_patch,
)
from local_artifacts.server.db.artifacts_lifecycle_repo import ArtifactsLifecycleMixin
from local_artifacts.server.db.schema import (
    VENDOR_MANIFEST_VERSION,
    _artifact_url,
    _check_html_size,
    _encode_json_bounded,
)


class ArtifactsRepoMixin(ArtifactsLifecycleMixin):
    """Implements ArtifactRepository CRUD operations on SQLite WAL."""

    clock: Clock
    public_base_url: str
    _bridge_online_fn: Callable[[str], bool]

    def _row_to_summary(self, row: aiosqlite.Row, public_base_url: str) -> ArtifactSummary:
        lifecycle = LifecycleStatus(row["lifecycle_status"])
        workflow = WorkflowStatus(row["workflow_status"])
        delivery_raw = row["latest_delivery_status"]
        delivery = DeliveryStatus(delivery_raw) if delivery_raw else None
        origin_client = row["origin_client_id"] or ""
        return ArtifactSummary(
            artifact_id=row["artifact_id"],
            url=_artifact_url(public_base_url, row["artifact_id"]),
            title=row["title"],
            description=row["description"],
            lifecycle_status=lifecycle,
            workflow_status=workflow,
            latest_delivery_status=delivery,
            display_badge=derive_display_badge(lifecycle, workflow, delivery),
            push_mode=PushMode(row["push_mode"]),
            debounce_ms=int(row["debounce_ms"]),
            version=int(row["current_version"]),
            harness=Harness(row["harness"]),
            session_id=row["session_id"] or "",
            binding_id=row["binding_id"],
            origin_client_id=origin_client,
            bridge_online=bool(origin_client and self._bridge_online_fn(origin_client)),
            latest_user_event_seq=int(row["latest_user_event_seq"]),
            latest_handled_event_seq=int(row["latest_handled_event_seq"]),
            last_agent_reply=row["last_agent_reply"],
            last_agent_reply_at_ms=row["last_agent_reply_at_ms"],
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            archived_at_ms=row["archived_at_ms"],
        )

    def _row_to_event(self, row: aiosqlite.Row) -> EventRecord:
        return EventRecord(
            seq=int(row["seq"]),
            event_id=row["event_id"],
            artifact_id=row["artifact_id"],
            artifact_version=int(row["artifact_version"]),
            event_type=EventType(row["event_type"]),
            action=row["action"],
            payload=json.loads(row["payload_json"]),
            state_snapshot=json.loads(row["state_snapshot_json"]),
            state_revision=int(row["state_revision"]),
            client_event_id=row["client_event_id"],
            actor=row["actor"],
            acked_by_agent_at_ms=row["acked_by_agent_at_ms"],
            agent_ack_note=row["agent_ack_note"],
            created_at_ms=int(row["created_at_ms"]),
        )

    def _row_to_delivery(self, row: aiosqlite.Row) -> DeliveryRecord:
        fb_raw = json.loads(row["fallback_target_json"] or "{}")
        return DeliveryRecord(
            delivery_id=row["delivery_id"],
            event_id=row["event_id"],
            seq=int(row["seq"]),
            artifact_id=row["artifact_id"],
            binding_id=row["binding_id"],
            target_client_id=row["target_client_id"],
            harness=Harness(row["harness"]),
            session_id=row["session_id"],
            fallback_target=FallbackTarget(**fb_raw) if fb_raw else FallbackTarget(),
            status=DeliveryStatus(row["status"]),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]),
            lease_id=row["lease_id"],
            leased_at_ms=row["leased_at_ms"],
            lease_expires_at_ms=row["lease_expires_at_ms"],
            lease_deadline_at_ms=row["lease_deadline_at_ms"],
            next_attempt_at_ms=int(row["next_attempt_at_ms"]),
            last_error=row["last_error"],
            created_at_ms=int(row["created_at_ms"]),
            updated_at_ms=int(row["updated_at_ms"]),
            delivered_at_ms=row["delivered_at_ms"],
        )

    async def _fetch_summary(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        public_base_url: str,
    ) -> ArtifactSummary:
        cur = await conn.execute(
            """
            SELECT a.*, sb.current_session_id AS session_id
            FROM artifacts a
            LEFT JOIN session_bindings sb ON sb.binding_id = a.binding_id
            WHERE a.artifact_id = ?
            """,
            (artifact_id,),
        )
        row = await cur.fetchone()
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.ARTIFACT_NOT_FOUND,
                f"Artifact {artifact_id!r} not found.",
            )
        return self._row_to_summary(row, public_base_url)

    async def get_artifact_owner(self, artifact_id: str) -> str:
        """Return origin_client_id for an artifact, raising ARTIFACT_NOT_FOUND if missing."""
        row = await self._read_fetchone(
            "SELECT origin_client_id FROM artifacts WHERE artifact_id = ?",
            (artifact_id,),
        )
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
            )
        return str(row["origin_client_id"] or "")

    async def get_event_owner(self, event_id: str) -> tuple[str, str]:
        """Return (artifact_id, origin_client_id) for an event, raising EVENT_NOT_FOUND if missing."""
        row = await self._read_fetchone(
            """
            SELECT e.artifact_id, a.origin_client_id
            FROM events e
            JOIN artifacts a ON a.artifact_id = e.artifact_id
            WHERE e.event_id = ?
            """,
            (event_id,),
        )
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.EVENT_NOT_FOUND, f"Event {event_id!r} not found."
            )
        return str(row["artifact_id"]), str(row["origin_client_id"] or "")

    async def publish_artifact(
        self,
        req: PublishArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
        scoped_client_id: str | None = None,
    ) -> tuple[ArtifactSummary, bool]:
        _check_html_size(req.html)
        state_json = _encode_json_bounded(req.initial_state, MAX_STATE_BYTES, "initial_state")
        req_hash = request_hash(req.model_dump(mode="json"))
        changes: list[ChangeLogEntry] = []

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cached = await self._check_idempotency(conn, "publish", idempotency_key, req_hash, now_ms)
            if cached is not None:
                return ArtifactSummary(**cached), True

            origin_client = req.origin_client_id.strip()
            if req.reserved_artifact_id:
                cur_res = await conn.execute(
                    """
                    SELECT owner_client_id, expires_at_ms
                    FROM artifact_reservations
                    WHERE artifact_id = ?
                    """,
                    (req.reserved_artifact_id,),
                )
                res_row = await cur_res.fetchone()
                if res_row is None or int(res_row["expires_at_ms"]) <= now_ms:
                    raise LocalArtifactsError(
                        ErrorCode.ARTIFACT_NOT_FOUND,
                        f"Reservation {req.reserved_artifact_id!r} not found or expired.",
                    )
                res_owner = str(res_row["owner_client_id"] or "")
                if scoped_client_id is not None and res_owner != scoped_client_id:
                    raise LocalArtifactsError(
                        ErrorCode.FORBIDDEN_USER,
                        "Client-scoped agent token cannot publish another client's reservation.",
                    )
                if res_owner and origin_client and origin_client != res_owner:
                    raise LocalArtifactsError(
                        ErrorCode.FORBIDDEN_USER,
                        "Reservation owner_client_id does not match origin_client_id.",
                    )
                await conn.execute(
                    "DELETE FROM artifact_reservations WHERE artifact_id = ?",
                    (req.reserved_artifact_id,),
                )
                artifact_id = req.reserved_artifact_id
            else:
                artifact_id = generate_id("art")

            binding_id: str | None = None
            session_id = req.session_id.strip()
            profile = req.fallback_target.profile or "default"

            if req.harness != Harness.STANDALONE and req.await_input and not origin_client:
                raise LocalArtifactsError(
                    ErrorCode.SESSION_UNAVAILABLE,
                    f"Interactive artifact for harness={req.harness.value!r} requires a non-empty origin_client_id.",
                )

            if req.harness != Harness.STANDALONE or session_id:
                cur_b = await conn.execute(
                    """
                    SELECT binding_id FROM session_bindings
                    WHERE client_id = ? AND harness = ? AND profile = ? AND current_session_id = ?
                    ORDER BY updated_at_ms DESC
                    LIMIT 1
                    """,
                    (origin_client, req.harness.value, profile, session_id),
                )
                existing_b = await cur_b.fetchone()
                if existing_b is not None:
                    binding_id = str(existing_b["binding_id"])
                else:
                    binding_id = generate_id("bnd")
                    await conn.execute(
                        """
                        INSERT INTO session_bindings (
                            binding_id, client_id, harness, profile,
                            original_session_id, current_session_id,
                            binding_revision, updated_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            binding_id,
                            origin_client,
                            req.harness.value,
                            profile,
                            session_id,
                            session_id,
                            now_ms,
                        ),
                    )

            initial_workflow = (
                WorkflowStatus.WAITING_FOR_INPUT if req.await_input else WorkflowStatus.IDLE
            )
            fallback_json = canonical_json_dumps(req.fallback_target.model_dump(mode="json"))

            await conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, title, description, lifecycle_status, workflow_status,
                    current_version, push_mode, debounce_ms, await_input, harness,
                    binding_id, origin_client_id, fallback_target_json, created_by,
                    created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, 'active', ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    req.title,
                    req.description,
                    initial_workflow.value,
                    req.push_mode.value,
                    req.debounce_ms,
                    1 if req.await_input else 0,
                    req.harness.value,
                    binding_id,
                    req.origin_client_id.strip(),
                    fallback_json,
                    req.created_by or actor,
                    now_ms,
                    now_ms,
                ),
            )
            await conn.execute(
                """
                INSERT INTO artifact_versions (
                    artifact_id, version, html, libraries_json,
                    state_schema_version, vendor_manifest_version,
                    change_summary, created_by, created_at_ms
                ) VALUES (?, 1, ?, ?, ?, ?, 'Initial publish', ?, ?)
                """,
                (
                    artifact_id,
                    req.html,
                    canonical_json_dumps(req.libraries),
                    req.state_schema_version,
                    VENDOR_MANIFEST_VERSION,
                    req.created_by or actor,
                    now_ms,
                ),
            )
            await conn.execute(
                """
                INSERT INTO artifact_state (
                    artifact_id, draft_state_json, last_submitted_state_json,
                    state_revision, updated_at_ms
                ) VALUES (?, ?, ?, 0, ?)
                """,
                (artifact_id, state_json, state_json, now_ms),
            )

            summary = await self._fetch_summary(conn, artifact_id, public_base_url)
            changes.append(
                await self._insert_change(
                    conn,
                    artifact_id,
                    SSE_ARTIFACT_PUBLISHED,
                    {
                        "artifact_id": artifact_id,
                        "title": summary.title,
                        "version": 1,
                        "workflow_status": summary.workflow_status.value,
                        "display_badge": summary.display_badge,
                    },
                    now_ms,
                )
            )
            await self._store_idempotency(
                conn, "publish", idempotency_key, req_hash, summary.model_dump(mode="json"), now_ms
            )

        self._emit_entries(changes)
        return summary, False

    async def update_artifact(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]:
        if req.html is not None:
            _check_html_size(req.html)
        req_hash = request_hash({"artifact_id": artifact_id, **req.model_dump(mode="json")})
        changes: list[ChangeLogEntry] = []

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cached = await self._check_idempotency(conn, "update", idempotency_key, req_hash, now_ms)
            if cached is not None:
                return ArtifactSummary(**cached), True

            cur = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
            art = await cur.fetchone()
            if art is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )

            current_version = int(art["current_version"])
            if req.expected_version is not None and req.expected_version != current_version:
                raise LocalArtifactsError(
                    ErrorCode.VERSION_CONFLICT,
                    f"Expected version {req.expected_version}, current version is {current_version}.",
                    details={"expected_version": req.expected_version, "current_version": current_version},
                )

            new_version = current_version
            if req.html is not None or req.libraries is not None or req.state_schema_version is not None:
                cur_v = await conn.execute(
                    """
                    SELECT html, libraries_json, state_schema_version
                    FROM artifact_versions
                    WHERE artifact_id = ? AND version = ?
                    """,
                    (artifact_id, current_version),
                )
                prev_v = await cur_v.fetchone()
                new_version = current_version + 1
                html_val = req.html if req.html is not None else prev_v["html"]
                libs_json = (
                    canonical_json_dumps(req.libraries)
                    if req.libraries is not None
                    else prev_v["libraries_json"]
                )
                schema_ver = (
                    req.state_schema_version
                    if req.state_schema_version is not None
                    else int(prev_v["state_schema_version"])
                )
                await conn.execute(
                    """
                    INSERT INTO artifact_versions (
                        artifact_id, version, html, libraries_json,
                        state_schema_version, vendor_manifest_version,
                        change_summary, created_by, created_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        artifact_id,
                        new_version,
                        html_val,
                        libs_json,
                        schema_ver,
                        VENDOR_MANIFEST_VERSION,
                        req.change_summary,
                        actor,
                        now_ms,
                    ),
                )

            if req.state_patch is not None:
                cur_s = await conn.execute(
                    "SELECT draft_state_json, state_revision FROM artifact_state WHERE artifact_id = ?",
                    (artifact_id,),
                )
                st = await cur_s.fetchone()
                merged = rfc7396_merge_patch(json.loads(st["draft_state_json"]), req.state_patch)
                merged_json = _encode_json_bounded(merged, MAX_STATE_BYTES, "draft_state")
                new_rev = int(st["state_revision"]) + 1
                await conn.execute(
                    """
                    UPDATE artifact_state
                    SET draft_state_json = ?, state_revision = ?, updated_at_ms = ?
                    WHERE artifact_id = ?
                    """,
                    (merged_json, new_rev, now_ms, artifact_id),
                )
                changes.append(
                    await self._insert_change(
                        conn,
                        artifact_id,
                        SSE_STATE_CHANGED,
                        {"state_revision": new_rev, "source": "agent_update", "mutation_id": None},
                        now_ms,
                    )
                )

            latest_user_seq = int(art["latest_user_event_seq"])
            latest_handled_seq = int(art["latest_handled_event_seq"])
            workflow_status = art["workflow_status"]
            last_reply = art["last_agent_reply"]
            last_reply_at = art["last_agent_reply_at_ms"]
            effective_await_input = (
                req.await_input if req.await_input is not None else bool(art["await_input"])
            )

            if req.ack_event_id:
                acked_seq = await self._mark_event_acked_in_tx(
                    conn,
                    artifact_id,
                    req.ack_event_id,
                    note=req.reply_message or req.change_summary,
                    now_ms=now_ms,
                )
                latest_handled_seq = max(latest_handled_seq, acked_seq)
                if latest_handled_seq >= latest_user_seq:
                    workflow_status = (
                        WorkflowStatus.WAITING_FOR_INPUT.value
                        if effective_await_input
                        else WorkflowStatus.REPLIED.value
                    )

            if req.reply_message is not None:
                last_reply = req.reply_message
                last_reply_at = now_ms
                if not req.ack_event_id:
                    latest_handled_seq = latest_user_seq
                if latest_handled_seq >= latest_user_seq:
                    workflow_status = (
                        WorkflowStatus.WAITING_FOR_INPUT.value
                        if effective_await_input
                        else WorkflowStatus.REPLIED.value
                    )

            latest_dlv_status = art["latest_delivery_status"]
            if req.ack_event_id and art["latest_delivery_id"]:
                cur_d = await conn.execute(
                    "SELECT status FROM deliveries WHERE delivery_id = ?",
                    (art["latest_delivery_id"],),
                )
                drow = await cur_d.fetchone()
                if drow is not None:
                    latest_dlv_status = drow["status"]

            title = req.title if req.title is not None else art["title"]
            description = req.description if req.description is not None else art["description"]
            push_mode = req.push_mode.value if req.push_mode is not None else art["push_mode"]
            debounce_ms = req.debounce_ms if req.debounce_ms is not None else int(art["debounce_ms"])
            await_input = 1 if effective_await_input else 0

            # Never modify lifecycle_status here; archived artifacts stay archived.
            await conn.execute(
                """
                UPDATE artifacts
                SET title = ?, description = ?, current_version = ?,
                    push_mode = ?, debounce_ms = ?, await_input = ?,
                    workflow_status = ?, latest_handled_event_seq = ?,
                    last_agent_reply = ?, last_agent_reply_at_ms = ?,
                    latest_delivery_status = ?,
                    updated_at_ms = ?
                WHERE artifact_id = ?
                """,
                (
                    title,
                    description,
                    new_version,
                    push_mode,
                    debounce_ms,
                    await_input,
                    workflow_status,
                    latest_handled_seq,
                    last_reply,
                    last_reply_at,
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
                    SSE_ARTIFACT_UPDATED,
                    {
                        "artifact_id": artifact_id,
                        "version": new_version,
                        "change_summary": req.change_summary,
                        "workflow_status": summary.workflow_status.value,
                        "display_badge": summary.display_badge,
                    },
                    now_ms,
                )
            )
            if req.reply_message is not None:
                changes.append(
                    await self._insert_change(
                        conn,
                        artifact_id,
                        SSE_ARTIFACT_REPLIED,
                        {
                            "artifact_id": artifact_id,
                            "message": req.reply_message,
                            "status": summary.workflow_status.value,
                            "workflow_status": summary.workflow_status.value,
                            "host_data": None,
                            "latest_handled_event_seq": summary.latest_handled_event_seq,
                            "display_badge": summary.display_badge,
                        },
                        now_ms,
                    )
                )
            await self._store_idempotency(
                conn, "update", idempotency_key, req_hash, summary.model_dump(mode="json"), now_ms
            )

        self._emit_entries(changes, wake_scheduler=bool(req.ack_event_id))
        return summary, False

    async def _mark_event_acked_in_tx(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        event_id: str,
        *,
        note: str,
        now_ms: int,
    ) -> int:
        cur = await conn.execute(
            "SELECT seq, artifact_id FROM events WHERE event_id = ?",
            (event_id,),
        )
        row = await cur.fetchone()
        if row is None or row["artifact_id"] != artifact_id:
            raise LocalArtifactsError(
                ErrorCode.EVENT_NOT_FOUND,
                f"Event {event_id!r} not found for artifact {artifact_id!r}.",
            )
        await conn.execute(
            """
            UPDATE events
            SET acked_by_agent_at_ms = COALESCE(acked_by_agent_at_ms, ?),
                agent_ack_note = ?
            WHERE event_id = ?
            """,
            (now_ms, note, event_id),
        )
        # If there is an active/uncertain delivery for this event, mark it delivered.
        await conn.execute(
            """
            UPDATE deliveries
            SET status = 'delivered',
                delivered_at_ms = COALESCE(delivered_at_ms, ?),
                lease_id = NULL,
                updated_at_ms = ?
            WHERE event_id = ?
              AND status IN ('queued', 'in_flight', 'retry_scheduled', 'accepted', 'uncertain')
            """,
            (now_ms, now_ms, event_id),
        )
        return int(row["seq"])

