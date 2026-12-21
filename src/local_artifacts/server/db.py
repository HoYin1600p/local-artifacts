"""SQLite WAL repository, transactional outbox, fenced leases, and change log."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.constants import (
    DEFAULT_IDEMPOTENCY_TTL_HOURS,
    DEFAULT_LEASE_MAX_DURATION_MS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_MAX_DELIVERY_ATTEMPTS,
    DEFAULT_RETENTION_CHANGELOG_DAYS,
    DEFAULT_RETENTION_DELIVERIES_DAYS,
    DEFAULT_RETENTION_LIVE_EVENTS_DAYS,
    DEFAULT_RETRY_BASE_MS,
    DEFAULT_RETRY_MAX_MS,
    MAX_HTML_BYTES,
    MAX_PAYLOAD_BYTES,
    MAX_STATE_BYTES,
    SCHEMA_VERSION,
    DeliveryStatus,
    ErrorCode,
    EventType,
    Harness,
    LifecycleStatus,
    PushMode,
    WakeOutcome,
    WorkflowStatus,
)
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
    EventRecord,
    FallbackTarget,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
    derive_display_badge,
)
from local_artifacts.core.protocol import (
    SSE_ARTIFACT_ARCHIVED,
    SSE_ARTIFACT_DELETED,
    SSE_ARTIFACT_PUBLISHED,
    SSE_ARTIFACT_REPLIED,
    SSE_ARTIFACT_STATUS_CHANGED,
    SSE_ARTIFACT_UPDATED,
    SSE_DELIVERY_STATUS,
    SSE_STATE_CHANGED,
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)
from local_artifacts.core.security import (
    canonical_json_dumps,
    generate_id,
    generate_token,
    request_hash,
    rfc7396_merge_patch,
    sha256_hex,
)

logger = logging.getLogger(__name__)

VENDOR_MANIFEST_VERSION = "1"
WAL_CHECKPOINT_THRESHOLD_BYTES = 64 * 1024 * 1024

SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS session_bindings (
    binding_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    profile TEXT NOT NULL DEFAULT 'default',
    original_session_id TEXT NOT NULL,
    current_session_id TEXT NOT NULL,
    binding_revision INTEGER NOT NULL DEFAULT 1,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    lifecycle_status TEXT NOT NULL DEFAULT 'active'
        CHECK (lifecycle_status IN ('active', 'archived')),
    workflow_status TEXT NOT NULL DEFAULT 'waiting_for_input'
        CHECK (workflow_status IN ('idle', 'waiting_for_input', 'pending_agent', 'replied')),
    current_version INTEGER NOT NULL DEFAULT 1,
    push_mode TEXT NOT NULL DEFAULT 'explicit_submit'
        CHECK (push_mode IN ('explicit_submit', 'debounced_live')),
    debounce_ms INTEGER NOT NULL DEFAULT 2000,
    await_input INTEGER NOT NULL DEFAULT 1,
    harness TEXT NOT NULL DEFAULT 'standalone',
    binding_id TEXT REFERENCES session_bindings(binding_id),
    origin_client_id TEXT NOT NULL DEFAULT '',
    fallback_target_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL DEFAULT '',
    latest_user_event_seq INTEGER NOT NULL DEFAULT 0,
    latest_handled_event_seq INTEGER NOT NULL DEFAULT 0,
    last_agent_reply TEXT,
    last_agent_reply_at_ms INTEGER,
    latest_delivery_id TEXT,
    latest_delivery_status TEXT,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    archived_at_ms INTEGER
);

CREATE TABLE IF NOT EXISTS artifact_versions (
    artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    html TEXT NOT NULL,
    libraries_json TEXT NOT NULL DEFAULT '[]',
    state_schema_version INTEGER NOT NULL DEFAULT 1,
    vendor_manifest_version TEXT NOT NULL DEFAULT '1',
    change_summary TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY (artifact_id, version)
);

CREATE TABLE IF NOT EXISTS artifact_state (
    artifact_id TEXT PRIMARY KEY REFERENCES artifacts(artifact_id) ON DELETE CASCADE,
    draft_state_json TEXT NOT NULL DEFAULT '{}',
    last_submitted_state_json TEXT NOT NULL DEFAULT '{}',
    state_revision INTEGER NOT NULL DEFAULT 0,
    last_mutation_id TEXT,
    debounce_due_at_ms INTEGER,
    debounce_dirty INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    artifact_id TEXT NOT NULL,
    artifact_version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    state_snapshot_json TEXT NOT NULL DEFAULT '{}',
    state_revision INTEGER NOT NULL DEFAULT 0,
    client_event_id TEXT,
    actor TEXT NOT NULL DEFAULT '',
    acked_by_agent_at_ms INTEGER,
    agent_ack_note TEXT,
    superseded_at_ms INTEGER,
    created_at_ms INTEGER NOT NULL,
    FOREIGN KEY (artifact_id, artifact_version)
        REFERENCES artifact_versions(artifact_id, version) ON DELETE CASCADE,
    UNIQUE (artifact_id, client_event_id)
);

CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE REFERENCES events(event_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id) ON DELETE CASCADE,
    binding_id TEXT NOT NULL REFERENCES session_bindings(binding_id),
    target_client_id TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    fallback_target_json TEXT NOT NULL DEFAULT '{}',
    event_type TEXT NOT NULL,
    coalesce_key TEXT,
    status TEXT NOT NULL
        CHECK (status IN (
            'queued',
            'in_flight',
            'retry_scheduled',
            'accepted',
            'delivered',
            'uncertain',
            'superseded',
            'dead_letter'
        )),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 8,
    confirm_generation INTEGER NOT NULL DEFAULT 0,
    lease_id TEXT,
    leased_at_ms INTEGER,
    lease_expires_at_ms INTEGER,
    lease_deadline_at_ms INTEGER,
    next_attempt_at_ms INTEGER NOT NULL,
    last_error TEXT,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    delivered_at_ms INTEGER
);

CREATE TABLE IF NOT EXISTS delivery_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id) ON DELETE CASCADE,
    lease_id TEXT NOT NULL UNIQUE,
    attempt_num INTEGER NOT NULL,
    client_id TEXT NOT NULL,
    leased_at_ms INTEGER NOT NULL,
    lease_expires_at_ms INTEGER NOT NULL,
    completed_at_ms INTEGER,
    outcome TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS change_log (
    change_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id TEXT,
    change_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    scope_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS bridge_clients (
    client_id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    created_at_ms INTEGER NOT NULL,
    revoked_at_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_artifacts_lifecycle_updated
    ON artifacts(lifecycle_status, updated_at_ms DESC, artifact_id DESC);
CREATE INDEX IF NOT EXISTS idx_events_artifact_seq
    ON events(artifact_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_deliveries_binding_status_seq
    ON deliveries(binding_id, status, seq ASC);
CREATE INDEX IF NOT EXISTS idx_deliveries_status_next
    ON deliveries(status, next_attempt_at_ms ASC);
CREATE INDEX IF NOT EXISTS idx_deliveries_client_status
    ON deliveries(target_client_id, status);
CREATE INDEX IF NOT EXISTS idx_deliveries_artifact_seq
    ON deliveries(artifact_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_deliveries_coalesce
    ON deliveries(coalesce_key, status);
CREATE INDEX IF NOT EXISTS idx_delivery_attempts_delivery
    ON delivery_attempts(delivery_id, attempt_num DESC);
CREATE INDEX IF NOT EXISTS idx_change_log_artifact_seq
    ON change_log(artifact_id, change_seq ASC);
CREATE INDEX IF NOT EXISTS idx_idempotency_expires
    ON idempotency_keys(expires_at_ms);
"""


