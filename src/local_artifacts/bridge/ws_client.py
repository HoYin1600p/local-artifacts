"""Persistent WebSocket push bridge client with HTTP fallback and sleep/resume detection."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import websockets
from pydantic import ValidationError
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import WebSocketException

from local_artifacts.bridge.dispatcher import DeliveryDispatcher
from local_artifacts.bridge.http_fallback import (
    BridgeHttpFallback,
    DeliverySendResult,
    is_lease_lost_http_status,
    is_permanent_http_error,
)
from local_artifacts.bridge.state_store import BridgeStateStore, PendingAckEntry
from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import (
    DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS,
    DEFAULT_RETENTION_DELIVERIES_DAYS,
    Harness,
    WakeOutcome,
)
from local_artifacts.core.contracts import WakeAdapter
from local_artifacts.core.models import (
    BridgeHttpAckRequest,
    BridgeHttpHeartbeatRequest,
    BridgeHttpNackRequest,
)
from local_artifacts.core.protocol import (
    BridgeHelloFrame,
    DeliveryAckFrame,
    DeliveryDispatchFrame,
    DeliveryHeartbeatFrame,
    DeliveryNackFrame,
)
from local_artifacts.core.security import generate_id

logger = logging.getLogger(__name__)

_BACKOFF_MIN_SEC = 1.0
_BACKOFF_MAX_SEC = 60.0
_REQ_TIMEOUT_SEC = 10.0
_SLEEP_JUMP_THRESHOLD_SEC = 15.0
_SESSION_MAX_MONO_DELTA_SEC = 20.0
_PENDING_FLUSH_INTERVAL_SEC = 5.0
_WS_PING_INTERVAL_SEC = 30.0
_MAINTENANCE_INTERVAL_SEC = 300.0
_MAX_PENDING_ACK_ATTEMPTS = 20
_MAX_WS_MESSAGE_BYTES = 1024 * 1024
_LEASE_LOST_WS_CODES = frozenset({"LEASE_EXPIRED", "LEASE_CONFLICT", "DELIVERY_NOT_FOUND"})
_RESOLVED_SERVER_DELIVERY_STATUSES = frozenset({"accepted", "delivered"})
_TERMINAL_FAILED_SERVER_DELIVERY_STATUSES = frozenset({"superseded", "dead_letter"})


def compute_backoff_delay(
    attempt: int,
    *,
    base_sec: float = _BACKOFF_MIN_SEC,
    max_sec: float = _BACKOFF_MAX_SEC,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Return jittered exponential backoff delay bounded within ``[0.5*base, max_sec]``."""
    raw = min(max_sec, base_sec * (2 ** max(0, attempt)))
    jittered = rng(raw * 0.5, raw)
    return min(max_sec, max(0.0, jittered))


def detect_sleep_resume_jump(
    prev_mono: float,
    prev_wall: float,
    cur_mono: float,
    cur_wall: float,
    *,
    threshold_sec: float = _SLEEP_JUMP_THRESHOLD_SEC,
    max_mono_delta: float = _BACKOFF_MAX_SEC * 2,
) -> bool:
    """Detect host sleep/hibernate wake by comparing wall-clock jump vs monotonic elapsed."""
    mono_delta = max(0.0, cur_mono - prev_mono)
    wall_delta = cur_wall - prev_wall
    return (wall_delta - mono_delta) > threshold_sec or mono_delta > max_mono_delta


