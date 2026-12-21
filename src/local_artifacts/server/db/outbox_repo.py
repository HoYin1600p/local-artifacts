"""Transactional outbox, change log, fenced leases, and bridge client credentials."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    DeliveryStatus,
    ErrorCode,
    Harness,
    WakeOutcome,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import ChangeLogEntry, DeliveryRecord
from local_artifacts.core.protocol import (
    SSE_DELIVERY_STATUS,
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)
from local_artifacts.core.security import generate_id, generate_token, sha256_hex
from local_artifacts.server.db.schema import (
    AckDeliveryResult,
    HeartbeatResult,
    NackDeliveryResult,
    _artifact_url,
)

# 5a: Static SQL queries with inlined FIFO eligibility predicate across scheduler wakeup and claiming.
# An in_flight delivery blocks FIFO even if its artifact was archived;
# only queued/retry_scheduled blockers require an active artifact.
_NEXT_WAKEUP_ALL_SQL = """
    SELECT MIN(ts) AS next_ts FROM (
        SELECT MIN(d.next_attempt_at_ms) AS ts
        FROM deliveries d
        JOIN artifacts a ON a.artifact_id = d.artifact_id
        WHERE d.status IN ('queued', 'retry_scheduled')
          AND a.lifecycle_status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d2
              JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
              WHERE d2.binding_id = d.binding_id
                AND (
                    d2.status = 'in_flight'
                    OR (
                        a2.lifecycle_status = 'active'
                        AND d2.status IN ('queued', 'retry_scheduled')
                        AND d2.seq < d.seq
                    )
                )
          )
        UNION ALL
        SELECT MIN(d.lease_expires_at_ms) AS ts
        FROM deliveries d
        WHERE d.status = 'in_flight'
          AND d.lease_expires_at_ms IS NOT NULL
    )
"""

_NEXT_WAKEUP_INFLIGHT_SQL = """
    SELECT MIN(d.lease_expires_at_ms) AS next_ts
    FROM deliveries d
    WHERE d.status = 'in_flight'
      AND d.lease_expires_at_ms IS NOT NULL
"""

_NEXT_WAKEUP_FILTERED_SQL = """
    SELECT MIN(ts) AS next_ts FROM (
        SELECT MIN(d.next_attempt_at_ms) AS ts
        FROM deliveries d
        JOIN artifacts a ON a.artifact_id = d.artifact_id
        WHERE d.status IN ('queued', 'retry_scheduled')
          AND a.lifecycle_status = 'active'
          AND EXISTS (
              SELECT 1 FROM json_each(?) AS je
              WHERE d.target_client_id = json_extract(je.value, '$.c')
                AND d.harness = json_extract(je.value, '$.h')
          )
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d2
              JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
              WHERE d2.binding_id = d.binding_id
                AND (
                    d2.status = 'in_flight'
                    OR (
                        a2.lifecycle_status = 'active'
                        AND d2.status IN ('queued', 'retry_scheduled')
                        AND d2.seq < d.seq
                    )
                )
          )
        UNION ALL
        SELECT MIN(d.lease_expires_at_ms) AS ts
        FROM deliveries d
        WHERE d.status = 'in_flight'
          AND d.lease_expires_at_ms IS NOT NULL
    )
"""

_CLAIM_CANDIDATES_SQL = """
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
      AND a.lifecycle_status = 'active'
      AND d.next_attempt_at_ms <= ?
      AND d.target_client_id IN (SELECT value FROM json_each(?))
      AND NOT EXISTS (
          SELECT 1 FROM deliveries d2
          JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
          WHERE d2.binding_id = d.binding_id
            AND (
                d2.status = 'in_flight'
                OR (
                    a2.lifecycle_status = 'active'
                    AND d2.status IN ('queued', 'retry_scheduled')
                    AND d2.seq < d.seq
                )
            )
      )
    ORDER BY d.seq ASC
