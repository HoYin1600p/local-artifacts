"""Shared enums, protocol versions, limits, and defaults."""

from __future__ import annotations

from enum import StrEnum

PROTOCOL_VERSION = 1
SDK_VERSION = "1.1.0"
SCHEMA_VERSION = 2

# Network defaults
DEFAULT_SERVER_BIND_HOST = "127.0.0.1"
DEFAULT_SERVER_BIND_PORT = 8195
DEFAULT_BRIDGE_HEALTH_PORT = 8196

# Size and rate limits (bytes / milliseconds / counts)
MAX_HTML_BYTES = 2 * 1024 * 1024          # 2 MiB
MAX_STATE_BYTES = 256 * 1024              # 256 KiB
MAX_PAYLOAD_BYTES = 256 * 1024            # 256 KiB
MAX_INLINE_PROMPT_JSON_BYTES = 2048       # inline JSON excerpt in wake prompt
MAX_WAKE_PROMPT_UTF8_BYTES = 4096         # total wake prompt cap after escaping
MAX_SUBPROCESS_OUTPUT_BYTES = 64 * 1024   # bounded stdout/stderr drain

MIN_DEBOUNCE_MS = 500
MAX_DEBOUNCE_MS = 30_000
DEFAULT_DEBOUNCE_MS = 2_000

DEFAULT_LEASE_TTL_MS = 90_000
DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS = 30_000
DEFAULT_LEASE_MAX_DURATION_MS = 600_000
DEFAULT_MAX_DELIVERY_ATTEMPTS = 8
DEFAULT_MAX_IN_FLIGHT = 8
DEFAULT_RETRY_BASE_MS = 2_000
DEFAULT_RETRY_MAX_MS = 300_000

DEFAULT_SSE_HEARTBEAT_INTERVAL_SEC = 15.0
DEFAULT_CSRF_TTL_SEC = 86_400
DEFAULT_WAKE_RATE_LIMIT_PER_MIN = 30
DEFAULT_LIVE_STATE_WRITE_LIMIT_PER_MIN = 1_200

# Media storage, streaming, quota, and capability token defaults
DEFAULT_MAX_MEDIA_BYTES = 100 * 1024 * 1024               # 100 MiB per file
DEFAULT_MAX_ARTIFACT_MEDIA_BYTES = 250 * 1024 * 1024      # 250 MiB per artifact
DEFAULT_MAX_TOTAL_MEDIA_BYTES = 10 * 1024 * 1024 * 1024   # 10 GiB global
DEFAULT_MAX_ARTIFACT_MEDIA_COUNT = 50
DEFAULT_MEDIA_TOKEN_TTL_SEC = 3_600                       # 1 hour
DEFAULT_MEDIA_TOKEN_BUCKET_SEC = 300                      # 5 min cache-sharing bucket
DEFAULT_RESERVATION_TTL_SEC = 3_600                       # 1 hour unpublished draft TTL
MEDIA_STREAM_CHUNK_BYTES = 64 * 1024                      # 64 KiB O(1) RAM streaming
MEDIA_TMP_GRACE_SEC = 900                                 # 15 min stale .tmp grace
MAX_CONCURRENT_MEDIA_UPLOADS = 4

# Retention defaults
DEFAULT_RETENTION_DELIVERIES_DAYS = 14
DEFAULT_RETENTION_CHANGELOG_DAYS = 7
DEFAULT_RETENTION_LIVE_EVENTS_DAYS = 3
DEFAULT_IDEMPOTENCY_TTL_HOURS = 24


class LifecycleStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class WorkflowStatus(StrEnum):
    IDLE = "idle"
    WAITING_FOR_INPUT = "waiting_for_input"
    PENDING_AGENT = "pending_agent"
    REPLIED = "replied"


class DeliveryStatus(StrEnum):
    QUEUED = "queued"
    IN_FLIGHT = "in_flight"
    RETRY_SCHEDULED = "retry_scheduled"
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    UNCERTAIN = "uncertain"
    SUPERSEDED = "superseded"
    DEAD_LETTER = "dead_letter"


class LedgerState(StrEnum):
    """Bridge local SQLite ledger state (at-least-once + reconciliation)."""

    RECEIVED = "received"
    INVOKING = "invoking"
    ACCEPTED = "accepted"
    COMPLETED = "completed"
    UNKNOWN = "unknown"
    FAILED = "failed"


class WakeOutcome(StrEnum):
    """Normalized harness adapter invocation outcome."""

    REJECTED = "rejected"
    ACCEPTED = "accepted"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    INPUT_REQUIRED = "input_required"
    UNKNOWN = "unknown"


class PushMode(StrEnum):
    EXPLICIT_SUBMIT = "explicit_submit"
    DEBOUNCED_LIVE = "debounced_live"


class Harness(StrEnum):
    ANTIGRAVITY = "antigravity"
    HERMES = "hermes"
    CODEX = "codex"
    STANDALONE = "standalone"


class EventType(StrEnum):
    USER_SUBMIT = "user_submit"
    LIVE_STATE_CHANGE = "live_state_change"
    DRAFT_RESET = "draft_reset"
    AGENT_REPLIED = "agent_replied"
    ARTIFACT_ARCHIVED = "artifact_archived"


class AuthMode(StrEnum):
    TAILSCALE_HEADER = "tailscale_header"
    BEARER_ONLY = "bearer_only"
    NONE = "none"


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN_CSRF = "FORBIDDEN_CSRF"
    FORBIDDEN_USER = "FORBIDDEN_USER"
    ARTIFACT_NOT_FOUND = "ARTIFACT_NOT_FOUND"
    EVENT_NOT_FOUND = "EVENT_NOT_FOUND"
    DELIVERY_NOT_FOUND = "DELIVERY_NOT_FOUND"
    STATE_CONFLICT = "STATE_CONFLICT"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    ARTIFACT_ARCHIVED = "ARTIFACT_ARCHIVED"
    SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"
    CLIENT_ID_CONFLICT = "CLIENT_ID_CONFLICT"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    LEASE_CONFLICT = "LEASE_CONFLICT"
    DELIVERY_UNCERTAIN = "DELIVERY_UNCERTAIN"
    STREAM_CURSOR_EXPIRED = "STREAM_CURSOR_EXPIRED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    MEDIA_NOT_FOUND = "MEDIA_NOT_FOUND"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    MEDIA_QUOTA_EXCEEDED = "MEDIA_QUOTA_EXCEEDED"
    UNSUPPORTED_LIBRARY = "UNSUPPORTED_LIBRARY"
    RATE_LIMITED = "RATE_LIMITED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# Canonical supported vendored library aliases
SUPPORTED_LIBRARIES = frozenset({"chartjs", "marked", "mermaid", "lucide"})

# Canonical media allowlist (strictly raster images, video, audio; never SVG/HTML/JS)
MEDIA_MIME_TO_EXT: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/ogg": "ogg",
}

EXT_TO_MEDIA_MIME: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "mp4": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
}

# Reply status values allowed on reply / ack endpoints (unified enum across REST & MCP)
REPLY_STATUS_VALUES = frozenset(
    {WorkflowStatus.REPLIED, WorkflowStatus.WAITING_FOR_INPUT, WorkflowStatus.IDLE}
)
