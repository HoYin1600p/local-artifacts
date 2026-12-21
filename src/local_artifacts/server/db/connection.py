"""SQLite WAL connection lifecycle, cancel-safe transactions, retention, and backup."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    ErrorCode,
    EventType,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import ChangeLogEntry
from local_artifacts.core.security import canonical_json_dumps
from local_artifacts.server.db.schema import (
    SCHEMA_V1_SQL,
    SCHEMA_V2_MEDIA_STATEMENTS,
    WAL_CHECKPOINT_THRESHOLD_BYTES,
)

logger = logging.getLogger(__name__)


async def _cancel_safe_rollback(conn: aiosqlite.Connection) -> None:
    """Execute ROLLBACK to completion even if repeated CancelledError arrives."""
    task = asyncio.ensure_future(conn.execute("ROLLBACK"))
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep waiting for the rollback thread op to complete before releasing lock.
            continue
        except sqlite3.OperationalError:
            return
        except Exception:
            logger.exception("Unexpected error during SQLite ROLLBACK")
            return
    exc = task.exception()
    if exc is not None:
        if isinstance(exc, sqlite3.OperationalError):
            logger.debug("SQLite ROLLBACK OperationalError (likely no active tx): %s", exc)
        else:
            logger.error("Unexpected error during SQLite ROLLBACK: %r", exc)


class DatabaseConnectionMixin:
    """Manages writer/reader connections, cancel-proof transactions, idempotency, and maintenance."""

    db_path: Path
    clock: Clock
    sqlite_synchronous: str
    idempotency_ttl_hours: int
    retention_deliveries_days: int
    retention_changelog_days: int
    retention_live_events_days: int
    _event_bus: Any | None
    _bridge_online_fn: Callable[[str], bool]
    _writer: aiosqlite.Connection | None
    _reader: aiosqlite.Connection | None
    _write_lock: asyncio.Lock
    _read_lock: asyncio.Lock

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

            # Safe additive migration for per-client scoped agent token hash
            cur_bc = await conn.execute("PRAGMA table_info(bridge_clients)")
            bc_cols = {r["name"] for r in await cur_bc.fetchall()}
            if "agent_token_hash" not in bc_cols:
                await conn.execute("ALTER TABLE bridge_clients ADD COLUMN agent_token_hash TEXT")
            await conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_bridge_clients_agent_token_hash
                ON bridge_clients(agent_token_hash)
                WHERE agent_token_hash IS NOT NULL
                """
            )

            cur_v1 = await conn.execute("SELECT 1 FROM schema_migrations WHERE version = 1")
            if await cur_v1.fetchone() is None:
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at_ms) VALUES (?, ?, ?)",
                    (1, "schema_v1", self.clock.now_ms()),
                )

            cur_v2 = await conn.execute("SELECT 1 FROM schema_migrations WHERE version = 2")
            if await cur_v2.fetchone() is None:
                for stmt in SCHEMA_V2_MEDIA_STATEMENTS:
                    await conn.execute(stmt)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at_ms) VALUES (?, ?, ?)",
                    (2, "schema_v2_media", self.clock.now_ms()),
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

    async def _read_fetchone(
        self,
        sql: str,
        params: tuple[Any, ...] | list[Any] = (),
    ) -> aiosqlite.Row | None:
        async with self._read_lock:
            conn = self._require_reader()
            cur = await conn.execute(sql, params)
            return await cur.fetchone()

    async def _read_fetchall(
        self,
        sql: str,
        params: tuple[Any, ...] | list[Any] = (),
    ) -> list[aiosqlite.Row]:
        async with self._read_lock:
            conn = self._require_reader()
            cur = await conn.execute(sql, params)
            return list(await cur.fetchall())

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = self._require_writer()
        async with self._write_lock:
            if conn.in_transaction:
                logger.warning("Writer connection entered _transaction with active transaction; rolling back.")
                await _cancel_safe_rollback(conn)
            begun = False
            try:
                await conn.execute("BEGIN IMMEDIATE")
                begun = True
                yield conn
                await conn.execute("COMMIT")
                begun = False
            except BaseException:
                if begun or conn.in_transaction:
                    await _cancel_safe_rollback(conn)
                raise

    @asynccontextmanager
    async def _read_transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = self._require_reader()
        async with self._read_lock:
            if conn.in_transaction:
                logger.warning("Reader connection entered _read_transaction with active transaction; rolling back.")
                await _cancel_safe_rollback(conn)
            begun = False
            try:
                await conn.execute("BEGIN DEFERRED")
                begun = True
                yield conn
                await conn.execute("COMMIT")
                begun = False
            except BaseException:
                if begun or conn.in_transaction:
                    await _cancel_safe_rollback(conn)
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

    async def prune_retention(self) -> dict[str, int]:
        """Prune expired terminal deliveries, change_log entries, superseded live events, and idempotency keys."""
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            dlv_cutoff = now_ms - self.retention_deliveries_days * 86_400_000
            chg_cutoff = now_ms - self.retention_changelog_days * 86_400_000
            live_cutoff = now_ms - self.retention_live_events_days * 86_400_000

            # Prune superseded live deliveries on the shorter live-event retention window first
            # so their orphaned events can also be reclaimed below. Exempt latest_delivery_id.
            cur_ld = await conn.execute(
                """
                DELETE FROM deliveries
                WHERE event_type = ?
                  AND status = 'superseded'
                  AND updated_at_ms < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM artifacts a WHERE a.latest_delivery_id = deliveries.delivery_id
                  )
                """,
                (EventType.LIVE_STATE_CHANGE.value, live_cutoff),
            )
            deleted_live_deliveries = int(cur_ld.rowcount or 0)

            cur_d = await conn.execute(
                """
                DELETE FROM deliveries
                WHERE status IN ('accepted', 'delivered', 'superseded', 'dead_letter')
                  AND updated_at_ms < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM artifacts a WHERE a.latest_delivery_id = deliveries.delivery_id
                  )
                """,
                (dlv_cutoff,),
            )
            deleted_deliveries = deleted_live_deliveries + int(cur_d.rowcount or 0)

            # Always preserve the single highest change_log row so current_cursor() never rewinds to 0
            # and stale client cursors expire cleanly.
            cur_c = await conn.execute(
                """
                DELETE FROM change_log
                WHERE created_at_ms < ?
                  AND change_seq < (SELECT COALESCE(MAX(change_seq), 0) FROM change_log)
                """,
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
            cur = await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            row = await cur.fetchone()
        if row is None:
            return False
        busy = int(row[0])
        return busy == 0

    async def backup_database(self, dest_path: Path | str) -> Path:
        """Perform a consistent online SQLite backup using sqlite3.Connection.backup()."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        src_path = self.db_path

        def _do_backup() -> None:
            with (
                contextlib.closing(sqlite3.connect(str(src_path))) as src,
                contextlib.closing(sqlite3.connect(str(target))) as dst,
            ):
                src.backup(dst)

        await asyncio.to_thread(_do_backup)
        return target
