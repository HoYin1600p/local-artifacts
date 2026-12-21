"""SQLite schema definitions, result DTOs, and shared validation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from local_artifacts.core.constants import MAX_HTML_BYTES, ErrorCode
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import canonical_json_dumps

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
    agent_token_hash TEXT,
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

# Executed statement-by-statement inside a transaction for atomic v1 -> v2 upgrade.
SCHEMA_V2_MEDIA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS artifact_media (
        media_id TEXT PRIMARY KEY,
        artifact_id TEXT NOT NULL,
        filename TEXT NOT NULL,
        mime_type TEXT NOT NULL,
        ext TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        width INTEGER,
        height INTEGER,
        duration_ms INTEGER,
        created_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_artifact_media_artifact_created
        ON artifact_media(artifact_id, created_at_ms, media_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS artifact_reservations (
        artifact_id TEXT PRIMARY KEY,
        owner_client_id TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT '',
        created_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_artifact_reservations_expires
        ON artifact_reservations(expires_at_ms)
    """,
)

SCHEMA_V2_MEDIA_SQL = ";\n".join(stmt.strip() for stmt in SCHEMA_V2_MEDIA_STATEMENTS) + ";\n"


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
