"""In-memory pub/sub EventBus for zero-gap SSE fanout and scheduler wakeups."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from local_artifacts.core.models import ChangeLogEntry
from local_artifacts.core.protocol import SSE_STREAM_RESET


class InMemoryEventBus:
    """Broadcasts committed ChangeLogEntry events to SSE queues and wakes the scheduler."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue[ChangeLogEntry], str | None] = {}
        self._overflowed: set[asyncio.Queue[ChangeLogEntry]] = set()
        self._scheduler_event = asyncio.Event()
        self._scheduler_loop: asyncio.AbstractEventLoop | None = None

    def _get_scheduler_event(self) -> asyncio.Event:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self._scheduler_event
        if self._scheduler_loop is not loop:
            self._scheduler_event = asyncio.Event()
            self._scheduler_loop = loop
        return self._scheduler_event

    def subscribe_queue(
        self,
        artifact_id: str | None = None,
        *,
        maxsize: int = 1024,
    ) -> asyncio.Queue[ChangeLogEntry]:
        q: asyncio.Queue[ChangeLogEntry] = asyncio.Queue(maxsize=maxsize)
        self._subscribers[q] = artifact_id
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[ChangeLogEntry]) -> None:
        self._subscribers.pop(q, None)
        self._overflowed.discard(q)

    def pop_overflowed(self, q: asyncio.Queue[ChangeLogEntry]) -> bool:
        """Return True (and clear flag + drain queue) if this subscriber queue overflowed."""
        if q in self._overflowed:
            self._overflowed.discard(q)
            while True:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
            return True
        return False

    def notify_change(self, entry: ChangeLogEntry) -> None:
        for q, filter_artifact_id in list(self._subscribers.items()):
            # Broadcast global/ephemeral events (artifact_id is None, e.g. bridge.presence)
            # to ALL subscribers including artifact-filtered viewers.
            if (
                entry.artifact_id is not None
                and filter_artifact_id is not None
                and entry.artifact_id != filter_artifact_id
            ):
                continue
            try:
                q.put_nowait(entry)
            except asyncio.QueueFull:
                # Signal overflow with a stream.reset sentinel so SSE consumers resync
                # instead of silently losing committed events.
                self._overflowed.add(q)
                while q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                sentinel = ChangeLogEntry(
                    change_seq=0,
                    artifact_id=filter_artifact_id,
                    change_type=SSE_STREAM_RESET,
                    payload={"reason": "subscriber_overflow"},
                    created_at_ms=entry.created_at_ms,
                )
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(sentinel)

    def notify_scheduler(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._scheduler_event.set()
            return
        if self._scheduler_loop is loop:
            self._scheduler_event.set()
        elif self._scheduler_loop is not None and not self._scheduler_loop.is_closed():
            self._scheduler_loop.call_soon_threadsafe(self._scheduler_event.set)
        else:
            self._scheduler_event = asyncio.Event()
            self._scheduler_loop = loop
            self._scheduler_event.set()

    async def wait_scheduler(self, timeout_sec: float) -> bool:
        event = self._get_scheduler_event()
        if event.is_set():
            event.clear()
            return True
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_sec)
        except TimeoutError:
            return False
        event.clear()
        return True

    async def subscribe(self, artifact_id: str | None = None) -> AsyncIterator[ChangeLogEntry]:
        q = self.subscribe_queue(artifact_id=artifact_id)
        try:
            while True:
                entry = await q.get()
                yield entry
        finally:
            self.unsubscribe_queue(q)
