"""Internal Python Protocol interfaces frozen in Phase 0 for parallel work packages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from local_artifacts.core.clock import Clock
from local_artifacts.core.config import BridgePolicy, ServerConfig
from local_artifacts.core.constants import (
    Harness,
    LifecycleStatus,
    WorkflowStatus,
)
from local_artifacts.core.models import (
    ArtifactFullResponse,
    ArtifactListResponse,
    ArtifactSummary,
    BrowserEventCreateRequest,
    BrowserEventResponse,
    BrowserRetryDeliveryRequest,
    ChangeLogEntry,
    DeliveryRecord,
    EventRecord,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
    WakeResult,
)
from local_artifacts.core.protocol import DeliveryDispatchFrame


@runtime_checkable
class ArtifactRepository(Protocol):
    async def publish_artifact(
        self,
        req: PublishArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]: ...

    async def update_artifact(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]: ...

    async def reply_to_artifact(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest,
        *,
        public_base_url: str,
        actor: str = "agent",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]: ...

    async def get_artifact(
        self,
        artifact_id: str,
        *,
        public_base_url: str,
        include_html: bool = False,
        version: int | None = None,
        include_events: bool = True,
        events_limit: int = 20,
    ) -> ArtifactFullResponse: ...

    async def list_artifacts(
        self,
        *,
        public_base_url: str,
        lifecycle_status: LifecycleStatus | None = None,
        workflow_status: WorkflowStatus | None = None,
        harness: Harness | None = None,
        session_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> ArtifactListResponse: ...

    async def get_event(self, event_id: str) -> EventRecord: ...

    async def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: WorkflowStatus = WorkflowStatus.REPLIED,
        artifact_id: str | None = None,
        actor: str = "agent",
    ) -> ArtifactSummary: ...

    async def archive_artifact(
        self,
        artifact_id: str,
        *,
        archived: bool,
        public_base_url: str,
        actor: str = "",
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactSummary, bool]: ...

    async def delete_artifact(self, artifact_id: str, *, actor: str = "") -> None: ...

    async def replace_draft_state(
        self,
        artifact_id: str,
        *,
        state: dict[str, Any],
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        actor: str = "",
    ) -> dict[str, Any]: ...

    async def patch_draft_state(
        self,
        artifact_id: str,
        *,
        patch: dict[str, Any],
        expected_revision: int,
        artifact_version: int,
        mutation_id: str,
        actor: str = "",
    ) -> dict[str, Any]: ...

    async def reset_draft_state(
        self,
        artifact_id: str,
        *,
        hard: bool = False,
        actor: str = "",
    ) -> dict[str, Any]: ...

    async def submit_browser_event(
        self,
        artifact_id: str,
        req: BrowserEventCreateRequest,
        *,
        actor: str = "",
    ) -> BrowserEventResponse: ...

    async def retry_delivery(
        self,
        artifact_id: str,
        req: BrowserRetryDeliveryRequest,
        *,
        actor: str = "",
    ) -> DeliveryRecord: ...


@runtime_checkable
class ChangeLogRepository(Protocol):
    async def current_cursor(self) -> int: ...

    async def read_changes_after(
        self,
        after_seq: int,
        *,
        artifact_id: str | None = None,
        limit: int = 200,
    ) -> tuple[list[ChangeLogEntry], bool]:
        """Return ``(entries, cursor_expired)``."""
        ...


@runtime_checkable
class BridgeRegistry(Protocol):
    def is_client_online(self, client_id: str) -> bool: ...

    def connected_clients(self) -> list[str]: ...


@runtime_checkable
class EventBus(Protocol):
    def notify_change(self, entry: ChangeLogEntry) -> None: ...

    def notify_scheduler(self) -> None: ...

    def subscribe(self, artifact_id: str | None = None) -> AsyncIterator[ChangeLogEntry]: ...


@dataclass
class BrowserDeps:
    """Dependency bundle passed from server ``app.py`` (WP-1) to ``create_browser_router`` (WP-2)."""

    config: ServerConfig
    clock: Clock
    repo: ArtifactRepository
    changelog: ChangeLogRepository
    bridges: BridgeRegistry
    pubsub: Any  # exposes subscribe_queue() / unsubscribe_queue() + notify methods
    rate_limiter: Any = None


@runtime_checkable
class WakeAdapter(Protocol):
    """Harness-specific wake adapter implemented inside WP-3."""

    harness: Harness

    def probe_binary(self) -> str | None: ...

    def version(self) -> str: ...

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult: ...
