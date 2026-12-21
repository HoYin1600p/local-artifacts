"""Internal Python Protocol interfaces frozen in Phase 0 for parallel work packages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from local_artifacts.core.clock import Clock
from local_artifacts.core.config import BridgePolicy, ServerConfig
from local_artifacts.core.constants import (
    DEFAULT_RESERVATION_TTL_SEC,
    MEDIA_TMP_GRACE_SEC,
    Harness,
    LifecycleStatus,
    WorkflowStatus,
)
from local_artifacts.core.models import (
    ArtifactFullResponse,
    ArtifactListResponse,
    ArtifactMediaListResponse,
    ArtifactMediaRecord,
    ArtifactSummary,
    BrowserEventCreateRequest,
    BrowserEventResponse,
    BrowserRetryDeliveryRequest,
    ChangeLogEntry,
    DeliveryRecord,
    EventRecord,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    ReserveArtifactResponse,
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


@dataclass(frozen=True)
class MediaRow:
    """Internal media DB record including canonical disk extension ``ext``."""

    media_id: str
    artifact_id: str
    filename: str
    mime_type: str
    ext: str
    size_bytes: int
    sha256: str
    width: int | None
    height: int | None
    duration_ms: int | None
    created_at_ms: int

    def to_record(self, public_base_url: str) -> ArtifactMediaRecord:
        src = f"/media/{self.artifact_id}/{self.media_id}"
        return ArtifactMediaRecord(
            media_id=self.media_id,
            artifact_id=self.artifact_id,
            filename=self.filename,
            mime_type=self.mime_type,
            size_bytes=self.size_bytes,
            sha256=self.sha256,
            src=src,
            url=f"{public_base_url.rstrip('/')}{src}",
            width=self.width,
            height=self.height,
            duration_ms=self.duration_ms,
            created_at_ms=self.created_at_ms,
        )


@dataclass(frozen=True)
class StagedMediaFile:
    """Validated media upload staged in a sibling ``.tmp`` file awaiting DB commit."""

    media_id: str
    artifact_id: str
    filename: str
    mime_type: str
    ext: str
    size_bytes: int
    sha256: str
    tmp_path: Path
    final_path: Path
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None


@dataclass(frozen=True)
class MediaPruneStats:
    """Result returned by hourly media maintenance."""

    tmp_removed: int = 0
    orphan_files_removed: int = 0
    orphan_dirs_removed: int = 0
    reservations_removed: int = 0
    deferred_retried: int = 0

    def total(self) -> int:
        return (
            self.tmp_removed
            + self.orphan_files_removed
            + self.orphan_dirs_removed
            + self.reservations_removed
        )


@runtime_checkable
class MediaRepository(Protocol):
    async def reserve_artifact_id(
        self,
        *,
        owner_client_id: str,
        actor: str,
        ttl_sec: int = DEFAULT_RESERVATION_TTL_SEC,
    ) -> ReserveArtifactResponse: ...

    async def delete_reservation(
        self,
        artifact_id: str,
        *,
        scoped_client_id: str | None = None,
    ) -> bool: ...

    async def check_media_target_owner(self, artifact_id: str) -> str: ...

    async def get_media_quota_usage(self, artifact_id: str) -> tuple[int, int, int]:
        """Return ``(artifact_bytes, artifact_count, total_bytes)``."""
        ...

    async def insert_artifact_media(
        self,
        staged: StagedMediaFile,
        *,
        public_base_url: str,
        actor: str,
        scoped_client_id: str | None,
        max_artifact_bytes: int,
        max_artifact_count: int,
        max_total_bytes: int,
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactMediaRecord, bool]: ...

    async def list_artifact_media(
        self,
        artifact_id: str,
        *,
        public_base_url: str,
    ) -> ArtifactMediaListResponse: ...

    async def get_artifact_media_row(
        self,
        artifact_id: str,
        media_id: str,
    ) -> MediaRow | None: ...

    async def delete_artifact_media_with_replay(
        self,
        artifact_id: str,
        media_id: str,
        *,
        actor: str,
        scoped_client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool: ...

    async def prune_media_orphans(
        self,
        *,
        tmp_grace_sec: int = MEDIA_TMP_GRACE_SEC,
        batch_limit: int = 500,
    ) -> MediaPruneStats: ...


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