class BridgeDaemonClient:
    """Connects to ``WS /api/v1/bridge/ws`` with ``req_id`` tracking and HTTP fallback."""

    def __init__(
        self,
        config: ClientConfig,
        *,
        state_store: BridgeStateStore,
        adapters: Mapping[Harness, WakeAdapter],
        clock: Clock | None = None,
        http_client: httpx.AsyncClient | None = None,
        ws_connect_fn: Callable[..., Any] | None = None,
        heartbeat_interval_sec: float = DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS / 1000.0,
        ws_ping_interval_sec: float = _WS_PING_INTERVAL_SEC,
        maintenance_interval_sec: float = _MAINTENANCE_INTERVAL_SEC,
        ledger_retention_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS,
        max_pending_ack_attempts: int = _MAX_PENDING_ACK_ATTEMPTS,
        backoff_base_sec: float = _BACKOFF_MIN_SEC,
        backoff_max_sec: float = _BACKOFF_MAX_SEC,
        req_timeout_sec: float = _REQ_TIMEOUT_SEC,
    ) -> None:
        self.config = config
        self._state = state_store
        self._clock: Clock = clock or SystemClock()
        self._http = BridgeHttpFallback(
            server_url=config.server_url,
            client_id=config.client_id,
            bridge_token=config.bridge_token,
            agent_token=config.agent_token,
            timeout_sec=req_timeout_sec,
            http_client=http_client,
        )
        self._ws_connect = ws_connect_fn or websockets.connect
        self._ws_ping_interval_sec = max(0.05, float(ws_ping_interval_sec))
        self._maintenance_interval_sec = max(0.05, float(maintenance_interval_sec))
        self._ledger_retention_days = max(1, int(ledger_retention_days))
        self._max_pending_ack_attempts = max(1, int(max_pending_ack_attempts))
        self._backoff_base = backoff_base_sec
        self._backoff_max = backoff_max_sec
        self._req_timeout = req_timeout_sec

        self._ws: ClientConnection | None = None
        self._ws_send_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._pending_reqs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._close_tasks: set[asyncio.Task[Any]] = set()
        self._stop_event = asyncio.Event()
        self._connected = False
        self._last_server_contact_ms: int | None = None
        self._last_lease_heartbeat_ms: int | None = None
        self._last_connection_error_code = ""

        self._last_mono = time.monotonic()
        self._last_wall = time.time()

        self.dispatcher = DeliveryDispatcher(
            state_store=state_store,
            adapters=adapters,
            policy=config.policy,
            send_ack=self.send_ack,
            send_nack=self.send_nack,
            send_heartbeat=self.send_heartbeat,
            reconcile_event=self.reconcile_event,
            max_in_flight=config.max_in_flight,
            wake_timeout_sec=config.wake_timeout_sec,
            heartbeat_interval_sec=heartbeat_interval_sec,
        )

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_server_contact_ms(self) -> int | None:
        return self._last_server_contact_ms

    @property
    def last_lease_heartbeat_ms(self) -> int | None:
        return self._last_lease_heartbeat_ms

    @property
    def last_successful_heartbeat_ms(self) -> int | None:
        candidates = [
            v for v in (self._last_server_contact_ms, self._last_lease_heartbeat_ms) if v is not None
        ]
        return max(candidates) if candidates else None

    @property
    def last_connection_error_code(self) -> str:
        return self._last_connection_error_code

    def _on_close_task_done(self, task: asyncio.Task[Any]) -> None:
        self._close_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.debug("Ignoring error closing WS during stop: %s", type(exc).__name__)

    def request_stop(self) -> None:
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            task = loop.create_task(ws.close())
            self._close_tasks.add(task)
            task.add_done_callback(self._on_close_task_done)

    def _auth_headers(self) -> dict[str, str]:
        return self._http.auth_headers()

    async def reconcile_event(self, event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
        return await self._http.reconcile_event(event_id)

    async def _send_ws_frame(self, payload: dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or not self._connected:
            return False
        raw = json.dumps(payload, separators=(",", ":"))
        async with self._ws_send_lock:
            ws = self._ws
            if ws is None or not self._connected:
                return False
            try:
                await ws.send(raw)
                return True
            except (WebSocketException, OSError, RuntimeError) as exc:
                self._last_connection_error_code = f"ws_send_{type(exc).__name__}"
                return False

    async def _ws_request(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        req_id = payload.get("req_id") or generate_id("req", 8)
        payload["req_id"] = req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_reqs[req_id] = fut
        try:
            sent = await self._send_ws_frame(payload)
            if not sent:
                return None
            return await asyncio.wait_for(fut, timeout=self._req_timeout)
        except TimeoutError:
            self._last_connection_error_code = "ws_req_timeout"
            return None
        except asyncio.CancelledError:
            raise
        except (WebSocketException, OSError, RuntimeError) as exc:
            self._last_connection_error_code = f"ws_req_{type(exc).__name__}"
            return None
        finally:
            self._pending_reqs.pop(req_id, None)

    def _fail_pending_reqs(self, code: str) -> None:
        for req_id, fut in list(self._pending_reqs.items()):
            if not fut.done():
                fut.set_result({"type": "bridge.error", "code": code, "req_id": req_id})
        self._pending_reqs.clear()

    async def _http_post_delivery(
        self,
        delivery_id: str,
        action: str,
        body: dict[str, Any],
    ) -> tuple[bool, int]:
        ok, status, err_code = await self._http.post_delivery(delivery_id, action, body)
        if ok and action == "heartbeat":
            now_ms = self._clock.now_ms()
            self._last_lease_heartbeat_ms = now_ms
            self._last_server_contact_ms = now_ms
        elif not ok and err_code:
            self._last_connection_error_code = err_code
        return ok, status

    async def _send_ack_classified(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> DeliverySendResult:
        frame = DeliveryAckFrame(
            delivery_id=delivery_id,
            lease_id=lease_id,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
            outcome=outcome,
            req_id=generate_id("req", 8),
        )
        if self._connected:
            reply = await self._ws_request(frame.model_dump(mode="json"))
            if reply is not None:
                rtype = reply.get("type")
                if rtype == "delivery.ack_ok":
                    return DeliverySendResult.OK
                if rtype == "delivery.lease_lost":
                    return DeliverySendResult.LEASE_LOST
                if rtype == "bridge.error" and reply.get("code") in _LEASE_LOST_WS_CODES:
                    return DeliverySendResult.LEASE_LOST

        http_body = BridgeHttpAckRequest(
            lease_id=lease_id,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
            outcome=outcome,
        ).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "ack", http_body)
        if ok:
            return DeliverySendResult.OK
        if is_lease_lost_http_status(status):
            return DeliverySendResult.LEASE_LOST
        if is_permanent_http_error(status):
            return DeliverySendResult.PERMANENT_ERROR
        return DeliverySendResult.TRANSIENT_ERROR

    async def send_ack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> bool:
        result = await self._send_ack_classified(
            delivery_id,
            lease_id,
            outcome=outcome,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
        )
        return result in {DeliverySendResult.OK, DeliverySendResult.LEASE_LOST}

    async def _send_nack_classified(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        retryable: bool = True,
        uncertain: bool = False,
        error: str = "",
    ) -> DeliverySendResult:
        frame = DeliveryNackFrame(
            delivery_id=delivery_id,
            lease_id=lease_id,
            retryable=retryable,
            uncertain=uncertain,
            error=error[:1000],
            req_id=generate_id("req", 8),
        )
        if self._connected:
            reply = await self._ws_request(frame.model_dump(mode="json"))
            if reply is not None:
                rtype = reply.get("type")
                if rtype == "delivery.nack_ok":
                    return DeliverySendResult.OK
                if rtype == "delivery.lease_lost":
                    return DeliverySendResult.LEASE_LOST
                if rtype == "bridge.error" and reply.get("code") in _LEASE_LOST_WS_CODES:
                    return DeliverySendResult.LEASE_LOST

        http_body = BridgeHttpNackRequest(
            lease_id=lease_id,
            retryable=retryable,
            uncertain=uncertain,
            error=error[:1000],
        ).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "nack", http_body)
        if ok:
            return DeliverySendResult.OK
        if is_lease_lost_http_status(status):
            return DeliverySendResult.LEASE_LOST
        if is_permanent_http_error(status):
            return DeliverySendResult.PERMANENT_ERROR
        return DeliverySendResult.TRANSIENT_ERROR

    async def send_nack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        retryable: bool = True,
        uncertain: bool = False,
        error: str = "",
    ) -> bool:
        result = await self._send_nack_classified(
            delivery_id,
            lease_id,
            retryable=retryable,
            uncertain=uncertain,
            error=error,
        )
        return result in {DeliverySendResult.OK, DeliverySendResult.LEASE_LOST}

    async def send_heartbeat(self, delivery_id: str, lease_id: str) -> bool:
        """Send a lease heartbeat.

        Returns ``False`` ONLY on definitive lease loss (``delivery.lease_lost``, HTTP 404/409,
        or ``LEASE_EXPIRED``/``LEASE_CONFLICT``/``DELIVERY_NOT_FOUND``). Transient network or
        5xx errors return ``True`` so the heartbeat loop keeps retrying.
        """
        frame = DeliveryHeartbeatFrame(
            delivery_id=delivery_id,
            lease_id=lease_id,
            req_id=generate_id("req", 8),
        )
        if self._connected:
            reply = await self._ws_request(frame.model_dump(mode="json"))
            if reply is not None:
                rtype = reply.get("type")
                if rtype == "delivery.heartbeat_ok":
                    now_ms = self._clock.now_ms()
                    self._last_lease_heartbeat_ms = now_ms
                    self._last_server_contact_ms = now_ms
                    return True
                if rtype == "delivery.lease_lost" or (
                    rtype == "bridge.error" and reply.get("code") in _LEASE_LOST_WS_CODES
                ):
                    self.dispatcher.handle_lease_lost(delivery_id, lease_id)
                    return False

        http_body = BridgeHttpHeartbeatRequest(lease_id=lease_id).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "heartbeat", http_body)
        if is_lease_lost_http_status(status):
            self.dispatcher.handle_lease_lost(delivery_id, lease_id)
            return False
        if not ok:
            logger.warning(
                "Transient heartbeat failure for delivery_id=%s lease_id=%s status=%d; will retry",
                delivery_id,
                lease_id,
                status,
            )
        return True

    async def flush_pending_acks(self) -> int:
        """Serialize and flush queued local ACK/NACK entries; returns removed count."""
        async with self._flush_lock:
            entries = await self._state.list_pending_acks()
            flushed = 0
            for entry in entries:
                result = await self._flush_one_pending(entry)
                if result in {DeliverySendResult.OK, DeliverySendResult.LEASE_LOST}:
                    if await self._state.remove_pending_ack(entry.delivery_id, entry.lease_id):
                        flushed += 1
                elif result == DeliverySendResult.PERMANENT_ERROR:
                    logger.error(
                        "Evicting pending %s for delivery_id=%s lease_id=%s due to permanent 4xx rejection",
                        entry.kind,
                        entry.delivery_id,
                        entry.lease_id,
                    )
                    if await self._state.remove_pending_ack(entry.delivery_id, entry.lease_id):
                        flushed += 1
                else:
                    attempts = await self._state.bump_pending_ack_attempt(
                        entry.delivery_id, entry.lease_id
                    )
                    if attempts >= self._max_pending_ack_attempts:
                        logger.error(
                            "Evicting pending %s for delivery_id=%s lease_id=%s after %d attempts",
                            entry.kind,
                            entry.delivery_id,
                            entry.lease_id,
                            attempts,
                        )
                        if await self._state.remove_pending_ack(entry.delivery_id, entry.lease_id):
                            flushed += 1
            return flushed

    async def _flush_one_pending(self, entry: PendingAckEntry) -> DeliverySendResult:
        if entry.kind == "ack":
            return await self._send_ack_classified(
                entry.delivery_id,
                entry.lease_id,
                outcome=entry.outcome or WakeOutcome.ACCEPTED,
                resolved_session_id=entry.resolved_session_id,
                expected_binding_revision=entry.expected_binding_revision,
            )
        return await self._send_nack_classified(
            entry.delivery_id,
            entry.lease_id,
            retryable=entry.retryable,
            uncertain=entry.uncertain,
            error=entry.error,
        )

    async def run_ledger_maintenance(self) -> tuple[int, int]:
        """Prune old terminal ledger rows and reconcile lingering UNKNOWN rows."""
        pruned = await self._state.prune_ledger(retention_days=self._ledger_retention_days)
        pruned_inbox = await self._state.prune_inbox(retention_days=self._ledger_retention_days)
        resolved = 0
        unknown_entries = await self._state.list_unknown_entries()
        for entry in unknown_entries:
            acked, data, rec_err = await self.reconcile_event(entry.event_id)
            if acked:
                await self._state.mark_completed(entry.delivery_id, outcome=WakeOutcome.COMPLETED)
                await self._state.mark_inbox_acked(entry.event_id)
                resolved += 1
                continue
            if isinstance(data, dict):
                delivery_status = str(data.get("delivery_status", "")).lower()
                if delivery_status in _RESOLVED_SERVER_DELIVERY_STATUSES:
                    await self._state.mark_completed(entry.delivery_id, outcome=WakeOutcome.COMPLETED)
                    resolved += 1
                    continue
                if delivery_status in _TERMINAL_FAILED_SERVER_DELIVERY_STATUSES:
                    await self._state.mark_failed(
                        entry.delivery_id,
                        error=f"server_delivery_{delivery_status}",
                    )
                    resolved += 1
                    continue
            if rec_err == "reconcile_http_404":
                await self._state.mark_failed(
                    entry.delivery_id,
                    error="event_not_found_on_server",
                )
                resolved += 1
        if pruned or pruned_inbox or resolved:
            logger.info(
                "Bridge ledger maintenance complete (pruned=%d, pruned_inbox=%d, resolved_unknown=%d)",
                pruned,
                pruned_inbox,
                resolved,
            )
        return pruned, resolved

    async def _handle_incoming_message(self, raw: str | bytes) -> None:
        self._last_server_contact_ms = self._clock.now_ms()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Ignoring malformed JSON WS frame")
            return
        if not isinstance(data, dict):
            return

        ftype = data.get("type")
        req_id = data.get("req_id") or ""

        if ftype == "delivery.dispatch":
            try:
                frame = DeliveryDispatchFrame.model_validate(data)
            except ValidationError as exc:
                logger.warning("Invalid delivery.dispatch frame: %s", type(exc).__name__)
                return
            self.dispatcher.submit_dispatch(frame)
            return

        if ftype == "delivery.heartbeat_ok":
            self._last_lease_heartbeat_ms = self._clock.now_ms()
        elif ftype == "delivery.ack_ok":
            if data.get("lineage_conflict"):
                logger.warning(
                    "Server reported lineage_conflict=True on delivery.ack_ok for delivery_id=%s",
                    data.get("delivery_id", ""),
                )
        elif ftype == "delivery.lease_lost":
            did = str(data.get("delivery_id", ""))
            lid = str(data.get("lease_id", ""))
            if did and lid:
                self.dispatcher.handle_lease_lost(did, lid)
        elif ftype == "bridge.error":
            self._last_connection_error_code = str(data.get("code", "BRIDGE_ERROR"))

        if req_id and req_id in self._pending_reqs:
            fut = self._pending_reqs[req_id]
            if not fut.done():
                fut.set_result(data)

    async def _periodic_pending_flush_loop(self) -> None:
        """Retry locally queued pending ACKs periodically even while WS stays connected."""
        try:
            while not self._stop_event.is_set() and self._connected:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=_PENDING_FLUSH_INTERVAL_SEC,
                    )
                    break
                except TimeoutError:
                    pass
                if not self._connected or self._stop_event.is_set():
                    break
                if await self._state.count_pending_acks() > 0:
                    await self.flush_pending_acks()
        except asyncio.CancelledError:
            return

    async def _ws_ping_loop(self, ws: ClientConnection) -> None:
        """Send periodic connection-level WS pings and update ``last_server_contact_ms`` on pong."""
        try:
            while not self._stop_event.is_set() and self._connected:
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._ws_ping_interval_sec,
                    )
                    break
                except TimeoutError:
                    pass
                if not self._connected or self._stop_event.is_set():
                    break
                try:
                    async with self._ws_send_lock:
                        if not self._connected or self._ws is not ws:
                            break
                        pong_waiter = await ws.ping()
                    if pong_waiter is not None and (
                        inspect.isawaitable(pong_waiter) or asyncio.isfuture(pong_waiter)
                    ):
                        await asyncio.wait_for(pong_waiter, timeout=self._req_timeout)
                    self._last_server_contact_ms = self._clock.now_ms()
                except TimeoutError:
                    logger.warning("WS ping timed out; forcing reconnect")
                    self._last_connection_error_code = "ws_ping_timeout"
                    with contextlib.suppress(WebSocketException, OSError, RuntimeError):
                        await ws.close()
                    break
                except (WebSocketException, OSError, RuntimeError) as exc:
                    self._last_connection_error_code = f"ws_ping_{type(exc).__name__}"
                    break
        except asyncio.CancelledError:
            return

    async def _periodic_maintenance_loop(self) -> None:
        """Periodically prune terminal ledger rows and reconcile lingering UNKNOWN entries."""
        try:
            while not self._stop_event.is_set() and self._connected:
                try:
                    await self.run_ledger_maintenance()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - keep maintenance loop alive
                    logger.exception("Unexpected error during bridge ledger maintenance")
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=self._maintenance_interval_sec,
                    )
                    break
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            return

    async def _run_session(self) -> None:
        headers = self._auth_headers()
        async with self._ws_connect(
            self.config.ws_url,
            additional_headers=headers,
            max_size=_MAX_WS_MESSAGE_BYTES,
        ) as ws:
            # Complete bridge.hello -> bridge.welcome on the local socket BEFORE exposing
            # `self._ws` / `self._connected = True` so in-flight tasks never race ahead of hello.
            harnesses = await asyncio.to_thread(self.dispatcher.available_harnesses)
            hello = BridgeHelloFrame(
                client_id=self.config.client_id,
                harnesses=harnesses,
                max_in_flight=self.config.max_in_flight,
                req_id=generate_id("hello", 8),
            )
            await ws.send(hello.model_dump_json())

            raw_welcome = await asyncio.wait_for(ws.recv(), timeout=self._req_timeout)
            welcome_data = json.loads(raw_welcome)
            if not isinstance(welcome_data, dict) or welcome_data.get("type") != "bridge.welcome":
                code = (
                    str(welcome_data.get("code", "WELCOME_FAILED"))
                    if isinstance(welcome_data, dict)
                    else "WELCOME_FAILED"
                )
                self._last_connection_error_code = code
                raise ConnectionError(f"Expected bridge.welcome, got {code}")

            self._ws = ws
            self._connected = True
            self._last_connection_error_code = ""
            self._last_server_contact_ms = self._clock.now_ms()
            self._last_mono = time.monotonic()
            self._last_wall = time.time()

            # Run recv loop concurrently with pending ACK flushing, WS ping keepalive, and maintenance
            flush_task = asyncio.create_task(self.flush_pending_acks())
            periodic_flush_task = asyncio.create_task(self._periodic_pending_flush_loop())
            ping_task = asyncio.create_task(self._ws_ping_loop(ws))
            maintenance_task = asyncio.create_task(self._periodic_maintenance_loop())
            bg_tasks = (flush_task, periodic_flush_task, ping_task, maintenance_task)
            try:
                while not self._stop_event.is_set():
                    cur_mono = time.monotonic()
                    cur_wall = time.time()
                    if detect_sleep_resume_jump(
                        self._last_mono,
                        self._last_wall,
                        cur_mono,
                        cur_wall,
                        max_mono_delta=_SESSION_MAX_MONO_DELTA_SEC,
                    ):
                        logger.info("Detected host sleep/resume jump; forcing reconnect and reconcile")
                        self._last_connection_error_code = "sleep_resume_reconnect"
                        self._last_mono = cur_mono
                        self._last_wall = cur_wall
                        break
                    self._last_mono = cur_mono
                    self._last_wall = cur_wall

                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                    except TimeoutError:
                        continue
                    await self._handle_incoming_message(raw)
            finally:
                for bg_task in bg_tasks:
                    if not bg_task.done():
                        bg_task.cancel()
                await asyncio.gather(*bg_tasks, return_exceptions=True)

    async def run(self) -> None:
        """Main reconnect loop with jittered exponential backoff (1s..60s)."""
        attempt = 0
        try:
            while not self._stop_event.is_set():
                cur_mono = time.monotonic()
                cur_wall = time.time()
                if detect_sleep_resume_jump(self._last_mono, self._last_wall, cur_mono, cur_wall):
                    attempt = 0
                self._last_mono = cur_mono
                self._last_wall = cur_wall

                try:
                    await self._run_session()
                    attempt = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reconnect loop boundary
                    if not self._last_connection_error_code:
                        self._last_connection_error_code = f"ws_{type(exc).__name__}"
                    logger.warning("Bridge WS disconnected (%s)", self._last_connection_error_code)
                finally:
                    self._connected = False
                    self._ws = None
                    self._fail_pending_reqs("ws_disconnected")

                if self._stop_event.is_set():
                    break

                delay = compute_backoff_delay(
                    attempt,
                    base_sec=self._backoff_base,
                    max_sec=self._backoff_max,
                )
                attempt = min(attempt + 1, 10)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except TimeoutError:
                    continue
        finally:
            await self.close()

    async def close(self) -> None:
        self._stop_event.set()
        self._connected = False
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(WebSocketException, OSError, RuntimeError):
                await ws.close()
        if self._close_tasks:
            await asyncio.gather(*list(self._close_tasks), return_exceptions=True)
            self._close_tasks.clear()
        self._fail_pending_reqs("client_closed")
        await self.dispatcher.shutdown()
        await self._http.aclose()

    async def health_snapshot(self) -> dict[str, Any]:
        """Minimal loopback health payload (NO filesystem paths, server URLs, or secrets)."""
        pending_acks = await self._state.count_pending_acks()
        uncertain = await self._state.count_uncertain()
        adapter_availability = await asyncio.to_thread(self.dispatcher.adapter_availability)
        return {
            "ok": self._connected and uncertain == 0,
            "connected": self._connected,
            "last_server_contact_ms": self._last_server_contact_ms,
            "last_lease_heartbeat_ms": self._last_lease_heartbeat_ms,
            "last_successful_heartbeat_ms": self.last_successful_heartbeat_ms,
            "active_leases": self.dispatcher.active_lease_count,
            "pending_local_acks": pending_acks,
            "uncertain_deliveries": uncertain,
            "adapter_availability": adapter_availability,
            "last_connection_error_code": self._last_connection_error_code,
        }