@dataclass
class HeartbeatResult:
    ok: bool
    lease_expires_at_ms: int | None = None
    reason: str = ""


@dataclass
class AckDeliveryResult:
    ok: bool
    deduplicated: bool = False
    binding_revision: int | None = None
    lineage_conflict: bool = False
    status: str = ""
    reason: str = ""


@dataclass
class NackDeliveryResult:
    ok: bool
    status: str = ""
    next_attempt_at_ms: int | None = None
    reason: str = ""


def _artifact_url(public_base_url: str, artifact_id: str) -> str:
    return f"{public_base_url.rstrip('/')}/a/{artifact_id}"


def _encode_json_bounded(value: Any, max_bytes: int, label: str) -> str:
    raw = canonical_json_dumps(value)
    if len(raw.encode("utf-8")) > max_bytes:
        raise LocalArtifactsError(
            ErrorCode.PAYLOAD_TOO_LARGE,
            f"{label} exceeds maximum allowed size of {max_bytes} bytes.",
        )
    return raw


def _check_html_size(html: str) -> None:
    if len(html.encode("utf-8")) > MAX_HTML_BYTES:
        raise LocalArtifactsError(
            ErrorCode.PAYLOAD_TOO_LARGE,
            f"HTML exceeds maximum allowed size of {MAX_HTML_BYTES} bytes.",
        )


def _encode_cursor(updated_at_ms: int, artifact_id: str) -> str:
    return f"{updated_at_ms}:{artifact_id}"


def _decode_cursor(cursor: str | None) -> tuple[int, str] | None:
    if not cursor:
        return None
    ts_str, sep, art_id = cursor.partition(":")
    if not sep or not ts_str.isdigit() or not art_id:
        raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, f"Invalid pagination cursor: {cursor!r}")
    return int(ts_str), art_id


