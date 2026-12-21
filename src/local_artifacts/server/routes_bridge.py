"""Bridge WebSocket hub, connection-generation fencing, and HTTP fallback endpoints."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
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


@dataclass
class BridgeConnection:
    client_id: str
    websocket: WebSocket
    generation: int
    harnesses: list[Harness]
    max_in_flight: int
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class LiveBridgeRegistry:
    """Tracks the single active fenced WebSocket connection per bridge client_id."""

    def __init__(self, event_bus: InMemoryEventBus | None = None, clock: Clock | None = None) -> None:
        self._connections: dict[str, BridgeConnection] = {}
        self._next_generation: int = 0
        self._event_bus = event_bus
        self._clock = clock

    def is_client_online(self, client_id: str) -> bool:
        return client_id in self._connections

    def connected_clients(self) -> list[str]:
        return list(self._connections.keys())

    def get_connection(self, client_id: str) -> BridgeConnection | None:
        return self._connections.get(client_id)

    def is_current_generation(self, client_id: str, generation: int) -> bool:
        conn = self._connections.get(client_id)
        return conn is not None and conn.generation == generation

    def max_in_flight(self, client_id: str) -> int:
        conn = self._connections.get(client_id)
        return conn.max_in_flight if conn is not None else 0

    def harnesses(self, client_id: str) -> set[str]:
        conn = self._connections.get(client_id)
        if conn is None or not conn.harnesses:
            return set()
        return {h.value for h in conn.harnesses}

    def _emit_presence(self, client_id: str, online: bool, generation: int) -> None:
        if self._event_bus is None:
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
                    "connected_clients": list(self._connections.keys()),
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
        self._next_generation += 1
        generation = self._next_generation
        conn = BridgeConnection(
            client_id=client_id,
            websocket=websocket,
            generation=generation,
            harnesses=list(harnesses),
            max_in_flight=max(1, int(max_in_flight)),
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
                await old.websocket.close(code=4001, reason="superseded_by_new_connection")
            except Exception:
                pass
        self._emit_presence(client_id, True, generation)
        return conn

    def unregister(self, client_id: str, generation: int) -> bool:
        current = self._connections.get(client_id)
        if current is None or current.generation != generation:
            return False
        del self._connections[client_id]
        self._emit_presence(client_id, False, generation)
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
            except Exception as exc:
                logger.warning("Failed sending frame to bridge %s (gen=%d): %s", client_id, conn.generation, exc)
                self.unregister(client_id, conn.generation)
                return False

    async def dispatch_frame(self, frame: DeliveryDispatchFrame, client_id: str) -> bool:
        return await self.send_frame(client_id, frame.model_dump(mode="json"))

    async def close_all(self) -> None:
        conns = list(self._connections.values())
        self._connections.clear()
        for conn in conns:
            try:
                await conn.websocket.close(code=1001, reason="server_shutdown")
            except Exception:
                pass


def create_bridge_router(
    *,
    db: ArtifactDatabase,
    clock: Clock,
    registry: LiveBridgeRegistry,
    event_bus: InMemoryEventBus,
    lease_ttl_ms: int,
) -> APIRouter:
    router = APIRouter(tags=["bridge"])

    @router.websocket("/api/v1/bridge/ws")
    async def bridge_websocket(websocket: WebSocket) -> None:
        await websocket.accept()
        authenticated_client_id = await authenticate_bridge_websocket(websocket, db)
        if not authenticated_client_id:
            err = BridgeErrorFrame(
                code=ErrorCode.UNAUTHORIZED.value,
                message="Invalid or missing bridge bearer token.",
            )
            try:
                await websocket.send_json(err.model_dump(mode="json"))
                await websocket.close(code=4401, reason="unauthorized")
            except Exception:
                pass
            return

        # Require bridge.hello as the first frame
        try:
            raw_hello = await asyncio.wait_for(websocket.receive_json(), timeout=15.0)
            hello = BridgeHelloFrame.model_validate(raw_hello)
        except TimeoutError:
            err = BridgeErrorFrame(
                code=ErrorCode.INVALID_REQUEST.value,
                message="Timed out waiting for bridge.hello.",
            )
            try:
                await websocket.send_json(err.model_dump(mode="json"))
                await websocket.close(code=4408, reason="hello_timeout")
            except Exception:
                pass
            return
        except (ValidationError, ValueError) as exc:
            err = BridgeErrorFrame(
                code=ErrorCode.INVALID_REQUEST.value,
                message=f"Invalid bridge.hello frame: {exc}",
            )
            try:
                await websocket.send_json(err.model_dump(mode="json"))
                await websocket.close(code=1008, reason="invalid_hello")
            except Exception:
                pass
            return
        except WebSocketDisconnect:
            return

        if hello.protocol_version != PROTOCOL_VERSION:
            err = BridgeErrorFrame(
                code=ErrorCode.INVALID_REQUEST.value,
                message=f"Unsupported protocol_version={hello.protocol_version}; expected {PROTOCOL_VERSION}.",
                req_id=hello.req_id,
            )
            await websocket.send_json(err.model_dump(mode="json"))
            await websocket.close(code=1008, reason="protocol_mismatch")
            return

        # Never trust hello.client_id over the authenticated credential.
        if hello.client_id != authenticated_client_id:
            err = BridgeErrorFrame(
                code=ErrorCode.CLIENT_ID_CONFLICT.value,
                message=(
                    f"hello.client_id {hello.client_id!r} does not match authenticated "
                    f"bridge credential {authenticated_client_id!r}."
                ),
                req_id=hello.req_id,
            )
            await websocket.send_json(err.model_dump(mode="json"))
            await websocket.close(code=4409, reason="client_id_conflict")
            return

        conn = await registry.register(
            authenticated_client_id,
            websocket,
            harnesses=hello.harnesses,
            max_in_flight=hello.max_in_flight,
        )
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

        # Wake the scheduler immediately so queued work dispatches on reconnect.
        event_bus.notify_scheduler()

        try:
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
                            reply = DeliveryHeartbeatOkFrame(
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
    async def bridge_get_event(event_id: str, request: Request) -> dict[str, Any]:
        client_id = await require_bridge_auth(request, db)
        return await db.get_bridge_event_status(event_id, client_id)

    @router.get("/api/v1/bridge/deliveries/{delivery_id}")
    async def bridge_get_delivery(delivery_id: str, request: Request) -> dict[str, Any]:
        client_id = await require_bridge_auth(request, db)
        return await db.get_bridge_delivery_status(delivery_id, client_id)

    @router.post("/api/v1/bridge/deliveries/{delivery_id}/heartbeat")
    async def http_heartbeat(
        delivery_id: str,
        body: BridgeHttpHeartbeatRequest,
        request: Request,
    ) -> dict[str, Any]:
        client_id = await require_bridge_auth(request, db)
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
        request: Request,
    ) -> dict[str, Any]:
        client_id = await require_bridge_auth(request, db)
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
        request: Request,
    ) -> dict[str, Any]:
        client_id = await require_bridge_auth(request, db)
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
        return {
            "ok": True,
            "delivery_id": delivery_id,
            "lease_id": body.lease_id,
            "status": res.status,
            "next_attempt_at_ms": res.next_attempt_at_ms,
        }

    return router
