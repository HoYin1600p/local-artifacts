"""Local SQLite WAL dedup, reconciliation ledger, and pending-ACK queue for the bridge."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Any

import aiosqlite
import httpx
from pydantic import BaseModel

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.constants import LedgerState, WakeOutcome
from local_artifacts.core.protocol import DeliveryDispatchFrame

logger = logging.getLogger(__name__)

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
        last_confirm_generation=int(row["last_confirm_generation"]) if "last_confirm_generation" in row.keys() else 0,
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
        now_ms = self._clock.now_ms()
        await conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, applied_at_ms) VALUES (1, ?)",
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
            await conn.execute("BEGIN IMMEDIATE")
            try:
                result = await fn(conn)
                await conn.execute("COMMIT")
            except BaseException:
                try:
                    await asyncio.shield(conn.execute("ROLLBACK"))
                except Exception:
                    pass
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
            assert row is not None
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
                    error = ''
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
                    error = excluded.error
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

    async def remove_pending_ack(self, delivery_id: str) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute("DELETE FROM pending_acks WHERE delivery_id = ?", (delivery_id,))

        await self._run_write(_op)

    async def bump_pending_ack_attempt(self, delivery_id: str) -> None:
        async def _op(conn: aiosqlite.Connection) -> None:
            await conn.execute(
                "UPDATE pending_acks SET attempts = attempts + 1 WHERE delivery_id = ?",
                (delivery_id,),
            )

        await self._run_write(_op)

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

    async def query_event_ack_status(
        self,
        *,
        server_url: str,
        event_id: str,
        agent_token: str = "",
        bridge_token: str = "",
        client_id: str = "",
        http_client: httpx.AsyncClient | None = None,
        timeout_sec: float = 10.0,
    ) -> tuple[bool, dict[str, Any] | None, str]:
        """Reconcile an event using the bridge-scoped endpoint (fallback to agent endpoint only).

        Uses ``GET /api/v1/bridge/events/{event_id}`` with ``bridge_token`` when available so
        bridges never need ``agent_token``. Falls back to ``GET /api/v1/events/{event_id}`` only
        when ``agent_token`` is explicitly configured without a ``bridge_token``.

        Returns ``(acked_by_agent, event_payload, error_message)``.
        """
        if not server_url:
            return False, None, "reconciliation_server_url_missing"

        if bridge_token:
            url = f"{server_url.rstrip('/')}/api/v1/bridge/events/{event_id}"
            headers = {"Authorization": f"Bearer {bridge_token}"}
            if client_id:
                headers["X-Bridge-Client-Id"] = client_id
        elif agent_token:
            url = f"{server_url.rstrip('/')}/api/v1/events/{event_id}"
            headers = {"Authorization": f"Bearer {agent_token}"}
        else:
            return False, None, "reconciliation_token_missing"

        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=timeout_sec)
        try:
            resp = await client.get(url, headers=headers, timeout=timeout_sec)
            if resp.status_code != 200:
                return False, None, f"reconcile_http_{resp.status_code}"
            data = resp.json()
            if not isinstance(data, dict):
                return False, None, "reconcile_invalid_payload"
            acked_at = data.get("acked_by_agent_at_ms")
            return acked_at is not None, data, ""
        except Exception as exc:
            return False, None, f"reconcile_error:{type(exc).__name__}"
        finally:
            if owns_client:
                await client.aclose()