class ArtifactDatabase:
    """SQLite WAL database implementing ArtifactRepository, ChangeLogRepository, and outbox ops."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Clock | None = None,
        sqlite_synchronous: str = "FULL",
        lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS,
        lease_max_duration_ms: int = DEFAULT_LEASE_MAX_DURATION_MS,
        max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        retry_base_ms: int = DEFAULT_RETRY_BASE_MS,
        retry_max_ms: int = DEFAULT_RETRY_MAX_MS,
        retention_deliveries_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS,
        retention_changelog_days: int = DEFAULT_RETENTION_CHANGELOG_DAYS,
        retention_live_events_days: int = DEFAULT_RETENTION_LIVE_EVENTS_DAYS,
        idempotency_ttl_hours: int = DEFAULT_IDEMPOTENCY_TTL_HOURS,
        public_base_url: str = "http://127.0.0.1:8195",
        event_bus: Any | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.clock: Clock = clock or SystemClock()
        sync_val = sqlite_synchronous.strip().upper()
        if sync_val not in {"FULL", "NORMAL"}:
            raise ValueError("sqlite_synchronous must be FULL or NORMAL")
        self.sqlite_synchronous = sync_val
        self.lease_ttl_ms = int(lease_ttl_ms)
        self.lease_max_duration_ms = int(lease_max_duration_ms)
        self.max_delivery_attempts = int(max_delivery_attempts)
        self.retry_base_ms = int(retry_base_ms)
        self.retry_max_ms = int(retry_max_ms)
        self.retention_deliveries_days = int(retention_deliveries_days)
        self.retention_changelog_days = int(retention_changelog_days)
        self.retention_live_events_days = int(retention_live_events_days)
        self.idempotency_ttl_hours = int(idempotency_ttl_hours)
        self.public_base_url = public_base_url.rstrip("/")
        self._event_bus = event_bus
        self._bridge_online_fn: Callable[[str], bool] = lambda _cid: False

        self._writer: aiosqlite.Connection | None = None
        self._reader: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    def set_bridge_online_fn(self, fn: Callable[[str], bool]) -> None:
        self._bridge_online_fn = fn

    def set_event_bus(self, bus: Any) -> None:
        self._event_bus = bus

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        logger.info("Opening SQLite WAL database %s (sqlite_version=%s)", self.db_path, sqlite3.sqlite_version)

        writer = await aiosqlite.connect(str(self.db_path), isolation_level=None)
        writer.row_factory = aiosqlite.Row
        await writer.execute("PRAGMA journal_mode=WAL")
        await writer.execute(f"PRAGMA synchronous={self.sqlite_synchronous}")
        await writer.execute("PRAGMA foreign_keys=ON")
        await writer.execute("PRAGMA busy_timeout=5000")
        await writer.execute("PRAGMA wal_autocheckpoint=1000")
        await writer.execute("PRAGMA temp_store=MEMORY")
        self._writer = writer

        async with self._write_lock:
            await writer.executescript(SCHEMA_V1_SQL)

        async with self._transaction() as conn:
            # Safe additive migration for pre-existing DBs missing confirm_generation
            cur_cols = await conn.execute("PRAGMA table_info(deliveries)")
            col_names = {r["name"] for r in await cur_cols.fetchall()}
            if "confirm_generation" not in col_names:
                await conn.execute(
                    "ALTER TABLE deliveries ADD COLUMN confirm_generation INTEGER NOT NULL DEFAULT 0"
                )
            cur = await conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (SCHEMA_VERSION,))
            row = await cur.fetchone()
            if row is None:
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at_ms) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, "schema_v1", self.clock.now_ms()),
                )

        reader = await aiosqlite.connect(str(self.db_path), isolation_level=None)
        reader.row_factory = aiosqlite.Row
        await reader.execute("PRAGMA foreign_keys=ON")
        await reader.execute("PRAGMA busy_timeout=5000")
        await reader.execute("PRAGMA query_only=ON")
        await reader.execute("PRAGMA temp_store=MEMORY")
        self._reader = reader

    async def close(self) -> None:
        reader, self._reader = self._reader, None
        writer, self._writer = self._writer, None
        if reader is not None:
            await reader.close()
        if writer is not None:
            await writer.close()

    def _require_writer(self) -> aiosqlite.Connection:
        if self._writer is None:
            raise RuntimeError("ArtifactDatabase is not open")
        return self._writer

    def _require_reader(self) -> aiosqlite.Connection:
        if self._reader is None:
            raise RuntimeError("ArtifactDatabase is not open")
        return self._reader

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = self._require_writer()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                await conn.execute("COMMIT")
            except BaseException:
                try:
                    await asyncio.shield(conn.execute("ROLLBACK"))
                except Exception:
                    pass
                raise

    def _emit_entries(self, entries: list[ChangeLogEntry], *, wake_scheduler: bool = False) -> None:
        if self._event_bus is None:
            return
        for entry in entries:
            self._event_bus.notify_change(entry)
        if wake_scheduler:
            self._event_bus.notify_scheduler()

    async def _insert_change(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str | None,
        change_type: str,
        payload: dict[str, Any],
        now_ms: int,
    ) -> ChangeLogEntry:
        cur = await conn.execute(
            """
            INSERT INTO change_log (artifact_id, change_type, payload_json, created_at_ms)
            VALUES (?, ?, ?, ?)
            """,
            (artifact_id, change_type, canonical_json_dumps(payload), now_ms),
        )
        seq = int(cur.lastrowid)
        return ChangeLogEntry(
            change_seq=seq,
            artifact_id=artifact_id,
            change_type=change_type,
            payload=payload,
            created_at_ms=now_ms,
        )

    async def _check_idempotency(
        self,
        conn: aiosqlite.Connection,
        operation: str,
        idempotency_key: str | None,
        req_hash: str,
        now_ms: int,
    ) -> dict[str, Any] | None:
        if not idempotency_key:
            return None
        scope_key = f"{operation}:{idempotency_key}"
        cur = await conn.execute(
            "SELECT request_hash, response_json, expires_at_ms FROM idempotency_keys WHERE scope_key = ?",
            (scope_key,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        if int(row["expires_at_ms"]) <= now_ms:
            await conn.execute("DELETE FROM idempotency_keys WHERE scope_key = ?", (scope_key,))
            return None
        if row["request_hash"] != req_hash:
            raise LocalArtifactsError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                f"Idempotency-Key {idempotency_key!r} was already used with a different request payload.",
            )
        return json.loads(row["response_json"])

    async def _store_idempotency(
        self,
        conn: aiosqlite.Connection,
        operation: str,
        idempotency_key: str | None,
        req_hash: str,
        response_data: dict[str, Any],
        now_ms: int,
    ) -> None:
        if not idempotency_key:
            return
        scope_key = f"{operation}:{idempotency_key}"
        expires_at_ms = now_ms + self.idempotency_ttl_hours * 3_600_000
        await conn.execute(
            """
            INSERT INTO idempotency_keys (scope_key, request_hash, response_json, created_at_ms, expires_at_ms)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                request_hash = excluded.request_hash,
                response_json = excluded.response_json,
                created_at_ms = excluded.created_at_ms,
                expires_at_ms = excluded.expires_at_ms
            """,
            (scope_key, req_hash, canonical_json_dumps(response_data), now_ms, expires_at_ms),
        )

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

    async def _supersede_pending_live_deliveries(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        binding_id: str,
        now_ms: int,
        *,
        coalesce_key: str | None = None,
    ) -> list[ChangeLogEntry]:
        """Supersede queued/retry_scheduled debounced live deliveries. Never touches uncertain/in_flight."""
        if coalesce_key is not None:
            cur = await conn.execute(
                """
                SELECT delivery_id, event_id FROM deliveries
                WHERE coalesce_key = ?
                  AND status IN ('queued', 'retry_scheduled')
                """,
                (coalesce_key,),
            )
        else:
            cur = await conn.execute(
                """
                SELECT delivery_id, event_id FROM deliveries
                WHERE artifact_id = ?
                  AND binding_id = ?
                  AND event_type = ?
                  AND status IN ('queued', 'retry_scheduled')
                """,
                (artifact_id, binding_id, EventType.LIVE_STATE_CHANGE.value),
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
        """Persist a durable trailing-edge debounced live delivery inside the active transaction."""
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

        changes = await self._supersede_pending_live_deliveries(
            conn,
            artifact_id,
            binding_id,
            now_ms,
            coalesce_key=coalesce_key,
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

    # ------------------------------------------------------------------
    # ArtifactRepository implementation
    # ------------------------------------------------------------------

    async def publish_artifact(
        self,
        req: PublishArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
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

            artifact_id = generate_id("art")
            binding_id: str | None = None
            origin_client = req.origin_client_id.strip()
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
                        {"state_revision": new_rev, "source": "agent_update"},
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

        self._emit_entries(changes)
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
            payload = {"message": req.message, "status": req.status.value}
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

        self._emit_entries(changes)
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
        conn = self._require_reader()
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

        cursor = await self.current_cursor()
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
        limit: int = 20,
        cursor: str | None = None,
    ) -> ArtifactListResponse:
        conn = self._require_reader()
        clauses: list[str] = []
        params: list[Any] = []
        if lifecycle_status is not None:
            clauses.append("a.lifecycle_status = ?")
            params.append(lifecycle_status.value)
        if workflow_status is not None:
            clauses.append("a.workflow_status = ?")
            params.append(workflow_status.value)
        if harness is not None:
            clauses.append("a.harness = ?")
            params.append(harness.value)
        if session_id is not None:
            clauses.append("sb.current_session_id = ?")
            params.append(session_id)

        decoded = _decode_cursor(cursor)
        if decoded is not None:
            cur_ts, cur_id = decoded
            clauses.append("(a.updated_at_ms < ? OR (a.updated_at_ms = ? AND a.artifact_id < ?))")
            params.extend([cur_ts, cur_ts, cur_id])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bounded_limit = max(1, min(limit, 100))
        params.append(bounded_limit + 1)

        cur = await conn.execute(
            f"""
            SELECT a.*, sb.current_session_id AS session_id
            FROM artifacts a
            LEFT JOIN session_bindings sb ON sb.binding_id = a.binding_id
            {where_sql}
            ORDER BY a.updated_at_ms DESC, a.artifact_id DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cur.fetchall()
        has_more = len(rows) > bounded_limit
        page_rows = rows[:bounded_limit]
        items = [self._row_to_summary(r, public_base_url) for r in page_rows]
        next_cursor = (
            _encode_cursor(items[-1].updated_at_ms, items[-1].artifact_id)
            if has_more and items
            else None
        )
        stream_cursor = await self.current_cursor()
        return ArtifactListResponse(items=items, next_cursor=next_cursor, stream_cursor=stream_cursor)

    async def get_event(self, event_id: str) -> EventRecord:
        conn = self._require_reader()
        cur = await conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,))
        row = await cur.fetchone()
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
    ) -> ArtifactSummary:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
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

        self._emit_entries(changes)
        return summary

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

        self._emit_entries(changes)
        return summary, False

    async def delete_artifact(self, artifact_id: str, *, actor: str = "") -> None:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                "SELECT binding_id FROM artifacts WHERE artifact_id = ?",
                (artifact_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
                )
            binding_id = row["binding_id"]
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
        self._emit_entries(changes)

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
                    {"state_revision": new_rev, "source": "browser", "actor": actor},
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
                    {"state_revision": new_rev, "source": "event", "event_id": event_id},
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

    # ------------------------------------------------------------------
    # ChangeLogRepository implementation
    # ------------------------------------------------------------------

    async def current_cursor(self) -> int:
        conn = self._require_reader()
        cur = await conn.execute("SELECT COALESCE(MAX(change_seq), 0) AS m FROM change_log")
        row = await cur.fetchone()
        return int(row["m"]) if row is not None else 0

    async def read_changes_after(
        self,
        after_seq: int,
        *,
        artifact_id: str | None = None,
        limit: int = 200,
    ) -> tuple[list[ChangeLogEntry], bool]:
        conn = self._require_reader()
        cur_min = await conn.execute("SELECT MIN(change_seq) AS m FROM change_log")
        min_row = await cur_min.fetchone()
        min_seq = min_row["m"] if min_row is not None else None
        cursor_expired = False
        if min_seq is not None and after_seq > 0 and after_seq < int(min_seq) - 1:
            cursor_expired = True

        bounded = max(1, min(limit, 1000))
        if artifact_id is not None:
            cur = await conn.execute(
                """
                SELECT change_seq, artifact_id, change_type, payload_json, created_at_ms
                FROM change_log
                WHERE change_seq > ? AND artifact_id = ?
                ORDER BY change_seq ASC
                LIMIT ?
                """,
                (after_seq, artifact_id, bounded),
            )
        else:
            cur = await conn.execute(
                """
                SELECT change_seq, artifact_id, change_type, payload_json, created_at_ms
                FROM change_log
                WHERE change_seq > ?
                ORDER BY change_seq ASC
                LIMIT ?
                """,
                (after_seq, bounded),
            )
        entries = [
            ChangeLogEntry(
                change_seq=int(r["change_seq"]),
                artifact_id=r["artifact_id"],
                change_type=r["change_type"],
                payload=json.loads(r["payload_json"]),
                created_at_ms=int(r["created_at_ms"]),
            )
            for r in await cur.fetchall()
        ]
        return entries, cursor_expired

    # ------------------------------------------------------------------
    # Scheduler & Bridge outbox methods
    # ------------------------------------------------------------------

    async def count_in_flight_by_client(self, client_id: str) -> int:
        conn = self._require_reader()
        cur = await conn.execute(
            "SELECT COUNT(*) AS c FROM deliveries WHERE target_client_id = ? AND status = 'in_flight'",
            (client_id,),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def claim_next_deliveries(
        self,
        available_credits: dict[str, int],
        *,
        public_base_url: str | None = None,
        client_harnesses: dict[str, set[str]] | None = None,
    ) -> list[DeliveryDispatchFrame]:
        pairs = await self.claim_next_deliveries_with_targets(
            available_credits,
            public_base_url=public_base_url,
            client_harnesses=client_harnesses,
        )
        return [frame for _client_id, frame in pairs]

    async def claim_next_deliveries_with_targets(
        self,
        available_credits: dict[str, int],
        *,
        public_base_url: str | None = None,
        client_harnesses: dict[str, set[str]] | None = None,
    ) -> list[tuple[str, DeliveryDispatchFrame]]:
        """Atomically claim due FIFO-eligible deliveries up to each client's credit budget."""
        credits = {cid: int(cnt) for cid, cnt in available_credits.items() if int(cnt) > 0}
        if not credits:
            return []

        base_url = public_base_url or self.public_base_url
        dispatches: list[tuple[str, DeliveryDispatchFrame]] = []
        changes: list[ChangeLogEntry] = []

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            placeholders = ",".join("?" for _ in credits)
            params: list[Any] = [now_ms, *credits.keys()]

            # Strict per-binding FIFO: no earlier queued/retry_scheduled/in_flight delivery for same binding_id
            cur = await conn.execute(
                f"""
                SELECT d.*,
                       a.title AS artifact_title,
                       a.current_version AS artifact_version,
                       sb.binding_revision,
                       sb.current_session_id,
                       sb.profile AS binding_profile,
                       e.action AS event_action,
                       e.payload_json AS event_payload_json,
                       e.state_snapshot_json AS event_state_json,
                       e.state_revision AS event_state_revision,
                       e.created_at_ms AS event_created_at_ms
                FROM deliveries d
                JOIN artifacts a ON a.artifact_id = d.artifact_id
                JOIN session_bindings sb ON sb.binding_id = d.binding_id
                JOIN events e ON e.event_id = d.event_id
                WHERE d.status IN ('queued', 'retry_scheduled')
                  AND d.next_attempt_at_ms <= ?
                  AND d.target_client_id IN ({placeholders})
                  AND NOT EXISTS (
                      SELECT 1 FROM deliveries d2
                      WHERE d2.binding_id = d.binding_id
                        AND (
                            d2.status = 'in_flight'
                            OR (
                                d2.status IN ('queued', 'retry_scheduled')
                                AND d2.seq < d.seq
                            )
                        )
                  )
                ORDER BY d.seq ASC
                """,
                params,
            )
            candidates = await cur.fetchall()
            claimed_bindings: set[str] = set()

            for row in candidates:
                cid = row["target_client_id"]
                bid = row["binding_id"]
                if credits.get(cid, 0) <= 0 or bid in claimed_bindings:
                    continue
                if client_harnesses is not None:
                    allowed_h = client_harnesses.get(cid)
                    if allowed_h and row["harness"] not in allowed_h:
                        continue

                delivery_id = row["delivery_id"]
                lease_id = generate_id("lse")
                attempt_num = int(row["attempt_count"]) + 1
                lease_expires_at_ms = now_ms + self.lease_ttl_ms
                lease_deadline_at_ms = now_ms + self.lease_max_duration_ms

                upd = await conn.execute(
                    """
                    UPDATE deliveries
                    SET status = 'in_flight',
                        attempt_count = ?,
                        lease_id = ?,
                        leased_at_ms = ?,
                        lease_expires_at_ms = ?,
                        lease_deadline_at_ms = ?,
                        updated_at_ms = ?
                    WHERE delivery_id = ?
                      AND status IN ('queued', 'retry_scheduled')
                    """,
                    (
                        attempt_num,
                        lease_id,
                        now_ms,
                        lease_expires_at_ms,
                        lease_deadline_at_ms,
                        now_ms,
                        delivery_id,
                    ),
                )
                if upd.rowcount != 1:
                    continue

                await conn.execute(
                    """
                    INSERT INTO delivery_attempts (
                        delivery_id, lease_id, attempt_num, client_id,
                        leased_at_ms, lease_expires_at_ms
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (delivery_id, lease_id, attempt_num, cid, now_ms, lease_expires_at_ms),
                )
                await conn.execute(
                    """
                    UPDATE artifacts
                    SET latest_delivery_status = 'in_flight', updated_at_ms = ?
                    WHERE artifact_id = ? AND latest_delivery_id = ?
                    """,
                    (now_ms, row["artifact_id"], delivery_id),
                )
                changes.append(
                    await self._insert_change(
                        conn,
                        row["artifact_id"],
                        SSE_DELIVERY_STATUS,
                        {
                            "delivery_id": delivery_id,
                            "event_id": row["event_id"],
                            "status": DeliveryStatus.IN_FLIGHT.value,
                            "attempt": attempt_num,
                        },
                        now_ms,
                    )
                )

                dispatches.append(
                    (
                        cid,
                        DeliveryDispatchFrame(
                            delivery_id=delivery_id,
                            lease_id=lease_id,
                            attempt=attempt_num,
                            confirm_generation=int(row["confirm_generation"]),
                            lease_expires_at_ms=lease_expires_at_ms,
                            lease_deadline_at_ms=lease_deadline_at_ms,
                            artifact=DispatchArtifactInfo(
                                artifact_id=row["artifact_id"],
                                title=row["artifact_title"],
                                url=_artifact_url(base_url, row["artifact_id"]),
                                version=int(row["artifact_version"]),
                            ),
                            target=DispatchTargetInfo(
                                binding_id=bid,
                                binding_revision=int(row["binding_revision"]),
                                harness=Harness(row["harness"]),
                                session_id=row["current_session_id"],
                                profile=row["binding_profile"],
                                fallback_target=json.loads(row["fallback_target_json"] or "{}"),
                            ),
                            event=DispatchEventInfo(
                                event_id=row["event_id"],
                                seq=int(row["seq"]),
                                event_type=row["event_type"],
                                action=row["event_action"],
                                payload=json.loads(row["event_payload_json"] or "{}"),
                                state_snapshot=json.loads(row["event_state_json"] or "{}"),
                                state_revision=int(row["event_state_revision"]),
                                created_at_ms=int(row["event_created_at_ms"]),
                            ),
                        ),
                    )
                )
                credits[cid] -= 1
                claimed_bindings.add(bid)

        self._emit_entries(changes)
        return dispatches

    async def heartbeat_delivery(
        self,
        delivery_id: str,
        client_id: str,
        lease_id: str,
    ) -> HeartbeatResult:
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                """
                SELECT lease_deadline_at_ms
                FROM deliveries
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (delivery_id, client_id, lease_id, now_ms),
            )
            row = await cur.fetchone()
            if row is None:
                return HeartbeatResult(ok=False, reason="lease_expired_or_conflict")
            deadline = int(row["lease_deadline_at_ms"])
            if now_ms >= deadline:
                return HeartbeatResult(ok=False, reason="lease_deadline_exceeded")
            new_expires = min(now_ms + self.lease_ttl_ms, deadline)
            upd = await conn.execute(
                """
                UPDATE deliveries
                SET lease_expires_at_ms = ?, updated_at_ms = ?
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (new_expires, now_ms, delivery_id, client_id, lease_id, now_ms),
            )
            if upd.rowcount != 1:
                return HeartbeatResult(ok=False, reason="lease_lost")
            await conn.execute(
                "UPDATE delivery_attempts SET lease_expires_at_ms = ? WHERE lease_id = ?",
                (new_expires, lease_id),
            )
            return HeartbeatResult(ok=True, lease_expires_at_ms=new_expires)

    async def _apply_lineage_rotation_in_tx(
        self,
        conn: aiosqlite.Connection,
        binding_id: str,
        resolved_session_id: str | None,
        expected_binding_revision: int | None,
        now_ms: int,
    ) -> tuple[int | None, bool]:
        lineage_conflict = False
        if resolved_session_id and resolved_session_id.strip():
            new_sid = resolved_session_id.strip()
            cur_b = await conn.execute(
                "SELECT current_session_id, binding_revision FROM session_bindings WHERE binding_id = ?",
                (binding_id,),
            )
            brow = await cur_b.fetchone()
            if brow is not None and brow["current_session_id"] != new_sid:
                target_rev = (
                    expected_binding_revision
                    if expected_binding_revision is not None
                    else int(brow["binding_revision"])
                )
                upd_b = await conn.execute(
                    """
                    UPDATE session_bindings
                    SET current_session_id = ?,
                        binding_revision = binding_revision + 1,
                        updated_at_ms = ?
                    WHERE binding_id = ? AND binding_revision = ?
                    """,
                    (new_sid, now_ms, binding_id, target_rev),
                )
                if upd_b.rowcount != 1:
                    lineage_conflict = True

        cur_breq = await conn.execute(
            "SELECT binding_revision FROM session_bindings WHERE binding_id = ?",
            (binding_id,),
        )
        breq_row = await cur_breq.fetchone()
        final_rev = int(breq_row["binding_revision"]) if breq_row is not None else None
        return final_rev, lineage_conflict

    async def ack_delivery(
        self,
        delivery_id: str,
        client_id: str,
        lease_id: str,
        *,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
    ) -> AckDeliveryResult:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()

            # Check existing delivery attempt for idempotent duplicate ACK OR mid-turn agent ACK.
            cur_att = await conn.execute(
                """
                SELECT da.completed_at_ms, da.outcome, d.binding_id, d.status,
                       sb.binding_revision
                FROM delivery_attempts da
                JOIN deliveries d ON d.delivery_id = da.delivery_id
                JOIN session_bindings sb ON sb.binding_id = d.binding_id
                WHERE da.delivery_id = ?
                  AND da.client_id = ?
                  AND da.lease_id = ?
                """,
                (delivery_id, client_id, lease_id),
            )
            att = await cur_att.fetchone()
            if (
                att is not None
                and att["completed_at_ms"] is not None
                and att["outcome"]
                in {
                    WakeOutcome.ACCEPTED.value,
                    WakeOutcome.QUEUED.value,
                    WakeOutcome.RUNNING.value,
                    WakeOutcome.COMPLETED.value,
                    WakeOutcome.INPUT_REQUIRED.value,
                }
            ):
                return AckDeliveryResult(
                    ok=True,
                    deduplicated=True,
                    binding_revision=int(att["binding_revision"]),
                    lineage_conflict=False,
                    status=att["status"],
                )

            # Mid-turn agent ACK/reply may have already marked the delivery 'delivered'
            # and cleared lease_id while the wake CLI subprocess was still running.
            # Preserve session lineage rotation and complete the attempt cleanly.
            if (
                att is not None
                and att["completed_at_ms"] is None
                and att["status"] == DeliveryStatus.DELIVERED.value
            ):
                await conn.execute(
                    """
                    UPDATE delivery_attempts
                    SET completed_at_ms = ?, outcome = ?
                    WHERE lease_id = ?
                    """,
                    (now_ms, outcome.value, lease_id),
                )
                final_rev, lineage_conflict = await self._apply_lineage_rotation_in_tx(
                    conn,
                    att["binding_id"],
                    resolved_session_id,
                    expected_binding_revision,
                    now_ms,
                )
                return AckDeliveryResult(
                    ok=True,
                    deduplicated=False,
                    binding_revision=final_rev,
                    lineage_conflict=lineage_conflict,
                    status=DeliveryStatus.DELIVERED.value,
                )

            cur_d = await conn.execute(
                """
                SELECT artifact_id, event_id, binding_id
                FROM deliveries
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (delivery_id, client_id, lease_id, now_ms),
            )
            drow = await cur_d.fetchone()
            if drow is None:
                return AckDeliveryResult(ok=False, reason="lease_expired_or_conflict")

            new_status = (
                DeliveryStatus.DELIVERED.value
                if outcome == WakeOutcome.COMPLETED
                else DeliveryStatus.ACCEPTED.value
            )
            delivered_at = now_ms if new_status == DeliveryStatus.DELIVERED.value else None

            upd = await conn.execute(
                """
                UPDATE deliveries
                SET status = ?,
                    lease_id = NULL,
                    delivered_at_ms = COALESCE(delivered_at_ms, ?),
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (new_status, delivered_at, now_ms, delivery_id, client_id, lease_id, now_ms),
            )
            if upd.rowcount != 1:
                return AckDeliveryResult(ok=False, reason="lease_lost")

            await conn.execute(
                """
                UPDATE delivery_attempts
                SET completed_at_ms = ?, outcome = ?
                WHERE lease_id = ?
                """,
                (now_ms, outcome.value, lease_id),
            )

            # Never touch lifecycle_status; archived artifacts stay archived on delayed ACK!
            await conn.execute(
                """
                UPDATE artifacts
                SET latest_delivery_status = ?, updated_at_ms = ?
                WHERE artifact_id = ? AND latest_delivery_id = ?
                """,
                (new_status, now_ms, drow["artifact_id"], delivery_id),
            )

            final_rev, lineage_conflict = await self._apply_lineage_rotation_in_tx(
                conn,
                drow["binding_id"],
                resolved_session_id,
                expected_binding_revision,
                now_ms,
            )

            changes.append(
                await self._insert_change(
                    conn,
                    drow["artifact_id"],
                    SSE_DELIVERY_STATUS,
                    {
                        "delivery_id": delivery_id,
                        "event_id": drow["event_id"],
                        "status": new_status,
                        "outcome": outcome.value,
                    },
                    now_ms,
                )
            )

        self._emit_entries(changes, wake_scheduler=True)
        return AckDeliveryResult(
            ok=True,
            deduplicated=False,
            binding_revision=final_rev,
            lineage_conflict=lineage_conflict,
            status=new_status,
        )

    def _compute_backoff_ms(self, attempt_count: int) -> int:
        exp = max(0, attempt_count - 1)
        return min(self.retry_base_ms * (2 ** exp), self.retry_max_ms)

    async def nack_delivery(
        self,
        delivery_id: str,
        client_id: str,
        lease_id: str,
        *,
        retryable: bool = True,
        uncertain: bool = False,
        error: str = "",
    ) -> NackDeliveryResult:
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur_d = await conn.execute(
                """
                SELECT artifact_id, event_id, attempt_count, max_attempts
                FROM deliveries
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (delivery_id, client_id, lease_id, now_ms),
            )
            drow = await cur_d.fetchone()
            if drow is None:
                return NackDeliveryResult(ok=False, reason="lease_expired_or_conflict")

            attempt_count = int(drow["attempt_count"])
            max_attempts = int(drow["max_attempts"])
            next_attempt_at_ms: int | None = None

            if uncertain:
                new_status = DeliveryStatus.UNCERTAIN.value
                att_outcome = WakeOutcome.UNKNOWN.value
            elif retryable and attempt_count < max_attempts:
                new_status = DeliveryStatus.RETRY_SCHEDULED.value
                next_attempt_at_ms = now_ms + self._compute_backoff_ms(attempt_count)
                att_outcome = "retry_scheduled"
            else:
                new_status = DeliveryStatus.DEAD_LETTER.value
                att_outcome = "dead_letter"

            upd = await conn.execute(
                """
                UPDATE deliveries
                SET status = ?,
                    lease_id = NULL,
                    last_error = ?,
                    next_attempt_at_ms = COALESCE(?, next_attempt_at_ms),
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                  AND lease_expires_at_ms > ?
                """,
                (
                    new_status,
                    error[:1000],
                    next_attempt_at_ms,
                    now_ms,
                    delivery_id,
                    client_id,
                    lease_id,
                    now_ms,
                ),
            )
            if upd.rowcount != 1:
                return NackDeliveryResult(ok=False, reason="lease_lost")

            await conn.execute(
                """
                UPDATE delivery_attempts
                SET completed_at_ms = ?, outcome = ?, error = ?
                WHERE lease_id = ?
                """,
                (now_ms, att_outcome, error[:1000], lease_id),
            )
            await conn.execute(
                """
                UPDATE artifacts
                SET latest_delivery_status = ?, updated_at_ms = ?
                WHERE artifact_id = ? AND latest_delivery_id = ?
                """,
                (new_status, now_ms, drow["artifact_id"], delivery_id),
            )
            changes.append(
                await self._insert_change(
                    conn,
                    drow["artifact_id"],
                    SSE_DELIVERY_STATUS,
                    {
                        "delivery_id": delivery_id,
                        "event_id": drow["event_id"],
                        "status": new_status,
                        "next_attempt_at_ms": next_attempt_at_ms,
                        "error": error[:300],
                    },
                    now_ms,
                )
            )

        self._emit_entries(changes, wake_scheduler=True)
        return NackDeliveryResult(
            ok=True,
            status=new_status,
            next_attempt_at_ms=next_attempt_at_ms,
        )

    async def reclaim_expired_leases(self) -> list[str]:
        """Reclaim all in_flight deliveries whose lease has expired."""
        reclaimed: list[str] = []
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                """
                SELECT delivery_id, artifact_id, event_id, lease_id, attempt_count, max_attempts
                FROM deliveries
                WHERE status = 'in_flight' AND lease_expires_at_ms <= ?
                """,
                (now_ms,),
            )
            rows = await cur.fetchall()
            for row in rows:
                did = row["delivery_id"]
                attempt_count = int(row["attempt_count"])
                max_attempts = int(row["max_attempts"])
                if attempt_count < max_attempts:
                    new_status = DeliveryStatus.RETRY_SCHEDULED.value
                    next_attempt = now_ms + self._compute_backoff_ms(attempt_count)
                else:
                    new_status = DeliveryStatus.DEAD_LETTER.value
                    next_attempt = now_ms

                await conn.execute(
                    """
                    UPDATE deliveries
                    SET status = ?,
                        lease_id = NULL,
                        last_error = 'lease_expired',
                        next_attempt_at_ms = ?,
                        updated_at_ms = ?
                    WHERE delivery_id = ? AND status = 'in_flight'
                    """,
                    (new_status, next_attempt, now_ms, did),
                )
                if row["lease_id"]:
                    await conn.execute(
                        """
                        UPDATE delivery_attempts
                        SET completed_at_ms = COALESCE(completed_at_ms, ?),
                            outcome = COALESCE(outcome, 'lease_expired'),
                            error = COALESCE(error, 'lease_expired')
                        WHERE lease_id = ?
                        """,
                        (now_ms, row["lease_id"]),
                    )
                await conn.execute(
                    """
                    UPDATE artifacts
                    SET latest_delivery_status = ?, updated_at_ms = ?
                    WHERE artifact_id = ? AND latest_delivery_id = ?
                    """,
                    (new_status, now_ms, row["artifact_id"], did),
                )
                changes.append(
                    await self._insert_change(
                        conn,
                        row["artifact_id"],
                        SSE_DELIVERY_STATUS,
                        {
                            "delivery_id": did,
                            "event_id": row["event_id"],
                            "status": new_status,
                            "reason": "lease_expired",
                        },
                        now_ms,
                    )
                )
                reclaimed.append(did)

        self._emit_entries(changes)
        return reclaimed

    async def get_delivery(self, delivery_id: str) -> DeliveryRecord:
        conn = self._require_reader()
        cur = await conn.execute("SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,))
        row = await cur.fetchone()
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.DELIVERY_NOT_FOUND, f"Delivery {delivery_id!r} not found."
            )
        return self._row_to_delivery(row)

    async def get_bridge_event_status(self, event_id: str, client_id: str) -> dict[str, Any]:
        """Return reconciliation status for an event strictly scoped to client_id's deliveries."""
        conn = self._require_reader()
        cur = await conn.execute(
            """
            SELECT e.event_id, e.artifact_id, e.acked_by_agent_at_ms, d.delivery_id, d.status
            FROM deliveries d
            JOIN events e ON e.event_id = d.event_id
            WHERE d.event_id = ? AND d.target_client_id = ?
            LIMIT 1
            """,
            (event_id, client_id),
        )
        row = await cur.fetchone()
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.EVENT_NOT_FOUND, f"Event {event_id!r} not found for bridge client."
            )
        return {
            "event_id": row["event_id"],
            "artifact_id": row["artifact_id"],
            "delivery_id": row["delivery_id"],
            "delivery_status": row["status"],
            "acked_by_agent_at_ms": row["acked_by_agent_at_ms"],
        }

    async def get_bridge_delivery_status(self, delivery_id: str, client_id: str) -> dict[str, Any]:
        """Return reconciliation status for a delivery strictly scoped to client_id."""
        conn = self._require_reader()
        cur = await conn.execute(
            """
            SELECT e.event_id, e.artifact_id, e.acked_by_agent_at_ms, d.delivery_id, d.status
            FROM deliveries d
            JOIN events e ON e.event_id = d.event_id
            WHERE d.delivery_id = ? AND d.target_client_id = ?
            LIMIT 1
            """,
            (delivery_id, client_id),
        )
        row = await cur.fetchone()
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.DELIVERY_NOT_FOUND, f"Delivery {delivery_id!r} not found for bridge client."
            )
        return {
            "event_id": row["event_id"],
            "artifact_id": row["artifact_id"],
            "delivery_id": row["delivery_id"],
            "delivery_status": row["status"],
            "acked_by_agent_at_ms": row["acked_by_agent_at_ms"],
        }

    # ------------------------------------------------------------------
    # Bridge client credential management
    # ------------------------------------------------------------------

    async def bootstrap_bridge_clients(self, tokens: dict[str, str]) -> None:
        if not tokens:
            return
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            for client_id, raw_token in tokens.items():
                cid = client_id.strip()
                tok = raw_token.strip()
                if not cid or not tok:
                    continue
                tok_hash = sha256_hex(tok)
                await conn.execute(
                    """
                    INSERT INTO bridge_clients (client_id, token_hash, created_at_ms, revoked_at_ms)
                    VALUES (?, ?, ?, NULL)
                    ON CONFLICT(client_id) DO UPDATE SET
                        token_hash = excluded.token_hash,
                        revoked_at_ms = NULL
                    """,
                    (cid, tok_hash, now_ms),
                )

    async def register_bridge_client(
        self,
        client_id: str,
        token: str | None = None,
    ) -> tuple[str, str]:
        raw_token = token.strip() if token and token.strip() else generate_token(32)
        tok_hash = sha256_hex(raw_token)
        try:
            async with self._transaction() as conn:
                now_ms = self.clock.now_ms()
                await conn.execute(
                    """
                    INSERT INTO bridge_clients (client_id, token_hash, created_at_ms, revoked_at_ms)
                    VALUES (?, ?, ?, NULL)
                    ON CONFLICT(client_id) DO UPDATE SET
                        token_hash = excluded.token_hash,
                        revoked_at_ms = NULL
                    """,
                    (client_id, tok_hash, now_ms),
                )
        except sqlite3.IntegrityError as exc:
            raise LocalArtifactsError(
                ErrorCode.CLIENT_ID_CONFLICT,
                "Bridge token is already assigned to another client_id.",
            ) from exc
        return client_id, raw_token

    async def revoke_bridge_client(self, client_id: str) -> bool:
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                "UPDATE bridge_clients SET revoked_at_ms = ? WHERE client_id = ? AND revoked_at_ms IS NULL",
                (now_ms, client_id),
            )
            return cur.rowcount == 1

    async def authenticate_bridge_token(self, token: str) -> str | None:
        if not token:
            return None
        tok_hash = sha256_hex(token)
        conn = self._require_reader()
        cur = await conn.execute(
            "SELECT client_id, revoked_at_ms FROM bridge_clients WHERE token_hash = ?",
            (tok_hash,),
        )
        row = await cur.fetchone()
        if row is None or row["revoked_at_ms"] is not None:
            return None
        return str(row["client_id"])

    # ------------------------------------------------------------------
    # Retention, checkpoint, and online backup
    # ------------------------------------------------------------------

    async def prune_retention(self) -> dict[str, int]:
        """Prune expired terminal deliveries, change_log entries, superseded live events, and idempotency keys."""
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            dlv_cutoff = now_ms - self.retention_deliveries_days * 86_400_000
            chg_cutoff = now_ms - self.retention_changelog_days * 86_400_000
            live_cutoff = now_ms - self.retention_live_events_days * 86_400_000

            cur_d = await conn.execute(
                """
                DELETE FROM deliveries
                WHERE status IN ('accepted', 'delivered', 'superseded', 'dead_letter')
                  AND updated_at_ms < ?
                """,
                (dlv_cutoff,),
            )
            deleted_deliveries = int(cur_d.rowcount or 0)

            cur_c = await conn.execute(
                "DELETE FROM change_log WHERE created_at_ms < ?",
                (chg_cutoff,),
            )
            deleted_changes = int(cur_c.rowcount or 0)

            cur_e = await conn.execute(
                """
                DELETE FROM events
                WHERE event_type = ?
                  AND superseded_at_ms IS NOT NULL
                  AND superseded_at_ms < ?
                  AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.event_id = events.event_id)
                """,
                (EventType.LIVE_STATE_CHANGE.value, live_cutoff),
            )
            deleted_live_events = int(cur_e.rowcount or 0)

            cur_i = await conn.execute(
                "DELETE FROM idempotency_keys WHERE expires_at_ms <= ?",
                (now_ms,),
            )
            deleted_idempotency = int(cur_i.rowcount or 0)

        return {
            "deliveries": deleted_deliveries,
            "change_log": deleted_changes,
            "live_events": deleted_live_events,
            "idempotency_keys": deleted_idempotency,
        }

    async def checkpoint_if_large(
        self,
        threshold_bytes: int = WAL_CHECKPOINT_THRESHOLD_BYTES,
    ) -> bool:
        wal_path = Path(f"{self.db_path}-wal")
        if not wal_path.exists() or wal_path.stat().st_size <= threshold_bytes:
            return False
        conn = self._require_writer()
        async with self._write_lock:
            await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True

    async def backup_database(self, dest_path: Path | str) -> Path:
        """Perform a consistent online SQLite backup using sqlite3.Connection.backup()."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        src_path = self.db_path

        def _do_backup() -> None:
            with sqlite3.connect(str(src_path)) as src, sqlite3.connect(str(target)) as dst:
                src.backup(dst)

        await asyncio.to_thread(_do_backup)
        return target
