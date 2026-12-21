"""SQLite WAL repository package for local-artifacts server."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.constants import (
    DEFAULT_IDEMPOTENCY_TTL_HOURS,
    DEFAULT_LEASE_MAX_DURATION_MS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_MAX_DELIVERY_ATTEMPTS,
    DEFAULT_RETENTION_CHANGELOG_DAYS,
    DEFAULT_RETENTION_DELIVERIES_DAYS,
    DEFAULT_RETENTION_LIVE_EVENTS_DAYS,
    DEFAULT_RETRY_BASE_MS,
    DEFAULT_RETRY_MAX_MS,
)
from local_artifacts.server.db.artifacts_repo import ArtifactsRepoMixin
from local_artifacts.server.db.browser_state_repo import BrowserStateRepoMixin
from local_artifacts.server.db.connection import DatabaseConnectionMixin
from local_artifacts.server.db.media_repo import MediaRepoMixin
from local_artifacts.server.db.outbox_repo import OutboxRepoMixin
from local_artifacts.server.db.schema import (
    SCHEMA_V1_SQL,
    SCHEMA_V2_MEDIA_SQL,
    VENDOR_MANIFEST_VERSION,
    WAL_CHECKPOINT_THRESHOLD_BYTES,
    AckDeliveryResult,
    HeartbeatResult,
    NackDeliveryResult,
)
from local_artifacts.server.media_store import MediaLifecycleCoordinator


class ArtifactDatabase(
    DatabaseConnectionMixin,
    ArtifactsRepoMixin,
    BrowserStateRepoMixin,
    MediaRepoMixin,
    OutboxRepoMixin,
):
    """SQLite WAL database implementing ArtifactRepository, MediaRepository, ChangeLogRepository, and outbox ops."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Clock | None = None,
        sqlite_synchronous: str = "FULL",
        lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS,
        lease_max_duration_ms: int = DEFAULT_LEASE_MAX_DURATION_MS,
        max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
        retry_base_ms: int = DEFAULT_RETRY_BASE_MS,
        retry_max_ms: int = DEFAULT_RETRY_MAX_MS,
        retention_deliveries_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS,
        retention_changelog_days: int = DEFAULT_RETENTION_CHANGELOG_DAYS,
        retention_live_events_days: int = DEFAULT_RETENTION_LIVE_EVENTS_DAYS,
        idempotency_ttl_hours: int = DEFAULT_IDEMPOTENCY_TTL_HOURS,
        public_base_url: str = "http://127.0.0.1:8195",
        event_bus: Any | None = None,
        media_coordinator: MediaLifecycleCoordinator | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.media_dir = self.db_path.parent / "media"
        self.coordinator: MediaLifecycleCoordinator = (
            media_coordinator
            if media_coordinator is not None
            else MediaLifecycleCoordinator(self.media_dir)
        )
        if self.coordinator._media_dir is None:
            self.coordinator._media_dir = self.media_dir
        self.clock: Clock = clock or SystemClock()
        sync_val = sqlite_synchronous.strip().upper()
        if sync_val not in {"FULL", "NORMAL"}:
            raise ValueError("sqlite_synchronous must be FULL or NORMAL")
        self.sqlite_synchronous = sync_val
        self.lease_ttl_ms = int(lease_ttl_ms)
        self.lease_max_duration_ms = int(lease_max_duration_ms)
        self.max_delivery_attempts = int(max_delivery_attempts)
        self.retry_base_ms = int(retry_base_ms)
        self.retry_max_ms = int(retry_max_ms)
        self.retention_deliveries_days = int(retention_deliveries_days)
        self.retention_changelog_days = int(retention_changelog_days)
        self.retention_live_events_days = int(retention_live_events_days)
        self.idempotency_ttl_hours = int(idempotency_ttl_hours)
        self.public_base_url = public_base_url.rstrip("/")
        self._event_bus = event_bus
        self._bridge_online_fn: Callable[[str], bool] = lambda _cid: False

        self._writer: aiosqlite.Connection | None = None
        self._reader: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()


__all__ = [
    "AckDeliveryResult",
    "ArtifactDatabase",
    "HeartbeatResult",
    "NackDeliveryResult",
    "SCHEMA_V1_SQL",
    "SCHEMA_V2_MEDIA_SQL",
    "VENDOR_MANIFEST_VERSION",
    "WAL_CHECKPOINT_THRESHOLD_BYTES",
]
