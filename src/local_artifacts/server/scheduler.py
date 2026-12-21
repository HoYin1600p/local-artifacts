"""Background delivery scheduler, lease reaper, retention pruner, and WAL checkpointer."""

from __future__ import annotations

import asyncio
import logging

from local_artifacts.core.clock import Clock
from local_artifacts.server.db import WAL_CHECKPOINT_THRESHOLD_BYTES, ArtifactDatabase
from local_artifacts.server.pubsub import InMemoryEventBus
from local_artifacts.server.routes_bridge import LiveBridgeRegistry

logger = logging.getLogger(__name__)

DEFAULT_PRUNE_INTERVAL_MS = 3_600_000  # 1 hour


class DeliveryScheduler:
    """Reconciles expired leases, debounced live timers, retries, dispatch, and retention."""

    def __init__(
        self,
        *,
        db: ArtifactDatabase,
        registry: LiveBridgeRegistry,
        event_bus: InMemoryEventBus,
        clock: Clock,
        tick_interval_sec: float = 1.0,
        prune_interval_ms: int = DEFAULT_PRUNE_INTERVAL_MS,
        wal_checkpoint_threshold_bytes: int = WAL_CHECKPOINT_THRESHOLD_BYTES,
    ) -> None:
        self.db = db
        self.registry = registry
        self.event_bus = event_bus
        self.clock = clock
        self.tick_interval_sec = max(0.05, float(tick_interval_sec))
        self.prune_interval_ms = int(prune_interval_ms)
        self.wal_checkpoint_threshold_bytes = int(wal_checkpoint_threshold_bytes)

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_prune_ms: int = self.clock.now_ms()

    async def tick_once(self) -> dict[str, int]:
        """Run one full reconciliation & dispatch cycle (deterministic and testable)."""
        reclaimed = await self.db.reclaim_expired_leases()

        available_credits: dict[str, int] = {}
        for client_id in self.registry.connected_clients():
            max_inflight = self.registry.max_in_flight(client_id)
            if max_inflight <= 0:
                continue
            current_in_flight = await self.db.count_in_flight_by_client(client_id)
            avail = max(0, max_inflight - current_in_flight)
            if avail > 0:
                available_credits[client_id] = avail

        dispatched_count = 0
        send_failed_count = 0
        if available_credits:
            client_harnesses = {
                cid: self.registry.harnesses(cid) for cid in available_credits
            }
            claimed = await self.db.claim_next_deliveries_with_targets(
                available_credits,
                client_harnesses=client_harnesses,
            )
            for client_id, frame in claimed:
                sent = await self.registry.dispatch_frame(frame, client_id)
                if sent:
                    dispatched_count += 1
                else:
                    send_failed_count += 1
                    await self.db.nack_delivery(
                        frame.delivery_id,
                        client_id,
                        frame.lease_id,
                        retryable=True,
                        error="bridge_disconnected_during_dispatch",
                    )

        pruned = 0
        now_ms = self.clock.now_ms()
        if now_ms - self._last_prune_ms >= self.prune_interval_ms:
            counts = await self.db.prune_retention()
            pruned = sum(counts.values())
            await self.db.checkpoint_if_large(self.wal_checkpoint_threshold_bytes)
            self._last_prune_ms = now_ms

        return {
            "reclaimed": len(reclaimed),
            "dispatched": dispatched_count,
            "send_failed": send_failed_count,
            "pruned": pruned,
        }

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler tick failed")
            if self._stop_event.is_set():
                break
            await self.event_bus.wait_scheduler(self.tick_interval_sec)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop(), name="local-artifacts-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        self.event_bus.notify_scheduler()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
