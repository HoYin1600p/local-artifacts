"""WebSocket wire protocol frames, SSE event names, and postMessage constants."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from local_artifacts.core.constants import (
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_MAX_IN_FLIGHT,
    PROTOCOL_VERSION,
    Harness,
    WakeOutcome,
)
from local_artifacts.core.security import validate_safe_identifier

# SSE event names emitted by GET /api/v1/browser/stream
SSE_HEARTBEAT = "heartbeat"
SSE_STREAM_RESET = "stream.reset"
SSE_BRIDGE_PRESENCE = "bridge.presence"
SSE_ARTIFACT_PUBLISHED = "artifact.published"
SSE_ARTIFACT_UPDATED = "artifact.updated"
SSE_ARTIFACT_REPLIED = "artifact.replied"
SSE_ARTIFACT_STATUS_CHANGED = "artifact.status_changed"
SSE_ARTIFACT_ARCHIVED = "artifact.archived"
SSE_ARTIFACT_DELETED = "artifact.deleted"
SSE_STATE_CHANGED = "artifact.state_changed"
SSE_MEDIA_CHANGED = "artifact.media_changed"
SSE_DELIVERY_STATUS = "delivery.status"

# Bridge -> Server WS frames
class BridgeHelloFrame(BaseModel):
    type: Literal["bridge.hello"] = "bridge.hello"
    protocol_version: int = PROTOCOL_VERSION
    client_id: str
    harnesses: list[Harness] = Field(default_factory=list)
    max_in_flight: int = Field(default=DEFAULT_MAX_IN_FLIGHT, ge=1, le=64)
    req_id: str = ""


class DeliveryHeartbeatFrame(BaseModel):
    type: Literal["delivery.heartbeat"] = "delivery.heartbeat"
    delivery_id: str
    lease_id: str
    req_id: str = ""


class DeliveryAckFrame(BaseModel):
    type: Literal["delivery.ack"] = "delivery.ack"
    delivery_id: str
    lease_id: str
    resolved_session_id: str | None = None
    expected_binding_revision: int | None = None
    outcome: WakeOutcome = WakeOutcome.ACCEPTED
    req_id: str = ""

    @field_validator("resolved_session_id")
    @classmethod
    def check_resolved_session_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_safe_identifier(value, field_name="resolved_session_id", allow_empty=True) or None


class DeliveryNackFrame(BaseModel):
    type: Literal["delivery.nack"] = "delivery.nack"
    delivery_id: str
    lease_id: str
    retryable: bool = True
    uncertain: bool = False
    error: str = ""
    req_id: str = ""


# Server -> Bridge WS frames
class BridgeWelcomeFrame(BaseModel):
    type: Literal["bridge.welcome"] = "bridge.welcome"
    protocol_version: int = PROTOCOL_VERSION
    client_id: str
    connection_generation: int
    server_time_ms: int
    lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS
    req_id: str = ""


class DispatchArtifactInfo(BaseModel):
    artifact_id: str
    title: str
    url: str
    version: int


class DispatchTargetInfo(BaseModel):
    binding_id: str
    binding_revision: int
    harness: Harness
    session_id: str
    profile: str = "default"
    fallback_target: dict[str, Any] = Field(default_factory=dict)


class DispatchEventInfo(BaseModel):
    event_id: str
    seq: int
    event_type: str
    action: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    state_snapshot: dict[str, Any] = Field(default_factory=dict)
    state_revision: int = 0
    created_at_ms: int


class DeliveryDispatchFrame(BaseModel):
    type: Literal["delivery.dispatch"] = "delivery.dispatch"
    delivery_id: str
    lease_id: str
    attempt: int
    confirm_generation: int = 0
    lease_expires_at_ms: int
    lease_deadline_at_ms: int
    artifact: DispatchArtifactInfo
    target: DispatchTargetInfo
    event: DispatchEventInfo


class DeliveryHeartbeatOkFrame(BaseModel):
    type: Literal["delivery.heartbeat_ok"] = "delivery.heartbeat_ok"
    delivery_id: str
    lease_id: str
    lease_expires_at_ms: int
    req_id: str = ""


class DeliveryAckOkFrame(BaseModel):
    type: Literal["delivery.ack_ok"] = "delivery.ack_ok"
    delivery_id: str
    lease_id: str
    deduplicated: bool = False
    binding_revision: int | None = None
    lineage_conflict: bool = False
    req_id: str = ""


class DeliveryNackOkFrame(BaseModel):
    type: Literal["delivery.nack_ok"] = "delivery.nack_ok"
    delivery_id: str
    lease_id: str
    status: str
    next_attempt_at_ms: int | None = None
    req_id: str = ""


class DeliveryLeaseLostFrame(BaseModel):
    type: Literal["delivery.lease_lost"] = "delivery.lease_lost"
    delivery_id: str
    lease_id: str
    reason: str
    req_id: str = ""


class BridgeErrorFrame(BaseModel):
    type: Literal["bridge.error"] = "bridge.error"
    code: str
    message: str
    req_id: str = ""