"""


class OutboxRepoMixin:
    """Implements ChangeLogRepository, fenced delivery leases, and bridge client auth."""

    clock: Clock
    public_base_url: str
    lease_ttl_ms: int
    lease_max_duration_ms: int
    retry_base_ms: int
    retry_max_ms: int

    # ------------------------------------------------------------------
    # ChangeLogRepository implementation
    # ------------------------------------------------------------------

    async def _current_cursor_in_tx(self, conn: aiosqlite.Connection) -> int:
        cur = await conn.execute("SELECT MAX(change_seq) AS m FROM change_log")
        row = await cur.fetchone()
        if row is not None and row["m"] is not None:
            return int(row["m"])
        try:
            cur_seq = await conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'change_log'")
            seq_row = await cur_seq.fetchone()
            return int(seq_row["seq"]) if seq_row is not None and seq_row["seq"] is not None else 0
        except sqlite3.OperationalError:
            return 0

    async def current_cursor(self) -> int:
        async with self._read_lock:
            conn = self._require_reader()
            return await self._current_cursor_in_tx(conn)

    async def read_changes_after(
        self,
        after_seq: int,
        *,
        artifact_id: str | None = None,
        limit: int = 200,
    ) -> tuple[list[ChangeLogEntry], bool]:
        async with self._read_lock:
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
            rows = await cur.fetchall()
        entries = [
            ChangeLogEntry(
                change_seq=int(r["change_seq"]),
                artifact_id=r["artifact_id"],
                change_type=r["change_type"],
                payload=json.loads(r["payload_json"]),
                created_at_ms=int(r["created_at_ms"]),
            )
            for r in rows
        ]
        return entries, cursor_expired

    # ------------------------------------------------------------------
    # Scheduler & Bridge outbox methods
    # ------------------------------------------------------------------

    async def count_in_flight_by_client(self, client_id: str) -> int:
        row = await self._read_fetchone(
            "SELECT COUNT(*) AS c FROM deliveries WHERE target_client_id = ? AND status = 'in_flight'",
            (client_id,),
        )
        return int(row["c"]) if row else 0

    async def next_scheduler_wakeup_ms(
        self,
        eligible_client_harnesses: dict[str, set[str]] | None = None,
    ) -> int | None:
        """Return earliest eligible pending delivery or in-flight lease expiry timestamp (ms), or None.

        When ``eligible_client_harnesses`` is provided, only queued/retry_scheduled rows that
        can actually be claimed by a connected ready client with available credits and a matching
        harness (and are FIFO head on an active artifact) contribute to the wakeup time, while
        in-flight lease expirations are always included so stale leases are reclaimed promptly.
        """
        if eligible_client_harnesses is None:
            row = await self._read_fetchone(_NEXT_WAKEUP_ALL_SQL)
        else:
            pair_rows = [
                {"c": cid, "h": h}
                for cid, harnesses in eligible_client_harnesses.items()
                for h in sorted(harnesses)
            ]
            if not pair_rows:
                row = await self._read_fetchone(_NEXT_WAKEUP_INFLIGHT_SQL)
            else:
                row = await self._read_fetchone(
                    _NEXT_WAKEUP_FILTERED_SQL,
                    (json.dumps(pair_rows),),
                )
        if row is None or row["next_ts"] is None:
            return None
        return int(row["next_ts"])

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
        client_credits = {cid: int(cnt) for cid, cnt in available_credits.items() if int(cnt) > 0}
        if not client_credits:
            return []

        base_url = public_base_url or self.public_base_url
        dispatches: list[tuple[str, DeliveryDispatchFrame]] = []
        changes: list[ChangeLogEntry] = []

        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            # Strict per-binding FIFO and active-artifact guard (M11).
            cur = await conn.execute(
                _CLAIM_CANDIDATES_SQL,
                (now_ms, json.dumps(list(client_credits.keys()))),
            )
            candidates = await cur.fetchall()
            claimed_bindings: set[str] = set()

            for row in candidates:
                cid = row["target_client_id"]
                bid = row["binding_id"]
                if client_credits.get(cid, 0) <= 0 or bid in claimed_bindings:
                    continue
                if client_harnesses is not None and cid in client_harnesses:
                    allowed_h = client_harnesses[cid]
                    # Empty advertised harness list means accept nothing (not everything).
                    if not allowed_h or row["harness"] not in allowed_h:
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
                client_credits[cid] -= 1
                claimed_bindings.add(bid)

        self._emit_entries(changes)
        return dispatches

    async def release_unsent_delivery(
        self,
        delivery_id: str,
        client_id: str,
        lease_id: str,
        *,
        error: str = "bridge_disconnected_during_dispatch",
    ) -> bool:
        """Release an unsent WS claim without burning attempt_count or adding retry backoff."""
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                """
                SELECT artifact_id, event_id, attempt_count
                FROM deliveries
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                """,
                (delivery_id, client_id, lease_id),
            )
            row = await cur.fetchone()
            if row is None:
                return False

            restored_attempts = max(0, int(row["attempt_count"]) - 1)
            upd = await conn.execute(
                """
                UPDATE deliveries
                SET status = 'queued',
                    attempt_count = ?,
                    lease_id = NULL,
                    leased_at_ms = NULL,
                    lease_expires_at_ms = NULL,
                    lease_deadline_at_ms = NULL,
                    next_attempt_at_ms = ?,
                    last_error = ?,
                    updated_at_ms = ?
                WHERE delivery_id = ?
                  AND target_client_id = ?
                  AND status = 'in_flight'
                  AND lease_id = ?
                """,
                (
                    restored_attempts,
                    now_ms,
                    error[:1000],
                    now_ms,
                    delivery_id,
                    client_id,
                    lease_id,
                ),
            )
            if upd.rowcount != 1:
                return False

            await conn.execute(
                """
                UPDATE delivery_attempts
                SET completed_at_ms = ?, outcome = 'released_unsent', error = ?
                WHERE lease_id = ?
                """,
                (now_ms, error[:1000], lease_id),
            )
            await conn.execute(
                """
                UPDATE artifacts
                SET latest_delivery_status = 'queued', updated_at_ms = ?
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
                        "status": DeliveryStatus.QUEUED.value,
                        "reason": error[:300],
                    },
                    now_ms,
                )
            )
        self._emit_entries(changes)
        return True

    async def fail_in_flight_leases_for_client(
        self,
        client_id: str,
        *,
        reason: str = "credential_rotated",
    ) -> list[str]:
        """Fail all active in_flight leases for a client as retryable (or dead_letter if exhausted)."""
        affected: list[str] = []
        changes: list[ChangeLogEntry] = []
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                """
                SELECT delivery_id, artifact_id, event_id, lease_id, attempt_count, max_attempts
                FROM deliveries
                WHERE target_client_id = ? AND status = 'in_flight'
                """,
                (client_id,),
            )
            rows = await cur.fetchall()
            for row in rows:
                did = str(row["delivery_id"])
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
                        last_error = ?,
                        next_attempt_at_ms = ?,
                        updated_at_ms = ?
                    WHERE delivery_id = ? AND status = 'in_flight'
                    """,
                    (new_status, reason[:1000], next_attempt, now_ms, did),
                )
                if row["lease_id"]:
                    await conn.execute(
                        """
                        UPDATE delivery_attempts
                        SET completed_at_ms = COALESCE(completed_at_ms, ?),
                            outcome = COALESCE(outcome, ?),
                            error = COALESCE(error, ?)
                        WHERE lease_id = ?
                        """,
                        (now_ms, reason, reason[:1000], row["lease_id"]),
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
                            "reason": reason,
                        },
                        now_ms,
                    )
                )
                affected.append(did)
        if changes:
            self._emit_entries(changes, wake_scheduler=True)
        return affected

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
        return min(self.retry_base_ms * (2**exp), self.retry_max_ms)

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
        row = await self._read_fetchone("SELECT * FROM deliveries WHERE delivery_id = ?", (delivery_id,))
        if row is None:
            raise LocalArtifactsError(
                ErrorCode.DELIVERY_NOT_FOUND, f"Delivery {delivery_id!r} not found."
            )
        return self._row_to_delivery(row)

    async def get_bridge_event_status(self, event_id: str, client_id: str) -> dict[str, Any]:
        """Return reconciliation status for an event strictly scoped to client_id's deliveries."""
        row = await self._read_fetchone(
            """
            SELECT e.event_id, e.artifact_id, e.acked_by_agent_at_ms, d.delivery_id, d.status
            FROM deliveries d
            JOIN events e ON e.event_id = d.event_id
            WHERE d.event_id = ? AND d.target_client_id = ?
            LIMIT 1
            """,
            (event_id, client_id),
        )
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
        row = await self._read_fetchone(
            """
            SELECT e.event_id, e.artifact_id, e.acked_by_agent_at_ms, d.delivery_id, d.status
            FROM deliveries d
            JOIN events e ON e.event_id = d.event_id
            WHERE d.delivery_id = ? AND d.target_client_id = ?
            LIMIT 1
            """,
            (delivery_id, client_id),
        )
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

    async def bootstrap_bridge_clients(
        self,
        tokens: dict[str, str],
        agent_tokens: dict[str, str] | None = None,
    ) -> None:
        """Seed bridge clients on first startup only (DO NOTHING on conflict so rotations/revocations survive)."""
        all_ids = set(tokens.keys()) | set((agent_tokens or {}).keys())
        if not all_ids:
            return
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            for client_id, raw_token in tokens.items():
                cid = client_id.strip()
                tok = raw_token.strip()
                if not cid or not tok:
                    continue
                tok_hash = sha256_hex(tok)
                raw_agent_tok = ((agent_tokens or {}).get(cid) or "").strip()
                agent_hash = sha256_hex(raw_agent_tok) if raw_agent_tok else None
                await conn.execute(
                    """
                    INSERT INTO bridge_clients (client_id, token_hash, agent_token_hash, created_at_ms, revoked_at_ms)
                    VALUES (?, ?, ?, ?, NULL)
                    ON CONFLICT(client_id) DO NOTHING
                    """,
                    (cid, tok_hash, agent_hash, now_ms),
                )

    async def register_bridge_client(
        self,
        client_id: str,
        token: str | None = None,
        agent_token: str | None = None,
    ) -> tuple[str, str]:
        raw_token = token.strip() if token and token.strip() else generate_token(32)
        tok_hash = sha256_hex(raw_token)
        raw_agent_token = agent_token.strip() if agent_token and agent_token.strip() else None
        agent_tok_hash = sha256_hex(raw_agent_token) if raw_agent_token else None
        try:
            async with self._transaction() as conn:
                now_ms = self.clock.now_ms()
                await conn.execute(
                    """
                    INSERT INTO bridge_clients (client_id, token_hash, agent_token_hash, created_at_ms, revoked_at_ms)
                    VALUES (?, ?, ?, ?, NULL)
                    ON CONFLICT(client_id) DO UPDATE SET
                        token_hash = excluded.token_hash,
                        agent_token_hash = COALESCE(excluded.agent_token_hash, bridge_clients.agent_token_hash),
                        revoked_at_ms = NULL
                    """,
                    (client_id, tok_hash, agent_tok_hash, now_ms),
                )
        except sqlite3.IntegrityError as exc:
            raise LocalArtifactsError(
                ErrorCode.CLIENT_ID_CONFLICT,
                "Bridge token or agent token is already assigned to another client_id.",
            ) from exc
        return client_id, raw_token

    async def revoke_bridge_client(self, client_id: str) -> bool:
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            cur = await conn.execute(
                "UPDATE bridge_clients SET revoked_at_ms = ? WHERE client_id = ? AND revoked_at_ms IS NULL",
                (now_ms, client_id),
            )
            if cur.rowcount == 1:
                return True
            cur_exists = await conn.execute(
                "SELECT 1 FROM bridge_clients WHERE client_id = ?",
                (client_id,),
            )
            if await cur_exists.fetchone() is not None:
                return False
            # 5b: Insert revoked tombstone row so env bootstrap cannot resurrect unknown client_id.
            tombstone_hash = sha256_hex(f"revoked:{client_id}:{generate_token(32)}")
            await conn.execute(
                """
                INSERT INTO bridge_clients (client_id, token_hash, agent_token_hash, created_at_ms, revoked_at_ms)
                VALUES (?, ?, NULL, ?, ?)
                """,
                (client_id, tombstone_hash, now_ms, now_ms),
            )
            return True

    async def is_bridge_client_revoked(self, client_id: str) -> bool:
        """Return True only if a bridge_clients row exists for client_id and is revoked."""
        row = await self._read_fetchone(
            "SELECT revoked_at_ms FROM bridge_clients WHERE client_id = ?",
            (client_id,),
        )
        return row is not None and row["revoked_at_ms"] is not None

    async def authenticate_bridge_token(self, token: str) -> str | None:
        if not token:
            return None
        tok_hash = sha256_hex(token)
        row = await self._read_fetchone(
            "SELECT client_id, revoked_at_ms FROM bridge_clients WHERE token_hash = ?",
            (tok_hash,),
        )
        if row is None or row["revoked_at_ms"] is not None:
            return None
        return str(row["client_id"])

    async def authenticate_client_agent_token(self, token: str) -> str | None:
        if not token:
            return None
        tok_hash = sha256_hex(token)
        row = await self._read_fetchone(
            "SELECT client_id, revoked_at_ms FROM bridge_clients WHERE agent_token_hash = ?",
            (tok_hash,),
        )
        if row is None or row["revoked_at_ms"] is not None:
            return None
        return str(row["client_id"])
