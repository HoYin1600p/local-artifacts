"""Local SQLite WAL dedup, reconciliation ledger, and pending-ACK queue for the bridge."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
from pydantic import BaseModel

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.constants import DEFAULT_RETENTION_DELIVERIES_DAYS, LedgerState, WakeOutcome
from local_artifacts.core.protocol import DeliveryDispatchFrame

logger = logging.getLogger(__name__)

_MS_PER_DAY = 86_400_000
_TERMINAL_LEDGER_STATES = (
    LedgerState.ACCEPTED.value,
    LedgerState.COMPLETED.value,
    LedgerState.FAILED.value,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries_ledger (
    delivery_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    binding_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    last_confirm_generation INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL CHECK (
        state IN ('received', 'invoking', 'accepted', 'completed', 'unknown', 'failed')
    ),
    outcome TEXT,
    resolved_session_id TEXT,
    expected_binding_revision INTEGER,
    last_error TEXT,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_deliveries_ledger_state
    ON deliveries_ledger(state, updated_at_ms);
CREATE INDEX IF NOT EXISTS idx_deliveries_ledger_event
    ON deliveries_ledger(event_id);

CREATE TABLE IF NOT EXISTS pending_acks (
    delivery_id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('ack', 'nack')),
    outcome TEXT,
    resolved_session_id TEXT,
    expected_binding_revision INTEGER,
    retryable INTEGER NOT NULL DEFAULT 0,
    uncertain INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS session_inbox (
    event_id TEXT PRIMARY KEY,
    delivery_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    artifact_title TEXT NOT NULL DEFAULT '',
    artifact_url TEXT NOT NULL DEFAULT '',
    artifact_version INTEGER NOT NULL DEFAULT 1,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    event_type TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT '',
    prompt_text TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    injected_at_ms INTEGER,
    inject_source TEXT,
    acked_at_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_session_inbox_pending
    ON session_inbox(harness, session_id, injected_at_ms, acked_at_ms, created_at_ms);
"""


class LedgerEntry(BaseModel):
    """Persisted state for a single dispatched delivery on the bridge client."""

    delivery_id: str
    event_id: str
    artifact_id: str
    binding_id: str
    lease_id: str
    attempt: int = 1
    last_confirm_generation: int = 0
    state: LedgerState
    outcome: WakeOutcome | None = None
    resolved_session_id: str | None = None
    expected_binding_revision: int | None = None
    last_error: str | None = None
    created_at_ms: int
    updated_at_ms: int


class PendingAckEntry(BaseModel):
    """Durable pending ACK or NACK waiting to be flushed over WS or HTTP."""

    delivery_id: str
    lease_id: str
    kind: str  # "ack" | "nack"
    outcome: WakeOutcome | None = None
    resolved_session_id: str | None = None
    expected_binding_revision: int | None = None
    retryable: bool = False
    uncertain: bool = False
    error: str = ""
    created_at_ms: int
    attempts: int = 0


def _row_to_ledger(row: aiosqlite.Row) -> LedgerEntry:
    outcome_val = row["outcome"]
    return LedgerEntry(
        delivery_id=row["delivery_id"],
        event_id=row["event_id"],
        artifact_id=row["artifact_id"],
        binding_id=row["binding_id"],
        lease_id=row["lease_id"],
        attempt=row["attempt"],
        last_confirm_generation=(
            int(row["last_confirm_generation"])
            if "last_confirm_generation" in row.keys()  # noqa: SIM118
            else 0
        ),
        state=LedgerState(row["state"]),
        outcome=WakeOutcome(outcome_val) if outcome_val else None,
        resolved_session_id=row["resolved_session_id"],
        expected_binding_revision=row["expected_binding_revision"],
        last_error=row["last_error"],
        created_at_ms=row["created_at_ms"],
        updated_at_ms=row["updated_at_ms"],
    )


def _row_to_pending(row: aiosqlite.Row) -> PendingAckEntry:
    outcome_val = row["outcome"]
    return PendingAckEntry(
        delivery_id=row["delivery_id"],
        lease_id=row["lease_id"],
        kind=row["kind"],
        outcome=WakeOutcome(outcome_val) if outcome_val else None,
        resolved_session_id=row["resolved_session_id"],
        expected_binding_revision=row["expected_binding_revision"],
        retryable=bool(row["retryable"]),
        uncertain=bool(row["uncertain"]),
        error=row["error"] or "",
        created_at_ms=row["created_at_ms"],
        attempts=row["attempts"],
    )


