"""Frozen Pydantic v2 wire schemas, DB DTOs, and normalized adapter models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from local_artifacts.core.constants import (
    DEFAULT_DEBOUNCE_MS,
    MAX_DEBOUNCE_MS,
    MIN_DEBOUNCE_MS,
    REPLY_STATUS_VALUES,
    SUPPORTED_LIBRARIES,
    DeliveryStatus,
    EventType,
    Harness,
    LifecycleStatus,
    PushMode,
    WakeOutcome,
    WorkflowStatus,
)
from local_artifacts.core.security import validate_safe_identifier


def _validate_libraries(libs: list[str]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for lib in libs:
        name = lib.strip().lower()
        if name not in SUPPORTED_LIBRARIES:
            raise ValueError(
                f"Unsupported library {lib!r}. Supported: {sorted(SUPPORTED_LIBRARIES)}"
            )
        if name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


class FallbackTarget(BaseModel):
    project_id: str = ""
    cwd: str = ""
    profile: str = "default"
    on_closed: Literal["notify_only", "project_fallback", "new_session_fallback", "exec_fallback"] = (
        "notify_only"
    )

    @field_validator("project_id")
    @classmethod
    def check_project_id(cls, value: str) -> str:
        return validate_safe_identifier(value, field_name="project_id", allow_empty=True)

    @field_validator("profile")
    @classmethod
    def check_profile(cls, value: str) -> str:
        return validate_safe_identifier(value or "default", field_name="profile", allow_empty=False)


class PublishArtifactRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    html: str = Field(min_length=1)
    libraries: list[str] = Field(default_factory=list)
    initial_state: dict[str, Any] = Field(default_factory=dict)
    state_schema_version: int = Field(default=1, ge=1)
    push_mode: PushMode = PushMode.EXPLICIT_SUBMIT
    debounce_ms: int = Field(default=DEFAULT_DEBOUNCE_MS, ge=MIN_DEBOUNCE_MS, le=MAX_DEBOUNCE_MS)
    await_input: bool = True
    harness: Harness = Harness.STANDALONE
    session_id: str = ""
    origin_client_id: str = ""
    fallback_target: FallbackTarget = Field(default_factory=FallbackTarget)
    created_by: str = ""
    reserved_artifact_id: str | None = None

    @field_validator("reserved_artifact_id")
    @classmethod
    def check_reserved_artifact_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = validate_safe_identifier(value, field_name="reserved_artifact_id", allow_empty=True)
        return cleaned or None

    @field_validator("session_id")
    @classmethod
    def check_session_id(cls, value: str) -> str:
        return validate_safe_identifier(value, field_name="session_id", allow_empty=True)

    @field_validator("libraries")
    @classmethod
    def check_libs(cls, value: list[str]) -> list[str]:
        return _validate_libraries(value)

    @model_validator(mode="after")
    def check_binding(self) -> PublishArtifactRequest:
        if self.harness == Harness.STANDALONE:
            self.await_input = False if not self.session_id else self.await_input
        elif self.await_input and not self.session_id.strip():
            raise ValueError(
                f"Interactive artifact for harness={self.harness.value!r} requires a non-empty session_id."
            )
        return self


class UpdateArtifactRequest(BaseModel):
    html: str | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    libraries: list[str] | None = None
    state_patch: dict[str, Any] | None = None
    state_schema_version: int | None = Field(default=None, ge=1)
    expected_version: int | None = Field(default=None, ge=1)
    change_summary: str = Field(default="", max_length=500)
    reply_message: str | None = Field(default=None, max_length=4000)
    push_mode: PushMode | None = None
    debounce_ms: int | None = Field(default=None, ge=MIN_DEBOUNCE_MS, le=MAX_DEBOUNCE_MS)
    await_input: bool | None = None
    ack_event_id: str | None = None

    @field_validator("libraries")
    @classmethod
    def check_libs(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _validate_libraries(value)


class ReplyArtifactRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    status: WorkflowStatus = WorkflowStatus.REPLIED
    ack_event_id: str | None = None
    host_data: dict[str, Any] | None = None

    @field_validator("status")
    @classmethod
    def check_reply_status(cls, value: WorkflowStatus) -> WorkflowStatus:
        if value not in REPLY_STATUS_VALUES:
            raise ValueError("status must be replied, waiting_for_input, or idle")
        return value


class AckEventRequest(BaseModel):
    note: str = Field(default="", max_length=1000)
    status: WorkflowStatus = WorkflowStatus.REPLIED

    @field_validator("status")
    @classmethod
    def check_ack_status(cls, value: WorkflowStatus) -> WorkflowStatus:
        if value not in REPLY_STATUS_VALUES:
            raise ValueError("status must be replied, waiting_for_input, or idle")
        return value


class CloseArtifactRequest(BaseModel):
    reason: str = Field(default="", max_length=500)


class BrowserStatePutRequest(BaseModel):
    expected_revision: int = Field(ge=0)
    artifact_version: int = Field(ge=1)
    mutation_id: str = Field(min_length=1, max_length=128)
    state: dict[str, Any]


class BrowserStatePatchRequest(BaseModel):
    expected_revision: int = Field(ge=0)
    artifact_version: int = Field(ge=1)
    mutation_id: str = Field(min_length=1, max_length=128)
    patch: dict[str, Any]


class BrowserEventCreateRequest(BaseModel):
    event_type: Literal[EventType.USER_SUBMIT, EventType.LIVE_STATE_CHANGE] = EventType.USER_SUBMIT
    action: str = Field(default="submit", max_length=120)
    payload: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any]
    expected_revision: int = Field(ge=0)
    artifact_version: int = Field(ge=1)
    client_event_id: str = Field(min_length=8, max_length=128)


class BrowserRetryDeliveryRequest(BaseModel):
    delivery_id: str = Field(min_length=1, max_length=128)
    confirm_uncertain: bool = False


class BrowserArchiveRequest(BaseModel):
    archived: bool = True


class BridgeHttpAckRequest(BaseModel):
    lease_id: str
    resolved_session_id: str | None = None
    expected_binding_revision: int | None = None
    outcome: WakeOutcome = WakeOutcome.ACCEPTED

    @field_validator("resolved_session_id")
    @classmethod
    def check_resolved_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_safe_identifier(value, field_name="resolved_session_id", allow_empty=True) or None


class BridgeHttpNackRequest(BaseModel):
    lease_id: str
    retryable: bool = True
    error: str = Field(default="", max_length=1000)
    uncertain: bool = False


class BridgeHttpHeartbeatRequest(BaseModel):
    lease_id: str


class RegisterBridgeClientRequest(BaseModel):
    client_id: str = Field(min_length=1, max_length=128)
    token: str | None = None
    agent_token: str | None = None

    @field_validator("client_id")
    @classmethod
    def check_client_id(cls, value: str) -> str:
        return validate_safe_identifier(value, field_name="client_id", allow_empty=False)


class ArtifactSummary(BaseModel):
    artifact_id: str
    url: str
    title: str
    description: str = ""
    lifecycle_status: LifecycleStatus
    workflow_status: WorkflowStatus
    latest_delivery_status: DeliveryStatus | None = None
    display_badge: str
    push_mode: PushMode
    debounce_ms: int
    version: int
    harness: Harness
    session_id: str = ""
    binding_id: str | None = None
    origin_client_id: str = ""
    bridge_online: bool = False
    latest_user_event_seq: int = 0
    latest_handled_event_seq: int = 0
    last_agent_reply: str | None = None
    last_agent_reply_at_ms: int | None = None
    created_at_ms: int
    updated_at_ms: int
    archived_at_ms: int | None = None


class EventRecord(BaseModel):
    seq: int
    event_id: str
    artifact_id: str
    artifact_version: int
    event_type: EventType
    action: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    state_snapshot: dict[str, Any] = Field(default_factory=dict)
    state_revision: int = 0
    client_event_id: str | None = None
    actor: str = ""
    acked_by_agent_at_ms: int | None = None
    agent_ack_note: str | None = None
    created_at_ms: int


class DeliveryRecord(BaseModel):
    delivery_id: str
    event_id: str
    seq: int
    artifact_id: str
    binding_id: str
    target_client_id: str
    harness: Harness
    session_id: str
    fallback_target: FallbackTarget = Field(default_factory=FallbackTarget)
    status: DeliveryStatus
    attempt_count: int = 0
    max_attempts: int = 8
    lease_id: str | None = None
    leased_at_ms: int | None = None
    lease_expires_at_ms: int | None = None
    lease_deadline_at_ms: int | None = None
    next_attempt_at_ms: int
    last_error: str | None = None
    created_at_ms: int
    updated_at_ms: int
    delivered_at_ms: int | None = None


class ArtifactMediaRecord(BaseModel):
    media_id: str
    artifact_id: str
    filename: str
    mime_type: str
    size_bytes: int = Field(ge=1)
    sha256: str
    src: str
    url: str
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None
    created_at_ms: int


class ArtifactMediaListResponse(BaseModel):
    artifact_id: str
    total_bytes: int = 0
    items: list[ArtifactMediaRecord] = Field(default_factory=list)


class ReserveArtifactResponse(BaseModel):
    artifact_id: str
    expires_at_ms: int


class ArtifactFullResponse(BaseModel):
    artifact: ArtifactSummary
    html: str | None = None
    libraries: list[str] = Field(default_factory=list)
    state_schema_version: int = 1
    draft_state: dict[str, Any] = Field(default_factory=dict)
    last_submitted_state: dict[str, Any] = Field(default_factory=dict)
    state_revision: int = 0
    recent_events: list[EventRecord] = Field(default_factory=list)
    latest_delivery: DeliveryRecord | None = None
    versions: list[int] = Field(default_factory=list)
    media: list[ArtifactMediaRecord] = Field(default_factory=list)
    stream_cursor: int = 0


class ArtifactListResponse(BaseModel):
    items: list[ArtifactSummary]
    next_cursor: str | None = None
    stream_cursor: int = 0


class BrowserEventResponse(BaseModel):
    ok: bool = True
    event_id: str
    delivery_id: str | None = None
    state_revision: int
    workflow_status: WorkflowStatus
    latest_delivery_status: DeliveryStatus | None = None
    deduplicated: bool = False


class WakeResult(BaseModel):
    """Normalized harness wake outcome returned by every WakeAdapter."""

    outcome: WakeOutcome
    retryable: bool = False
    accepted: bool = False
    resolved_session_id: str | None = None
    diagnostic_code: str = ""
    harness_version: str = ""
    message: str = ""

    @model_validator(mode="after")
    def check_consistency(self) -> WakeResult:
        if self.outcome in {
            WakeOutcome.ACCEPTED,
            WakeOutcome.QUEUED,
            WakeOutcome.RUNNING,
            WakeOutcome.COMPLETED,
            WakeOutcome.INPUT_REQUIRED,
        }:
            self.accepted = True
            self.retryable = False
        elif self.outcome == WakeOutcome.UNKNOWN or self.outcome == WakeOutcome.REJECTED:
            self.accepted = False
        return self


class ChangeLogEntry(BaseModel):
    change_seq: int
    artifact_id: str | None = None
    change_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at_ms: int


def derive_display_badge(
    lifecycle: LifecycleStatus,
    workflow: WorkflowStatus,
    delivery: DeliveryStatus | None,
) -> str:
    """Compute a single user-facing status badge from the three orthogonal dimensions."""
    if lifecycle == LifecycleStatus.ARCHIVED:
        return "archived"
    if delivery == DeliveryStatus.UNCERTAIN:
        return "delivery_uncertain"
    if delivery == DeliveryStatus.DEAD_LETTER:
        return "delivery_failed"
    if workflow == WorkflowStatus.PENDING_AGENT:
        if delivery == DeliveryStatus.IN_FLIGHT:
            return "waking"
        if delivery == DeliveryStatus.RETRY_SCHEDULED:
            return "retrying"
        if delivery == DeliveryStatus.QUEUED:
            return "queued"
        return "pending_agent"
    if workflow == WorkflowStatus.WAITING_FOR_INPUT:
        return "waiting_for_input"
    if workflow == WorkflowStatus.REPLIED:
        return "replied"
    return "active"
