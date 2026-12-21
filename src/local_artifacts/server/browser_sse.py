"""Zero-gap Server-Sent Events stream route for browser clients."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from local_artifacts.core.constants import ErrorCode
from local_artifacts.core.contracts import BrowserDeps
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import ChangeLogEntry
from local_artifacts.core.protocol import (
    SSE_BRIDGE_PRESENCE,
    SSE_HEARTBEAT,
    SSE_STREAM_RESET,
)
from local_artifacts.server.auth import authenticate_browser_request

_SSE_CATCHUP_PAGE_SIZE = 200
_SSE_CATCHUP_MAX_ENTRIES = 5_000
_MAX_SSE_STREAMS_PER_SUBJECT = 20


def _format_sse(event_name: str, data: dict[str, Any], *, event_id: int | None = None) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    lines.append(f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


def _parse_last_event_id(request: Request) -> int:
    raw = (request.headers.get("last-event-id") or "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _subscribe_pubsub(pubsub: Any, artifact_id: str | None) -> asyncio.Queue[ChangeLogEntry]:
    try:
        return pubsub.subscribe_queue(artifact_id=artifact_id)
    except TypeError:
        return pubsub.subscribe_queue()


def _format_presence_payload(
    *,
    bridges: Any,
    stream_cursor: int,
    entry_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    connected_clients = list(bridges.connected_clients())
    out: dict[str, Any] = {
        "online": len(connected_clients) > 0,
        "connected_clients": connected_clients,
        "stream_cursor": stream_cursor,
    }
    if isinstance(entry_payload, dict):
        client_id = entry_payload.get("client_id")
        if client_id is not None:
            out["client_id"] = str(client_id)
        if "online" in entry_payload:
            out["online"] = bool(entry_payload["online"])
    return out


def _drain_reset_sentinels(queue: asyncio.Queue[ChangeLogEntry]) -> None:
    """Discard queued stream.reset sentinels after pop_overflowed already triggered a reset."""
    kept: list[ChangeLogEntry] = []
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if item.change_type != SSE_STREAM_RESET:
            kept.append(item)
    for item in kept:
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            break


def create_browser_sse_router(
    deps: BrowserDeps,
    *,
    max_streams_per_subject: int = _MAX_SSE_STREAMS_PER_SUBJECT,
) -> APIRouter:
    """Create the zero-gap browser SSE stream router with per-subject concurrency caps."""
    router = APIRouter()
    config = deps.config
    active_streams: dict[str, int] = {}

    @router.get("/api/v1/browser/stream")
    async def browser_sse_stream(
        request: Request,
        after: int = Query(default=0, ge=0),
        artifact_id: str | None = Query(default=None),
    ) -> StreamingResponse:
        subject = authenticate_browser_request(request, config, clock=deps.clock)
        current_count = active_streams.get(subject, 0)
        if current_count >= max_streams_per_subject:
            raise LocalArtifactsError(
                ErrorCode.RATE_LIMITED,
                f"Too many concurrent SSE streams (limit {max_streams_per_subject}).",
            )
        active_streams[subject] = current_count + 1
        effective_after = max(after, _parse_last_event_id(request))
        heartbeat_interval = max(0.05, float(config.sse_heartbeat_interval_sec))

        async def event_generator():
            # CRITICAL zero-gap ordering: subscribe BEFORE querying catch-up changelog.
            queue = _subscribe_pubsub(deps.pubsub, artifact_id)
            pop_overflowed = getattr(deps.pubsub, "pop_overflowed", None)
            last_seq = effective_after
            try:
                current_cursor = await deps.changelog.current_cursor()
                catchup_cursor = effective_after
                catchup_entries: list[ChangeLogEntry] = []
                cursor_expired = False
                truncated = False

                while True:
                    batch, expired = await deps.changelog.read_changes_after(
                        catchup_cursor,
                        artifact_id=artifact_id,
                        limit=_SSE_CATCHUP_PAGE_SIZE,
                    )
                    if expired:
                        cursor_expired = True
                        break
                    if not batch:
                        break
                    catchup_entries.extend(batch)
                    catchup_cursor = batch[-1].change_seq
                    if len(batch) < _SSE_CATCHUP_PAGE_SIZE:
                        break
                    if len(catchup_entries) >= _SSE_CATCHUP_MAX_ENTRIES:
                        truncated = True
                        break

                yield _format_sse(
                    SSE_BRIDGE_PRESENCE,
                    _format_presence_payload(bridges=deps.bridges, stream_cursor=current_cursor),
                )

                if cursor_expired or truncated:
                    last_seq = max(current_cursor, catchup_cursor)
                    yield _format_sse(
                        SSE_STREAM_RESET,
                        {
                            "reason": "cursor_expired" if cursor_expired else "catchup_truncated",
                            "requested_after": effective_after,
                            "stream_cursor": last_seq,
                        },
                        event_id=last_seq,
                    )
                else:
                    for entry in catchup_entries:
                        if entry.change_seq <= last_seq:
                            continue
                        if artifact_id and entry.artifact_id and entry.artifact_id != artifact_id:
                            continue
                        last_seq = entry.change_seq
                        yield _format_sse(
                            entry.change_type,
                            entry.model_dump(mode="json"),
                            event_id=entry.change_seq,
                        )

                last_heartbeat_at = time.monotonic()
                while True:
                    if await request.is_disconnected():
                        break
                    if callable(pop_overflowed) and pop_overflowed(queue):
                        _drain_reset_sentinels(queue)
                        current_cursor = await deps.changelog.current_cursor()
                        last_seq = max(last_seq, current_cursor)
                        yield _format_sse(
                            SSE_STREAM_RESET,
                            {"reason": "queue_overflow", "stream_cursor": last_seq},
                            event_id=last_seq,
                        )
                        continue

                    remaining = max(0.01, heartbeat_interval - (time.monotonic() - last_heartbeat_at))
                    try:
                        entry = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except TimeoutError:
                        last_heartbeat_at = time.monotonic()
                        yield _format_sse(
                            SSE_HEARTBEAT,
                            {
                                "ts_ms": deps.clock.now_ms(),
                                "stream_cursor": last_seq,
                            },
                        )
                        continue

                    if entry.change_type == SSE_STREAM_RESET:
                        if callable(pop_overflowed):
                            pop_overflowed(queue)
                        current_cursor = await deps.changelog.current_cursor()
                        last_seq = max(last_seq, current_cursor)
                        yield _format_sse(
                            SSE_STREAM_RESET,
                            {"reason": "queue_overflow", "stream_cursor": last_seq},
                            event_id=last_seq,
                        )
                        continue

                    # Ephemeral live bridge presence bypasses change_seq monotonicity & omits id:.
                    if entry.change_type == SSE_BRIDGE_PRESENCE and entry.change_seq == 0:
                        yield _format_sse(
                            SSE_BRIDGE_PRESENCE,
                            _format_presence_payload(
                                bridges=deps.bridges,
                                stream_cursor=last_seq,
                                entry_payload=entry.payload,
                            ),
                        )
                        continue

                    if entry.change_seq <= last_seq:
                        continue
                    if artifact_id and entry.artifact_id and entry.artifact_id != artifact_id:
                        continue
                    last_seq = entry.change_seq
                    yield _format_sse(
                        entry.change_type,
                        entry.model_dump(mode="json"),
                        event_id=entry.change_seq,
                    )

                    if time.monotonic() - last_heartbeat_at >= heartbeat_interval:
                        last_heartbeat_at = time.monotonic()
                        yield _format_sse(
                            SSE_HEARTBEAT,
                            {
                                "ts_ms": deps.clock.now_ms(),
                                "stream_cursor": last_seq,
                            },
                        )
            finally:
                deps.pubsub.unsubscribe_queue(queue)
                remaining_streams = active_streams.get(subject, 1) - 1
                if remaining_streams <= 0:
                    active_streams.pop(subject, None)
                else:
                    active_streams[subject] = remaining_streams

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "frame-ancestors 'none'",
            },
        )

    return router