async def _rollback_cancel_safe(conn: aiosqlite.Connection) -> None:
    """Await ROLLBACK in a cancellation-proof loop before releasing ``_write_lock``."""
    task = asyncio.create_task(conn.execute("ROLLBACK"))
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except sqlite3.OperationalError:
            return
        except sqlite3.Error:
            logger.exception("Unexpected SQLite error during ROLLBACK")
            return
    # Drain any terminal exception without letting CancelledError propagate
    try:
        task.result()
    except sqlite3.OperationalError:
        return
    except sqlite3.Error:
        logger.exception("Unexpected SQLite error during ROLLBACK")


class BridgeStateStore:
    """SQLite WAL state store (`bridge_state.db`, `synchronous=FULL`) for the bridge."""

    def __init__(self, db_path: Path, *, clock: Clock | None = None) -> None:
        self.db_path = Path(db_path)
        self._clock: Clock = clock or SystemClock()
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def open(self) -> None:
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.db_path), isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=FULL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA wal_autocheckpoint=1000")
        await conn.execute("PRAGMA temp_store=MEMORY")
        await conn.executescript(_SCHEMA_SQL)
        # Safe additive migration for existing bridge_state.db files
        async with conn.execute("PRAGMA table_info(deliveries_ledger)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "last_confirm_generation" not in cols:
            await conn.execute(
                "ALTER TABLE deliveries_ledger ADD COLUMN last_confirm_generation INTEGER NOT NULL DEFAULT 0"
            )
        async with conn.execute("PRAGMA table_info(session_inbox)") as cur:
            inbox_cols = {row["name"] for row in await cur.fetchall()}
        if "inject_source" not in inbox_cols:
            await conn.execute("ALTER TABLE session_inbox ADD COLUMN inject_source TEXT")
            await conn.execute(
                """
                UPDATE session_inbox
                SET inject_source = 'hook'
                WHERE injected_at_ms IS NOT NULL
                  AND acked_at_ms IS NULL
                  AND inject_source IS NULL
                """
            )
        now_ms = self._clock.now_ms()
        await conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at_ms) VALUES (1, ?)",
            (now_ms,),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at_ms) VALUES (2, ?)",
            (now_ms,),
        )
        await conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at_ms) VALUES (3, ?)",
            (now_ms,),
        )
        self._conn = conn
        logger.debug("Opened bridge state store (sqlite %s)", sqlite3.sqlite_version)

    async def close(self) -> None:
        async with self._write_lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("BridgeStateStore is not open")
        return self._conn

    async def _run_write(self, fn: Any) -> Any:
        async with self._write_lock:
            conn = self._require_conn()
            if conn.in_transaction:
                logger.warning("BridgeStateStore found lingering transaction on entry; rolling back")
                await _rollback_cancel_safe(conn)
            try:
                await conn.execute("BEGIN IMMEDIATE")
                result = await fn(conn)
                await conn.execute("COMMIT")
            except BaseException:
                await _rollback_cancel_safe(conn)
                raise
            return result

    async def get_delivery(self, delivery_id: str) -> LedgerEntry | None:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE delivery_id = ?",
                (delivery_id,),
            ) as cur:
                row = await cur.fetchone()
        return _row_to_ledger(row) if row is not None else None

    async def record_received(self, frame: DeliveryDispatchFrame) -> LedgerEntry:
        """Persist `received` on first sight; preserve existing terminal/invoking state on replay."""
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> LedgerEntry:
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE delivery_id = ?",
                (frame.delivery_id,),
            ) as cur:
                existing = await cur.fetchone()
            if existing is not None:
                return _row_to_ledger(existing)

            await conn.execute(
                """
                INSERT INTO deliveries_ledger (
                    delivery_id, event_id, artifact_id, binding_id, lease_id, attempt,
                    state, created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    frame.delivery_id,
                    frame.event.event_id,
                    frame.artifact.artifact_id,
                    frame.target.binding_id,
                    frame.lease_id,
                    frame.attempt,
                    LedgerState.RECEIVED.value,
                    now_ms,
                    now_ms,
                ),
            )
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE delivery_id = ?",
                (frame.delivery_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise RuntimeError(f"Inserted delivery missing from ledger: {frame.delivery_id}")
            return _row_to_ledger(row)

        return await self._run_write(_op)

    async def mark_invoking(
        self,
        delivery_id: str,
        *,
        lease_id: str,
        attempt: int,
        confirm_generation: int | None = None,
    ) -> LedgerEntry:
        """Persist `invoking` BEFORE spawning any child subprocess."""
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> LedgerEntry:
            if confirm_generation is None:
                await conn.execute(
                    """
                    UPDATE deliveries_ledger
                    SET state = ?, lease_id = ?, attempt = ?, last_error = NULL, updated_at_ms = ?
                    WHERE delivery_id = ?
                    """,
                    (LedgerState.INVOKING.value, lease_id, attempt, now_ms, delivery_id),
                )
            else:
                await conn.execute(
                    """
                    UPDATE deliveries_ledger
                    SET state = ?, lease_id = ?, attempt = ?,
                        last_confirm_generation = MAX(last_confirm_generation, ?),
                        last_error = NULL, updated_at_ms = ?
                    WHERE delivery_id = ?
                    """,
                    (
                        LedgerState.INVOKING.value,
                        lease_id,
                        attempt,
                        int(confirm_generation),
                        now_ms,
                        delivery_id,
                    ),
                )
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE delivery_id = ?",
                (delivery_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise KeyError(f"Delivery not found in ledger: {delivery_id}")
            return _row_to_ledger(row)

        return await self._run_write(_op)

    async def mark_accepted(
        self,
        delivery_id: str,
        *,
        lease_id: str | None = None,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> LedgerEntry:
        return await self._update_state(
            delivery_id,
            LedgerState.ACCEPTED,
            lease_id=lease_id,
            outcome=outcome,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
            last_error=None,
        )

    async def mark_completed(
        self,
        delivery_id: str,
        *,
        lease_id: str | None = None,
        outcome: WakeOutcome | None = None,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> LedgerEntry:
        return await self._update_state(
            delivery_id,
            LedgerState.COMPLETED,
            lease_id=lease_id,
            outcome=outcome,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
            last_error=None,
        )

    async def mark_unknown(
        self,
        delivery_id: str,
        *,
        lease_id: str | None = None,
        error: str = "",
    ) -> LedgerEntry:
        return await self._update_state(
            delivery_id,
            LedgerState.UNKNOWN,
            lease_id=lease_id,
            outcome=WakeOutcome.UNKNOWN,
            last_error=error[:1000] if error else None,
        )

    async def mark_failed(
        self,
        delivery_id: str,
        *,
        lease_id: str | None = None,
        error: str = "",
    ) -> LedgerEntry:
        return await self._update_state(
            delivery_id,
            LedgerState.FAILED,
            lease_id=lease_id,
            outcome=WakeOutcome.REJECTED,
            last_error=error[:1000] if error else None,
        )

    async def _update_state(
        self,
        delivery_id: str,
        state: LedgerState,
        *,
        lease_id: str | None = None,
        outcome: WakeOutcome | None = None,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
        last_error: str | None = None,
    ) -> LedgerEntry:
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> LedgerEntry:
            await conn.execute(
                """
                UPDATE deliveries_ledger
                SET state = ?,
                    lease_id = COALESCE(?, lease_id),
                    outcome = COALESCE(?, outcome),
                    resolved_session_id = COALESCE(?, resolved_session_id),
                    expected_binding_revision = COALESCE(?, expected_binding_revision),
                    last_error = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                """,
                (
                    state.value,
                    lease_id,
                    outcome.value if outcome is not None else None,
                    resolved_session_id,
                    expected_binding_revision,
                    last_error,
                    now_ms,
                    delivery_id,
                ),
            )
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE delivery_id = ?",
                (delivery_id,),
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                raise KeyError(f"Delivery not found in ledger: {delivery_id}")
            return _row_to_ledger(row)

        return await self._run_write(_op)

    async def enqueue_pending_ack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> None:
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO pending_acks (
                    delivery_id, lease_id, kind, outcome, resolved_session_id,
                    expected_binding_revision, retryable, uncertain, error, created_at_ms, attempts
                ) VALUES (?, ?, 'ack', ?, ?, ?, 0, 0, '', ?, 0)
                ON CONFLICT(delivery_id) DO UPDATE SET
                    lease_id = excluded.lease_id,
                    kind = 'ack',
                    outcome = excluded.outcome,
                    resolved_session_id = excluded.resolved_session_id,
                    expected_binding_revision = excluded.expected_binding_revision,
                    retryable = 0,
                    uncertain = 0,
                    error = '',
                    created_at_ms = excluded.created_at_ms,
                    attempts = 0
                """,
                (
                    delivery_id,
                    lease_id,
                    outcome.value,
                    resolved_session_id,
                    expected_binding_revision,
                    now_ms,
                ),
            )

        await self._run_write(_op)

    async def enqueue_pending_nack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        retryable: bool = False,
        uncertain: bool = False,
        error: str = "",
    ) -> None:
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                INSERT INTO pending_acks (
                    delivery_id, lease_id, kind, outcome, resolved_session_id,
                    expected_binding_revision, retryable, uncertain, error, created_at_ms, attempts
                ) VALUES (?, ?, 'nack', NULL, NULL, NULL, ?, ?, ?, ?, 0)
                ON CONFLICT(delivery_id) DO UPDATE SET
                    lease_id = excluded.lease_id,
                    kind = 'nack',
                    outcome = NULL,
                    resolved_session_id = NULL,
                    expected_binding_revision = NULL,
                    retryable = excluded.retryable,
                    uncertain = excluded.uncertain,
                    error = excluded.error,
                    created_at_ms = excluded.created_at_ms,
                    attempts = 0
                """,
                (
                    delivery_id,
                    lease_id,
                    int(retryable),
                    int(uncertain),
                    error[:1000],
                    now_ms,
                ),
            )

        await self._run_write(_op)

    async def list_pending_acks(self) -> list[PendingAckEntry]:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute("SELECT * FROM pending_acks ORDER BY created_at_ms ASC") as cur:
                rows = await cur.fetchall()
        return [_row_to_pending(r) for r in rows]

    async def remove_pending_ack(self, delivery_id: str, lease_id: str) -> bool:
        """Delete a pending ACK/NACK ONLY if both ``delivery_id`` and ``lease_id`` match."""

        async def _op(conn: aiosqlite.Connection) -> bool:
            cur = await conn.execute(
                "DELETE FROM pending_acks WHERE delivery_id = ? AND lease_id = ?",
                (delivery_id, lease_id),
            )
            return (cur.rowcount or 0) > 0

        return bool(await self._run_write(_op))

    async def bump_pending_ack_attempt(self, delivery_id: str, lease_id: str) -> int:
        """Increment retry attempts for the matching ``(delivery_id, lease_id)`` row."""

        async def _op(conn: aiosqlite.Connection) -> int:
            await conn.execute(
                "UPDATE pending_acks SET attempts = attempts + 1 WHERE delivery_id = ? AND lease_id = ?",
                (delivery_id, lease_id),
            )
            async with conn.execute(
                "SELECT attempts FROM pending_acks WHERE delivery_id = ? AND lease_id = ?",
                (delivery_id, lease_id),
            ) as cur:
                row = await cur.fetchone()
            return int(row[0]) if row is not None else 0

        return int(await self._run_write(_op))

    async def prune_ledger(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS,
    ) -> int:
        """Delete terminal ledger entries (accepted/completed/failed) older than retention window."""
        cutoff_ms = self._clock.now_ms() - (max(1, retention_days) * _MS_PER_DAY)

        async def _op(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                """
                DELETE FROM deliveries_ledger
                WHERE state IN (?, ?, ?) AND updated_at_ms < ?
                """,
                (*_TERMINAL_LEDGER_STATES, cutoff_ms),
            )
            return int(cur.rowcount or 0)

        return int(await self._run_write(_op))

    async def list_unknown_entries(self, *, limit: int = 50) -> list[LedgerEntry]:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE state = ? ORDER BY updated_at_ms ASC LIMIT ?",
                (LedgerState.UNKNOWN.value, max(1, limit)),
            ) as cur:
                rows = await cur.fetchall()
        return [_row_to_ledger(r) for r in rows]

    async def list_uncertain(self) -> list[LedgerEntry]:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM deliveries_ledger WHERE state IN (?, ?) ORDER BY updated_at_ms ASC",
                (LedgerState.INVOKING.value, LedgerState.UNKNOWN.value),
            ) as cur:
                rows = await cur.fetchall()
        return [_row_to_ledger(r) for r in rows]

    async def count_pending_acks(self) -> int:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute("SELECT COUNT(*) FROM pending_acks") as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def count_uncertain(self) -> int:
        async with self._write_lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT COUNT(*) FROM deliveries_ledger WHERE state = ?",
                (LedgerState.UNKNOWN.value,),
            ) as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def upsert_inbox_event(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        *,
        delivered_directly: bool = False,
    ) -> tuple[int | None, int | None, str | None, int | None]:
        """Persist a dispatched event in local ``session_inbox`` for hook pickup or dedup.

        Returns ``(prev_injected_at_ms, prev_acked_at_ms, prev_inject_source,
        tentative_injected_at_ms)`` where ``tentative_injected_at_ms`` is the timestamp written
        by this call (or ``None`` if an existing timestamp/ack was preserved or not direct).
        """
        now_ms = self._clock.now_ms()
        initial_injected = now_ms if delivered_directly else None
        initial_source = "direct" if delivered_directly else None
        mark_direct = 1 if delivered_directly else 0

        async def _op(
            conn: aiosqlite.Connection,
        ) -> tuple[int | None, int | None, str | None, int | None]:
            async with conn.execute(
                "SELECT injected_at_ms, acked_at_ms, inject_source FROM session_inbox WHERE event_id = ?",
                (frame.event.event_id,),
            ) as cur:
                existing = await cur.fetchone()
            prev_injected: int | None = existing["injected_at_ms"] if existing is not None else None
            prev_acked: int | None = existing["acked_at_ms"] if existing is not None else None
            prev_source: str | None = existing["inject_source"] if existing is not None else None
            tentative = (
                now_ms
                if (delivered_directly and prev_injected is None and prev_acked is None)
                else None
            )
            await conn.execute(
                """
                INSERT INTO session_inbox (
                    event_id, delivery_id, artifact_id, artifact_title, artifact_url,
                    artifact_version, harness, session_id, event_type, action,
                    prompt_text, created_at_ms, injected_at_ms, inject_source, acked_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(event_id) DO UPDATE SET
                    delivery_id = excluded.delivery_id,
                    artifact_title = excluded.artifact_title,
                    artifact_url = excluded.artifact_url,
                    artifact_version = excluded.artifact_version,
                    harness = excluded.harness,
                    session_id = excluded.session_id,
                    event_type = excluded.event_type,
                    action = excluded.action,
                    prompt_text = excluded.prompt_text,
                    injected_at_ms = CASE
                        WHEN ? THEN COALESCE(session_inbox.injected_at_ms, ?)
                        ELSE session_inbox.injected_at_ms
                    END,
                    inject_source = CASE
                        WHEN ? AND session_inbox.injected_at_ms IS NULL THEN 'direct'
                        ELSE session_inbox.inject_source
                    END
                WHERE session_inbox.acked_at_ms IS NULL
                """,
                (
                    frame.event.event_id,
                    frame.delivery_id,
                    frame.artifact.artifact_id,
                    frame.artifact.title,
                    frame.artifact.url,
                    int(frame.artifact.version),
                    frame.target.harness.value,
                    frame.target.session_id,
                    frame.event.event_type,
                    frame.event.action,
                    prompt_text,
                    int(frame.event.created_at_ms or now_ms),
                    initial_injected,
                    initial_source,
                    mark_direct,
                    now_ms,
                    mark_direct,
                ),
            )
            return prev_injected, prev_acked, prev_source, tentative

        result: tuple[int | None, int | None, str | None, int | None] = await self._run_write(_op)
        return result

    async def set_inbox_pending(
        self,
        event_id: str,
        *,
        expected_injected_at_ms: int | None = None,
    ) -> None:
        """Clear ``injected_at_ms`` and ``inject_source`` for an unacked event for hook pickup."""

        async def _op(conn: aiosqlite.Connection) -> None:
            if expected_injected_at_ms is None:
                await conn.execute(
                    """
                    UPDATE session_inbox
                    SET injected_at_ms = NULL,
                        inject_source = NULL
                    WHERE event_id = ? AND acked_at_ms IS NULL
                    """,
                    (event_id,),
                )
            else:
                await conn.execute(
                    """
                    UPDATE session_inbox
                    SET injected_at_ms = NULL,
                        inject_source = NULL
                    WHERE event_id = ? AND acked_at_ms IS NULL AND injected_at_ms = ?
                    """,
                    (event_id, int(expected_injected_at_ms)),
                )

        await self._run_write(_op)

    async def mark_inbox_acked(self, event_id: str) -> None:
        """Mark a local inbox event acknowledged so hooks never inject it later."""
        now_ms = self._clock.now_ms()

        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                """
                UPDATE session_inbox
                SET acked_at_ms = ?,
                    injected_at_ms = COALESCE(injected_at_ms, ?)
                WHERE event_id = ?
                """,
                (now_ms, now_ms, event_id),
            )

        await self._run_write(_op)

    async def prune_inbox(
        self,
        *,
        retention_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS,
    ) -> int:
        """Delete old consumed inbox rows and very old unacked rows (> max(retention_days, 90)d)."""
        now_ms = self._clock.now_ms()
        consumed_cutoff = now_ms - (max(1, retention_days) * _MS_PER_DAY)
        unacked_cutoff = now_ms - (max(retention_days, 90) * _MS_PER_DAY)

        async def _op(conn: aiosqlite.Connection) -> int:
            cur = await conn.execute(
                """
                DELETE FROM session_inbox
                WHERE ((acked_at_ms IS NOT NULL OR injected_at_ms IS NOT NULL) AND created_at_ms < ?)
                   OR created_at_ms < ?
                """,
                (consumed_cutoff, unacked_cutoff),
            )
            return int(cur.rowcount or 0)

        return int(await self._run_write(_op))
