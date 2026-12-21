"""Bridge client credential management and scoped delivery reconciliation queries."""

from __future__ import annotations

import sqlite3
from typing import Any

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import ErrorCode
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import DeliveryRecord
from local_artifacts.core.security import generate_token, sha256_hex


class BridgeClientsMixin:
    """Implements bridge client auth/registration and delivery status reconciliation."""

    clock: Clock
    _read_fetchone: Any
    _transaction: Any
    _row_to_delivery: Any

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
