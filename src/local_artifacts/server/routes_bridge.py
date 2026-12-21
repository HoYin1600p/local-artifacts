"""Bridge WebSocket hub, connection-generation fencing, and HTTP fallback endpoints."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.routing import APIRoute
from pydantic import ValidationError

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import PROTOCOL_VERSION, ErrorCode, Harness
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    BridgeHttpAckRequest,
    BridgeHttpHeartbeatRequest,
    BridgeHttpNackRequest,
    ChangeLogEntry,
)
from local_artifacts.core.protocol import (
    SSE_BRIDGE_PRESENCE,
    BridgeErrorFrame,
    BridgeHelloFrame,
    BridgeWelcomeFrame,
    DeliveryAckFrame,
    DeliveryAckOkFrame,
    DeliveryDispatchFrame,
    DeliveryHeartbeatFrame,
    DeliveryHeartbeatOkFrame,
    DeliveryLeaseLostFrame,
    DeliveryNackFrame,
    DeliveryNackOkFrame,
)
from local_artifacts.server.auth import (
    authenticate_bridge_websocket,
    require_bridge_auth,
)
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.pubsub import InMemoryEventBus

logger = logging.getLogger(__name__)

_WS_SEND_EXCEPTIONS = (WebSocketDisconnect, RuntimeError, OSError)


@dataclass
class BridgeConnection:
    client_id: str
    websocket: WebSocket
    generation: int
    harnesses: list[Harness]
    max_in_flight: int
    ready: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class LiveBridgeRegistry:
    """Tracks the single active fenced WebSocket connection per bridge client_id."""

    def __init__(self, event_bus: InMemoryEventBus | None = None, clock: Clock | None = None) -> None:
        self._connections: dict[str, BridgeConnection] = {}
        self._next_generation: int = 0
        self._event_bus = event_bus
        self._clock = clock

    def is_client_online(self, client_id: str) -> bool:
        conn = self._connections.get(client_id)
        return conn is not None and conn.ready

    def connected_clients(self) -> list[str]:
        return [cid for cid, conn in self._connections.items() if conn.ready]

    def get_connection(self, client_id: str) -> BridgeConnection | None:
        return self._connections.get(client_id)

    def is_current_generation(self, client_id: str, generation: int) -> bool:
        conn = self._connections.get(client_id)
        return conn is not None and conn.generation == generation

    def max_in_flight(self, client_id: str) -> int:
        conn = self._connections.get(client_id)
        return conn.max_in_flight if conn is not None and conn.ready else 0

    def harnesses(self, client_id: str) -> set[str]:
        conn = self._connections.get(client_id)
        if conn is None or not conn.ready or not conn.harnesses:
            return set()
        return {h.value for h in conn.harnesses}

    def _emit_presence(self, client_id: str, online: bool, generation: int) -> None:
        if self._event_bus is None:
            return
        if online and not self.is_current_generation(client_id, generation):
            return
        now_ms = self._clock.now_ms() if self._clock is not None else 0
        self._event_bus.notify_change(
            ChangeLogEntry(
                change_seq=0,
                artifact_id=None,
                change_type=SSE_BRIDGE_PRESENCE,
                payload={
                    "client_id": client_id,
                    "online": online,
                    "connected_clients": self.connected_clients(),
                    "connection_generation": generation,
                },
                created_at_ms=now_ms,
            )
        )

    async def register(
        self,
        client_id: str,
        websocket: WebSocket,
        *,
        harnesses: list[Harness],
        max_in_flight: int,
    ) -> BridgeConnection:
        """Register connection in fenced slot with ready=False until bridge.welcome is sent."""
        self._next_generation += 1
        generation = self._next_generation
        conn = BridgeConnection(
            client_id=client_id,
            websocket=websocket,
            generation=generation,
            harnesses=list(harnesses),
            max_in_flight=max(1, int(max_in_flight)),
            ready=False,
        )
        old = self._connections.get(client_id)
        self._connections[client_id] = conn
        if old is not None:
            logger.info(
                "Fencing superseded bridge connection for client_id=%s old_gen=%d new_gen=%d",
                client_id,
                old.generation,
                generation,
            )
            try:
                async with old.send_lock:
                    await old.websocket.close(code=4001, reason="superseded_by_new_connection")
            except _WS_SEND_EXCEPTIONS:
                pass
            except BaseException:
                # If cancelled while closing old socket, avoid leaving an unready orphan
                # and emit offline presence if the superseded socket had been ready.
                if self._connections.get(client_id) is conn:
                    del self._connections[client_id]
                if old.ready:
                    self._emit_presence(client_id, False, old.generation)
                raise
        return conn

    def mark_ready(self, client_id: str, generation: int) -> bool:
        """Expose connection to scheduler and emit online presence once welcome is sent."""
        conn = self._connections.get(client_id)
        if conn is None or conn.generation != generation:
            return False
        conn.ready = True
        self._emit_presence(client_id, True, generation)
        return True

    def unregister(self, client_id: str, generation: int) -> bool:
        current = self._connections.get(client_id)
        if current is None or current.generation != generation:
            return False
        was_ready = current.ready
        del self._connections[client_id]
        if was_ready:
            self._emit_presence(client_id, False, generation)
        return True

    async def disconnect(
        self,
        client_id: str,
        *,
        code: int = 4401,
        reason: str = "credential_rotated",
    ) -> bool:
        """Forcefully disconnect an active bridge connection (e.g., on token rotate/revoke)."""
        conn = self._connections.pop(client_id, None)
        if conn is None:
            return False
        if conn.ready:
            self._emit_presence(client_id, False, conn.generation)
        try:
            async with conn.send_lock:
                await conn.websocket.close(code=code, reason=reason)
        except _WS_SEND_EXCEPTIONS:
            pass
        return True

    async def send_frame(
        self,
        client_id: str,
        payload: dict[str, Any],
        *,
        expected_generation: int | None = None,
    ) -> bool:
        conn = self._connections.get(client_id)
        if conn is None:
            return False
        if expected_generation is not None and conn.generation != expected_generation:
            return False
        async with conn.send_lock:
            # Re-check after acquiring lock in case a newer connection took over.
            if self._connections.get(client_id) is not conn:
                return False
            try:
                await conn.websocket.send_json(payload)
                return True
            except _WS_SEND_EXCEPTIONS as exc:
                logger.warning("Failed sending frame to bridge %s (gen=%d): %s", client_id, conn.generation, exc)
                self.unregister(client_id, conn.generation)
                return False

    async def dispatch_frame(self, frame: DeliveryDispatchFrame, client_id: str) -> bool:
        conn = self._connections.get(client_id)
        if conn is None or not conn.ready:
            return False
        return await self.send_frame(
            client_id,
            frame.model_dump(mode="json"),
            expected_generation=conn.generation,
        )

    async def close_all(self) -> None:
        conns = list(self._connections.values())
        self._connections.clear()
        for conn in conns:
            try:
                async with conn.send_lock:
                    await conn.websocket.close(code=1001, reason="server_shutdown")
            except _WS_SEND_EXCEPTIONS:
                pass


async def _send_error_and_close(
    websocket: WebSocket,
    *,
    code: ErrorCode,
    message: str,
    close_code: int,
    reason: str,
    req_id: str = "",
) -> None:
    err = BridgeErrorFrame(code=code.value, message=message, req_id=req_id)
    try:
        await websocket.send_json(err.model_dump(mode="json"))
        await websocket.close(code=close_code, reason=reason)
    except _WS_SEND_EXCEPTIONS:
        pass


def _make_bridge_auth_route_class(db: ArtifactDatabase) -> type[APIRoute]:
    class BridgeAuthAPIRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Any]:
            original = super().get_route_handler()

            async def custom_handler(request: Request) -> Any:
                # Reject unauthorized bridge HTTP requests BEFORE FastAPI buffers/parses body.
                client_id = await require_bridge_auth(request, db)
                request.state.bridge_client_id = client_id
                return await original(request)

            return custom_handler

    return BridgeAuthAPIRoute


async def get_bridge_client_id(request: Request) -> str:
    cid = getattr(request.state, "bridge_client_id", None)
    if cid:
        return str(cid)
    return await require_bridge_auth(request, request.app.state.db)


BridgeClientId = Annotated[str, Depends(get_bridge_client_id)]


def create_bridge_router(
    *,
    db: ArtifactDatabase,
    clock: Clock,
    registry: LiveBridgeRegistry,
    event_bus: InMemoryEventBus,
    lease_ttl_ms: int,
) -> APIRouter:
    router = APIRouter(tags=["bridge"], route_class=_make_bridge_auth_route_class(db))

    @router.websocket("/api/v1/bridge/ws")
    async def bridge_websocket(websocket: WebSocket) -> None:
        await websocket.accept()
        authenticated_client_id = await authenticate_bridge_websocket(websocket, db)
        if not authenticated_client_id:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.UNAUTHORIZED,
                message="Invalid or missing bridge bearer token.",
                close_code=4401,
                reason="unauthorized",
            )
            return

        # Require bridge.hello as the first frame
        try:
            raw_hello = await asyncio.wait_for(websocket.receive_json(), timeout=15.0)
            hello = BridgeHelloFrame.model_validate(raw_hello)
        except TimeoutError:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.INVALID_REQUEST,
                message="Timed out waiting for bridge.hello.",
                close_code=4408,
                reason="hello_timeout",
            )
            return
        except (ValidationError, ValueError) as exc:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.INVALID_REQUEST,
                message=f"Invalid bridge.hello frame: {exc}",
                close_code=1008,
                reason="invalid_hello",
            )
            return
        except WebSocketDisconnect:
            return

        if hello.protocol_version != PROTOCOL_VERSION:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.INVALID_REQUEST,
                message=f"Unsupported protocol_version={hello.protocol_version}; expected {PROTOCOL_VERSION}.",
                close_code=1008,
                reason="protocol_mismatch",
                req_id=hello.req_id,
            )
            return

        # Never trust hello.client_id over the authenticated credential.
        if hello.client_id != authenticated_client_id:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.CLIENT_ID_CONFLICT,
                message=(
                    f"hello.client_id {hello.client_id!r} does not match authenticated "
                    f"bridge credential {authenticated_client_id!r}."
                ),
                close_code=4409,
                reason="client_id_conflict",
                req_id=hello.req_id,
            )
            return

        # Re-check token revocation right before registering in case credentials changed during hello.
        recheck_client_id = await authenticate_bridge_websocket(websocket, db)
        if recheck_client_id != authenticated_client_id:
            await _send_error_and_close(
                websocket,
                code=ErrorCode.UNAUTHORIZED,
                message="Bridge credential was revoked or rotated during handshake.",
                close_code=4401,
                reason="unauthorized",
                req_id=hello.req_id,
            )
            return

        # C2: Register with ready=False, wrap everything immediately in try/finally: unregister(),
        # and only expose conn to the scheduler AFTER bridge.welcome finishes sending.
        conn = await registry.register(
            authenticated_client_id,
            websocket,
            harnesses=hello.harnesses,
            max_in_flight=hello.max_in_flight,
        )
        try:
            welcome = BridgeWelcomeFrame(
                protocol_version=PROTOCOL_VERSION,
                client_id=authenticated_client_id,
                connection_generation=conn.generation,
                server_time_ms=clock.now_ms(),
                lease_ttl_ms=lease_ttl_ms,
                req_id=hello.req_id,
            )
            sent = await registry.send_frame(
                authenticated_client_id,
                welcome.model_dump(mode="json"),
                expected_generation=conn.generation,
            )
            if not sent:
                return

            if not registry.mark_ready(authenticated_client_id, conn.generation):
                return

            # Wake the scheduler immediately so queued work dispatches on reconnect.
            event_bus.notify_scheduler()

            while True:
                try:
                    raw = await websocket.receive_json()
                except (ValueError, TypeError) as exc:
                    await registry.send_frame(
                        authenticated_client_id,
                        BridgeErrorFrame(
                            code=ErrorCode.INVALID_REQUEST.value,
                            message=f"Malformed JSON frame: {exc}",
                        ).model_dump(mode="json"),
                        expected_generation=conn.generation,
                    )
                    continue
                if not registry.is_current_generation(authenticated_client_id, conn.generation):
                    break
                if not isinstance(raw, dict):
                    await registry.send_frame(
                        authenticated_client_id,
                        BridgeErrorFrame(
                            code=ErrorCode.INVALID_REQUEST.value,
                            message="Frame must be a JSON object.",
                        ).model_dump(mode="json"),
                        expected_generation=conn.generation,
                    )
                    continue

                frame_type = raw.get("type")
                req_id = str(raw.get("req_id") or "")
                try:
                    if frame_type == "delivery.heartbeat":
                        hb = DeliveryHeartbeatFrame.model_validate(raw)
                        res = await db.heartbeat_delivery(hb.delivery_id, authenticated_client_id, hb.lease_id)
                        if res.ok and res.lease_expires_at_ms is not None:
                            reply: Any = DeliveryHeartbeatOkFrame(
                                delivery_id=hb.delivery_id,
                                lease_id=hb.lease_id,
                                lease_expires_at_ms=res.lease_expires_at_ms,
                                req_id=hb.req_id,
                            )
                        else:
                            reply = DeliveryLeaseLostFrame(
                                delivery_id=hb.delivery_id,
                                lease_id=hb.lease_id,
                                reason=res.reason,
                                req_id=hb.req_id,
                            )
                        await registry.send_frame(
                            authenticated_client_id,
                            reply.model_dump(mode="json"),
                            expected_generation=conn.generation,
                        )
                    elif frame_type == "delivery.ack":
                        ack = DeliveryAckFrame.model_validate(raw)
                        res = await db.ack_delivery(
                            ack.delivery_id,
                            authenticated_client_id,
                            ack.lease_id,
                            resolved_session_id=ack.resolved_session_id,
                            expected_binding_revision=ack.expected_binding_revision,
                            outcome=ack.outcome,
                        )
                        if res.ok:
                            reply = DeliveryAckOkFrame(
                                delivery_id=ack.delivery_id,
                                lease_id=ack.lease_id,
                                deduplicated=res.deduplicated,
                                binding_revision=res.binding_revision,
                                lineage_conflict=res.lineage_conflict,
                                req_id=ack.req_id,
                            )
                            event_bus.notify_scheduler()
                        else:
                            reply = DeliveryLeaseLostFrame(
                                delivery_id=ack.delivery_id,
                                lease_id=ack.lease_id,
                                reason=res.reason,
                                req_id=ack.req_id,
                            )
                        await registry.send_frame(
                            authenticated_client_id,
                            reply.model_dump(mode="json"),
                            expected_generation=conn.generation,
                        )
                    elif frame_type == "delivery.nack":
                        nack = DeliveryNackFrame.model_validate(raw)
                        res = await db.nack_delivery(
                            nack.delivery_id,
                            authenticated_client_id,
                            nack.lease_id,
                            retryable=nack.retryable,
                            uncertain=nack.uncertain,
                            error=nack.error,
                        )
                        if res.ok:
                            reply = DeliveryNackOkFrame(
                                delivery_id=nack.delivery_id,
                                lease_id=nack.lease_id,
                                status=res.status,
                                next_attempt_at_ms=res.next_attempt_at_ms,
                                req_id=nack.req_id,
                            )
                            event_bus.notify_scheduler()
                        else:
                            reply = DeliveryLeaseLostFrame(
                                delivery_id=nack.delivery_id,
                                lease_id=nack.lease_id,
                                reason=res.reason,
                                req_id=nack.req_id,
                            )
                        await registry.send_frame(
                            authenticated_client_id,
                            reply.model_dump(mode="json"),
                            expected_generation=conn.generation,
                        )
                    else:
                        await registry.send_frame(
                            authenticated_client_id,
                            BridgeErrorFrame(
                                code=ErrorCode.INVALID_REQUEST.value,
                                message=f"Unknown frame type: {frame_type!r}",
                                req_id=req_id,
                            ).model_dump(mode="json"),
                            expected_generation=conn.generation,
                        )
                except (ValidationError, ValueError, TypeError) as exc:
                    await registry.send_frame(
                        authenticated_client_id,
                        BridgeErrorFrame(
                            code=ErrorCode.INVALID_REQUEST.value,
                            message=str(exc),
                            req_id=req_id,
                        ).model_dump(mode="json"),
                        expected_generation=conn.generation,
                    )
                except LocalArtifactsError as exc:
                    await registry.send_frame(
                        authenticated_client_id,
                        BridgeErrorFrame(
                            code=exc.code.value,
                            message=exc.message,
                            req_id=req_id,
                        ).model_dump(mode="json"),
                        expected_generation=conn.generation,
                    )
        except WebSocketDisconnect:
            pass
        finally:
            registry.unregister(authenticated_client_id, conn.generation)

    @router.get("/api/v1/bridge/events/{event_id}")
    async def bridge_get_event(
        event_id: str,
        client_id: BridgeClientId,
    ) -> dict[str, Any]:
        return await db.get_bridge_event_status(event_id, client_id)

    @router.get("/api/v1/bridge/deliveries/{delivery_id}")
    async def bridge_get_delivery(
        delivery_id: str,
        client_id: BridgeClientId,
    ) -> dict[str, Any]:
        return await db.get_bridge_delivery_status(delivery_id, client_id)

    @router.post("/api/v1/bridge/deliveries/{delivery_id}/heartbeat")
    async def http_heartbeat(
        delivery_id: str,
        body: BridgeHttpHeartbeatRequest,
        client_id: BridgeClientId,
    ) -> dict[str, Any]:
        res = await db.heartbeat_delivery(delivery_id, client_id, body.lease_id)
        if not res.ok:
            raise LocalArtifactsError(ErrorCode.LEASE_EXPIRED, f"Lease rejected: {res.reason}")
        return {
            "ok": True,
            "delivery_id": delivery_id,
            "lease_id": body.lease_id,
            "lease_expires_at_ms": res.lease_expires_at_ms,
        }

    @router.post("/api/v1/bridge/deliveries/{delivery_id}/ack")
    async def http_ack(
        delivery_id: str,
        body: BridgeHttpAckRequest,
        client_id: BridgeClientId,
    ) -> dict[str, Any]:
        res = await db.ack_delivery(
            delivery_id,
            client_id,
            body.lease_id,
            resolved_session_id=body.resolved_session_id,
            expected_binding_revision=body.expected_binding_revision,
            outcome=body.outcome,
        )
        if not res.ok:
            raise LocalArtifactsError(ErrorCode.LEASE_CONFLICT, f"ACK rejected: {res.reason}")
        event_bus.notify_scheduler()
        return {
            "ok": True,
            "delivery_id": delivery_id,
            "lease_id": body.lease_id,
            "deduplicated": res.deduplicated,
            "binding_revision": res.binding_revision,
            "lineage_conflict": res.lineage_conflict,
            "status": res.status,
        }

    @router.post("/api/v1/bridge/deliveries/{delivery_id}/nack")
    async def http_nack(
        delivery_id: str,
        body: BridgeHttpNackRequest,
        client_id: BridgeClientId,
    ) -> dict[str, Any]:
        res = await db.nack_delivery(
            delivery_id,
            client_id,
            body.lease_id,
            retryable=body.retryable,
            uncertain=body.uncertain,
            error=body.error,
        )
        if not res.ok:
            raise LocalArtifactsError(ErrorCode.LEASE_CONFLICT, f"NACK rejected: {res.reason}")
        event_bus.notify_scheduler()
        return {
            "ok": True,
            "delivery_id": delivery_id,
            "lease_id": body.lease_id,
            "status": res.status,
            "next_attempt_at_ms": res.next_attempt_at_ms,
        }

    return router
