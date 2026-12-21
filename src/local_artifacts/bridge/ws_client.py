"""Persistent WebSocket push bridge client with HTTP fallback and sleep/resume detection."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import websockets
from websockets.asyncio.client import ClientConnection

from local_artifacts.bridge.dispatcher import DeliveryDispatcher
from local_artifacts.bridge.state_store import BridgeStateStore, PendingAckEntry
from local_artifacts.core.clock import Clock, SystemClock
from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import (
    DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS,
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
_PENDING_FLUSH_INTERVAL_SEC = 5.0
_MAX_WS_MESSAGE_BYTES = 1024 * 1024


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
) -> bool:
    """Detect host sleep/hibernate wake by comparing wall-clock jump vs monotonic elapsed."""
    mono_delta = max(0.0, cur_mono - prev_mono)
    wall_delta = cur_wall - prev_wall
    return (wall_delta - mono_delta) > threshold_sec or mono_delta > (_BACKOFF_MAX_SEC * 2)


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
        backoff_base_sec: float = _BACKOFF_MIN_SEC,
        backoff_max_sec: float = _BACKOFF_MAX_SEC,
        req_timeout_sec: float = _REQ_TIMEOUT_SEC,
    ) -> None:
        self.config = config
        self._state = state_store
        self._clock: Clock = clock or SystemClock()
        self._http_client = http_client
        self._owns_http = http_client is None
        self._ws_connect = ws_connect_fn or websockets.connect
        self._backoff_base = backoff_base_sec
        self._backoff_max = backoff_max_sec
        self._req_timeout = req_timeout_sec

        self._ws: ClientConnection | None = None
        self._ws_send_lock = asyncio.Lock()
        self._pending_reqs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._stop_event = asyncio.Event()
        self._connected = False
        self._last_successful_heartbeat_ms: int | None = None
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
    def last_successful_heartbeat_ms(self) -> int | None:
        return self._last_successful_heartbeat_ms

    @property
    def last_connection_error_code(self) -> str:
        return self._last_connection_error_code

    def request_stop(self) -> None:
        self._stop_event.set()
        ws = self._ws
        if ws is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(ws.close())
            except RuntimeError:
                pass

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.bridge_token}",
            "X-Bridge-Client-Id": self.config.client_id,
        }

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._req_timeout)
        return self._http_client

    async def reconcile_event(self, event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
        return await self._state.query_event_ack_status(
            server_url=self.config.server_url,
            event_id=event_id,
            agent_token=self.config.agent_token,
            bridge_token=self.config.bridge_token,
            client_id=self.config.client_id,
            http_client=self._http_client,
            timeout_sec=self._req_timeout,
        )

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
            except Exception as exc:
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
        except Exception as exc:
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
        url = f"{self.config.server_url.rstrip('/')}/api/v1/bridge/deliveries/{delivery_id}/{action}"
        client = self._ensure_http()
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self._auth_headers(),
                timeout=self._req_timeout,
            )
            if 200 <= resp.status_code < 300:
                if action == "heartbeat":
                    self._last_successful_heartbeat_ms = self._clock.now_ms()
                return True, resp.status_code
            self._last_connection_error_code = f"http_{action}_{resp.status_code}"
            return False, resp.status_code
        except Exception as exc:
            self._last_connection_error_code = f"http_{action}_{type(exc).__name__}"
            return False, 0

    async def send_ack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> bool:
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
                if rtype in {"delivery.ack_ok", "delivery.lease_lost"}:
                    return True
                if rtype == "bridge.error" and reply.get("code") in {
                    "LEASE_EXPIRED",
                    "LEASE_CONFLICT",
                    "DELIVERY_NOT_FOUND",
                }:
                    return True

        http_body = BridgeHttpAckRequest(
            lease_id=lease_id,
            resolved_session_id=resolved_session_id,
            expected_binding_revision=expected_binding_revision,
            outcome=outcome,
        ).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "ack", http_body)
        if ok:
            return True
        # Stale lease already superseded/expired on server should not block queue forever
        if status in {404, 409}:
            return True
        return False

    async def send_nack(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        retryable: bool = True,
        uncertain: bool = False,
        error: str = "",
    ) -> bool:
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
                if rtype in {"delivery.nack_ok", "delivery.lease_lost"}:
                    return True
                if rtype == "bridge.error" and reply.get("code") in {
                    "LEASE_EXPIRED",
                    "LEASE_CONFLICT",
                    "DELIVERY_NOT_FOUND",
                }:
                    return True

        http_body = BridgeHttpNackRequest(
            lease_id=lease_id,
            retryable=retryable,
            uncertain=uncertain,
            error=error[:1000],
        ).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "nack", http_body)
        if ok:
            return True
        if status in {404, 409}:
            return True
        return False

    async def send_heartbeat(self, delivery_id: str, lease_id: str) -> bool:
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
                    self._last_successful_heartbeat_ms = self._clock.now_ms()
                    return True
                if rtype == "delivery.lease_lost":
                    self.dispatcher.handle_lease_lost(delivery_id, lease_id)
                    return False

        http_body = BridgeHttpHeartbeatRequest(lease_id=lease_id).model_dump(mode="json")
        ok, status = await self._http_post_delivery(delivery_id, "heartbeat", http_body)
        if status in {404, 409}:
            self.dispatcher.handle_lease_lost(delivery_id, lease_id)
            return False
        return ok

    async def flush_pending_acks(self) -> int:
        """Flush queued local ACK/NACK entries after reconnect; returns flushed count."""
        entries = await self._state.list_pending_acks()
        flushed = 0
        for entry in entries:
            ok = await self._flush_one_pending(entry)
            if ok:
                await self._state.remove_pending_ack(entry.delivery_id)
                flushed += 1
            else:
                await self._state.bump_pending_ack_attempt(entry.delivery_id)
        return flushed

    async def _flush_one_pending(self, entry: PendingAckEntry) -> bool:
        if entry.kind == "ack":
            return await self.send_ack(
                entry.delivery_id,
                entry.lease_id,
                outcome=entry.outcome or WakeOutcome.ACCEPTED,
                resolved_session_id=entry.resolved_session_id,
                expected_binding_revision=entry.expected_binding_revision,
            )
        return await self.send_nack(
            entry.delivery_id,
            entry.lease_id,
            retryable=entry.retryable,
            uncertain=entry.uncertain,
            error=entry.error,
        )

    async def _handle_incoming_message(self, raw: str | bytes) -> None:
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
            except Exception as exc:
                logger.warning("Invalid delivery.dispatch frame: %s", type(exc).__name__)
                return
            self.dispatcher.submit_dispatch(frame)
            return

        if ftype == "delivery.heartbeat_ok":
            self._last_successful_heartbeat_ms = self._clock.now_ms()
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
                code = str(welcome_data.get("code", "WELCOME_FAILED")) if isinstance(welcome_data, dict) else "WELCOME_FAILED"
                self._last_connection_error_code = code
                raise ConnectionError(f"Expected bridge.welcome, got {code}")

            self._ws = ws
            self._connected = True
            self._last_connection_error_code = ""
            self._last_successful_heartbeat_ms = self._clock.now_ms()
            self._last_mono = time.monotonic()
            self._last_wall = time.time()

            # Run recv loop concurrently while flushing locally persisted pending ACKs
            # so `delivery.ack_ok` / `delivery.nack_ok` replies correlate immediately by req_id.
            flush_task = asyncio.create_task(self.flush_pending_acks())
            periodic_flush_task = asyncio.create_task(self._periodic_pending_flush_loop())
            try:
                while not self._stop_event.is_set():
                    cur_mono = time.monotonic()
                    cur_wall = time.time()
                    if detect_sleep_resume_jump(self._last_mono, self._last_wall, cur_mono, cur_wall):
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
                for bg_task in (flush_task, periodic_flush_task):
                    if not bg_task.done():
                        bg_task.cancel()
                await asyncio.gather(flush_task, periodic_flush_task, return_exceptions=True)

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
                except Exception as exc:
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
            try:
                await ws.close()
            except Exception:
                pass
        self._fail_pending_reqs("client_closed")
        await self.dispatcher.shutdown()
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def health_snapshot(self) -> dict[str, Any]:
        """Minimal loopback health payload (NO filesystem paths, server URLs, or secrets)."""
        pending_acks = await self._state.count_pending_acks()
        uncertain = await self._state.count_uncertain()
        adapter_availability = await asyncio.to_thread(self.dispatcher.adapter_availability)
        return {
            "ok": self._connected and uncertain == 0,
            "connected": self._connected,
            "last_successful_heartbeat_ms": self._last_successful_heartbeat_ms,
            "active_leases": self.dispatcher.active_lease_count,
            "pending_local_acks": pending_acks,
            "uncertain_deliveries": uncertain,
            "adapter_availability": adapter_availability,
            "last_connection_error_code": self._last_connection_error_code,
        }
