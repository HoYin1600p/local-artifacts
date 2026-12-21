"""Shared static-SQL transaction helpers for SQLite repository mixins."""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from local_artifacts.core.constants import (
    DeliveryStatus,
    ErrorCode,
    LifecycleStatus,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError


@dataclass(frozen=True)
class NewEventSpec:
    """Parameters for inserting a single row into the ``events`` table."""

    event_id: str
    artifact_id: str
    artifact_version: int
    event_type: str
    action: str
    payload_json: str
    state_snapshot_json: str
    state_revision: int
    actor: str
    created_at_ms: int
    client_event_id: str | None = None


@dataclass(frozen=True)
class NewDeliverySpec:
    """Parameters for inserting a new queued row into the ``deliveries`` table."""

    delivery_id: str
    event_id: str
    seq: int
    artifact_id: str
    binding_id: str
    target_client_id: str
    harness: str
    session_id: str
    fallback_target_json: str | None
    event_type: str
    coalesce_key: str | None
    max_attempts: int
    next_attempt_at_ms: int
    now_ms: int


async def fetch_artifact_row(
    conn: aiosqlite.Connection,
    artifact_id: str,
    *,
    require_active: bool = False,
) -> aiosqlite.Row:
    """Fetch an artifact row or raise ``ARTIFACT_NOT_FOUND`` / ``ARTIFACT_ARCHIVED``."""
    cur = await conn.execute("SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,))
    art = await cur.fetchone()
    if art is None:
        raise LocalArtifactsError(
            ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id!r} not found."
        )
    if require_active and art["lifecycle_status"] == LifecycleStatus.ARCHIVED.value:
        raise LocalArtifactsError(
            ErrorCode.ARTIFACT_ARCHIVED,
            f"Artifact {artifact_id!r} is archived and read-only.",
        )
    return art


def assert_version_and_revision(
    art_row: aiosqlite.Row,
    current_rev: int,
    *,
    expected_version: int,
    expected_revision: int,
) -> int:
    """Validate artifact version (first) and state revision (second); return current version."""
    current_version = int(art_row["current_version"])
    if expected_version != current_version:
        raise LocalArtifactsError(
            ErrorCode.VERSION_CONFLICT,
            f"Artifact version mismatch: expected {current_version}, got {expected_version}.",
            details={"current_version": current_version, "artifact_version": expected_version},
        )
    if expected_revision != current_rev:
        raise LocalArtifactsError(
            ErrorCode.STATE_CONFLICT,
            f"State revision conflict: expected {current_rev}, got {expected_revision}.",
            details={"current_revision": current_rev, "expected_revision": expected_revision},
        )
    return current_version


async def insert_event_row(conn: aiosqlite.Connection, spec: NewEventSpec) -> int:
    """Insert an event row and return its generated SQLite ``seq`` rowid."""
    cur = await conn.execute(
        """
        INSERT INTO events (
            event_id, artifact_id, artifact_version, event_type, action,
            payload_json, state_snapshot_json, state_revision, client_event_id,
            actor, created_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            spec.event_id,
            spec.artifact_id,
            spec.artifact_version,
            spec.event_type,
            spec.action,
            spec.payload_json,
            spec.state_snapshot_json,
            spec.state_revision,
            spec.client_event_id,
            spec.actor,
            spec.created_at_ms,
        ),
    )
    return int(cur.lastrowid)


async def insert_queued_delivery_row(conn: aiosqlite.Connection, spec: NewDeliverySpec) -> None:
    """Insert a new ``queued`` delivery row with ``attempt_count = 0``."""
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
            spec.delivery_id,
            spec.event_id,
            spec.seq,
            spec.artifact_id,
            spec.binding_id,
            spec.target_client_id,
            spec.harness,
            spec.session_id,
            spec.fallback_target_json,
            spec.event_type,
            spec.coalesce_key,
            spec.max_attempts,
            spec.next_attempt_at_ms,
            spec.now_ms,
            spec.now_ms,
        ),
    )


async def fetch_binding_target(
    conn: aiosqlite.Connection,
    binding_id: str,
) -> aiosqlite.Row | None:
    """Fetch ``(client_id, harness, current_session_id)`` for a session binding."""
    cur = await conn.execute(
        "SELECT client_id, harness, current_session_id FROM session_bindings WHERE binding_id = ?",
        (binding_id,),
    )
    return await cur.fetchone()


async def read_latest_delivery_status(
    conn: aiosqlite.Connection,
    art_row: aiosqlite.Row,
) -> str | None:
    """Read authoritative delivery status for ``art_row['latest_delivery_id']`` if present."""
    latest_dlv_status = art_row["latest_delivery_status"]
    latest_dlv_id = art_row["latest_delivery_id"]
    if latest_dlv_id:
        cur = await conn.execute(
            "SELECT status FROM deliveries WHERE delivery_id = ?",
            (latest_dlv_id,),
        )
        drow = await cur.fetchone()
        if drow is not None:
            return str(drow["status"])
    return str(latest_dlv_status) if latest_dlv_status is not None else None


async def update_latest_artifact_delivery(
    conn: aiosqlite.Connection,
    artifact_id: str,
    delivery_id: str,
    status: str,
    now_ms: int,
) -> None:
    """Update ``artifacts.latest_delivery_status`` when ``delivery_id`` is still the latest."""
    await conn.execute(
        """
        UPDATE artifacts
        SET latest_delivery_status = ?, updated_at_ms = ?
        WHERE artifact_id = ? AND latest_delivery_id = ?
        """,
        (status, now_ms, artifact_id, delivery_id),
    )


async def sync_superseded_workflow_in_tx(
    conn: aiosqlite.Connection,
    art_row: aiosqlite.Row,
    now_ms: int,
) -> str | None:
    """Sync artifact workflow status if its latest delivery became ``superseded``.

    Returns the new ``workflow_status`` string when updated, or ``None`` if unchanged.
    """
    latest_dlv_id = art_row["latest_delivery_id"]
    if not latest_dlv_id:
        return None
    cur = await conn.execute(
        "SELECT status FROM deliveries WHERE delivery_id = ?",
        (latest_dlv_id,),
    )
    drow = await cur.fetchone()
    if drow is None or str(drow["status"]) != DeliveryStatus.SUPERSEDED.value:
        return None
    prev_wf = str(art_row["workflow_status"])
    if prev_wf == WorkflowStatus.PENDING_AGENT.value:
        new_wf = (
            WorkflowStatus.WAITING_FOR_INPUT.value
            if bool(art_row["await_input"])
            else WorkflowStatus.IDLE.value
        )
    else:
        new_wf = prev_wf
    await conn.execute(
        """
        UPDATE artifacts
        SET latest_delivery_status = 'superseded',
            workflow_status = ?,
            updated_at_ms = ?
        WHERE artifact_id = ?
        """,
        (new_wf, now_ms, art_row["artifact_id"]),
    )
    return new_wf
