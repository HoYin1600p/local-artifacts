"""Agent and Admin REST API routes (/api/v1/...)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.routing import APIRoute

from local_artifacts import __version__
from local_artifacts.core.clock import Clock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import (
    ErrorCode,
    Harness,
    LifecycleStatus,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    AckEventRequest,
    ArtifactFullResponse,
    ArtifactListResponse,
    ArtifactSummary,
    CloseArtifactRequest,
    EventRecord,
    PublishArtifactRequest,
    RegisterBridgeClientRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.server.auth import (
    is_any_valid_bearer,
    require_admin_auth,
    resolve_agent_identity,
)
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.routes_bridge import LiveBridgeRegistry


def _idempotency_key(request: Request) -> str | None:
    raw = (request.headers.get("Idempotency-Key") or "").strip()
    return raw or None


def _assert_client_scope(scoped_client_id: str | None, owner_client_id: str) -> None:
    if scoped_client_id is not None and owner_client_id != scoped_client_id:
        raise LocalArtifactsError(
            ErrorCode.FORBIDDEN_USER,
            "Client-scoped agent token is not permitted to access another client's artifact.",
        )


def _make_agent_auth_route_class(
    config: ServerConfig,
    db: ArtifactDatabase,
) -> type[APIRoute]:
    class AgentAuthAPIRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Any]:
            original = super().get_route_handler()

            async def custom_handler(request: Request) -> Any:
                # Reject unauthorized agent requests BEFORE FastAPI buffers/parses body.
                actor, scoped_cid = await resolve_agent_identity(request, config, db)
                request.state.agent_identity = (actor, scoped_cid)
                return await original(request)

            return custom_handler

    return AgentAuthAPIRoute


def _make_admin_auth_route_class(config: ServerConfig) -> type[APIRoute]:
    class AdminAuthAPIRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Any]:
            original = super().get_route_handler()

            async def custom_handler(request: Request) -> Any:
                # Reject unauthorized admin requests BEFORE FastAPI buffers/parses body.
                actor = require_admin_auth(request, config)
                request.state.admin_actor = actor
                return await original(request)

            return custom_handler

    return AdminAuthAPIRoute


async def get_agent_identity(request: Request) -> tuple[str, str | None]:
    ident = getattr(request.state, "agent_identity", None)
    if ident is not None:
        return ident
    return await resolve_agent_identity(request, request.app.state.config, request.app.state.db)


async def get_admin_actor(request: Request) -> str:
    actor = getattr(request.state, "admin_actor", None)
    if actor is not None:
        return str(actor)
    return require_admin_auth(request, request.app.state.config)


AgentIdentity = Annotated[tuple[str, str | None], Depends(get_agent_identity)]
AdminActor = Annotated[str, Depends(get_admin_actor)]


def create_api_router(
    *,
    config: ServerConfig,
    clock: Clock,
    db: ArtifactDatabase,
    registry: LiveBridgeRegistry,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["api"])
    agent_router = APIRouter(route_class=_make_agent_auth_route_class(config, db))
    admin_router = APIRouter(route_class=_make_admin_auth_route_class(config))

    @router.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        base: dict[str, Any] = {
            "ok": True,
            "version": __version__,
        }
        if await is_any_valid_bearer(request, config, db):
            base.update(
                {
                    "sqlite_version": sqlite3.sqlite_version,
                    "connected_bridges": registry.connected_clients(),
                    "stream_cursor": await db.current_cursor(),
                    "server_time_ms": clock.now_ms(),
                }
            )
        return base

    @agent_router.post("/artifacts", response_model=ArtifactSummary, status_code=201)
    async def publish_artifact(
        body: PublishArtifactRequest,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> ArtifactSummary:
        actor, scoped_cid = identity
        _assert_client_scope(scoped_cid, body.origin_client_id.strip())
        summary, replayed = await db.publish_artifact(
            body,
            public_base_url=config.public_base_url,
            actor=actor,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.status_code = 200
            response.headers["X-Idempotency-Replayed"] = "true"
        return summary

    @agent_router.patch("/artifacts/{artifact_id}", response_model=ArtifactSummary)
    async def update_artifact(
        artifact_id: str,
        body: UpdateArtifactRequest,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> ArtifactSummary:
        actor, scoped_cid = identity
        if scoped_cid is not None:
            _assert_client_scope(scoped_cid, await db.get_artifact_owner(artifact_id))
        summary, replayed = await db.update_artifact(
            artifact_id,
            body,
            public_base_url=config.public_base_url,
            actor=actor,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return summary

    @agent_router.post("/artifacts/{artifact_id}/reply", response_model=ArtifactSummary)
    async def reply_to_artifact(
        artifact_id: str,
        body: ReplyArtifactRequest,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> ArtifactSummary:
        actor, scoped_cid = identity
        if scoped_cid is not None:
            _assert_client_scope(scoped_cid, await db.get_artifact_owner(artifact_id))
        summary, replayed = await db.reply_to_artifact(
            artifact_id,
            body,
            public_base_url=config.public_base_url,
            actor=actor,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return summary

    @agent_router.get("/artifacts", response_model=ArtifactListResponse)
    async def list_artifacts(
        identity: AgentIdentity,
        lifecycle_status: Annotated[LifecycleStatus | None, Query()] = None,
        workflow_status: Annotated[WorkflowStatus | None, Query()] = None,
        harness: Annotated[Harness | None, Query()] = None,
        session_id: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        cursor: Annotated[str | None, Query()] = None,
    ) -> ArtifactListResponse:
        _actor, scoped_cid = identity
        return await db.list_artifacts(
            public_base_url=config.public_base_url,
            lifecycle_status=lifecycle_status,
            workflow_status=workflow_status,
            harness=harness,
            session_id=session_id,
            origin_client_id=scoped_cid,
            limit=limit,
            cursor=cursor,
        )

    @agent_router.get("/artifacts/{artifact_id}", response_model=ArtifactFullResponse)
    async def get_artifact(
        artifact_id: str,
        identity: AgentIdentity,
        include_html: Annotated[bool, Query()] = False,
        version: Annotated[int | None, Query(ge=1)] = None,
        include_events: Annotated[bool, Query()] = True,
        events_limit: Annotated[int, Query(ge=0, le=200)] = 20,
    ) -> ArtifactFullResponse:
        _actor, scoped_cid = identity
        if scoped_cid is not None:
            _assert_client_scope(scoped_cid, await db.get_artifact_owner(artifact_id))
        return await db.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=include_html,
            version=version,
            include_events=include_events,
            events_limit=events_limit,
        )

    @agent_router.get("/events/{event_id}", response_model=EventRecord)
    async def get_event(
        event_id: str,
        identity: AgentIdentity,
    ) -> EventRecord:
        _actor, scoped_cid = identity
        if scoped_cid is not None:
            _ev_art_id, owner = await db.get_event_owner(event_id)
            _assert_client_scope(scoped_cid, owner)
        return await db.get_event(event_id)

    @agent_router.post("/events/{event_id}/ack", response_model=ArtifactSummary)
    async def ack_event(
        event_id: str,
        body: AckEventRequest,
        request: Request,
        response: Response,
        identity: AgentIdentity,
        artifact_id: Annotated[str | None, Query()] = None,
    ) -> ArtifactSummary:
        actor, scoped_cid = identity
        if scoped_cid is not None:
            _ev_art_id, owner = await db.get_event_owner(event_id)
            _assert_client_scope(scoped_cid, owner)
        summary, replayed = await db.ack_event_with_replay(
            event_id,
            note=body.note,
            status=body.status,
            artifact_id=artifact_id,
            actor=actor,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return summary

    @agent_router.post("/artifacts/{artifact_id}/close", response_model=ArtifactSummary)
    async def close_artifact(
        artifact_id: str,
        body: CloseArtifactRequest,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> ArtifactSummary:
        actor, scoped_cid = identity
        if scoped_cid is not None:
            _assert_client_scope(scoped_cid, await db.get_artifact_owner(artifact_id))
        summary, replayed = await db.archive_artifact(
            artifact_id,
            archived=True,
            public_base_url=config.public_base_url,
            actor=actor,
            reason=body.reason,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return summary

    @agent_router.delete("/artifacts/{artifact_id}")
    async def delete_artifact(
        artifact_id: str,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> dict[str, Any]:
        actor, scoped_cid = identity
        if scoped_cid is not None:
            _assert_client_scope(scoped_cid, await db.get_artifact_owner(artifact_id))
        replayed = await db.delete_artifact_with_replay(
            artifact_id,
            actor=actor,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return {"ok": True, "artifact_id": artifact_id, "deleted": True}

    @admin_router.post("/admin/bridge-clients", status_code=201)
    async def register_bridge_client(
        body: RegisterBridgeClientRequest,
        _admin: AdminActor,
    ) -> dict[str, Any]:
        client_id, token = await db.register_bridge_client(
            body.client_id,
            body.token,
            agent_token=body.agent_token,
        )
        disconnected = await registry.disconnect(
            client_id, code=4401, reason="credential_rotated"
        )
        failed_leases = await db.fail_in_flight_leases_for_client(
            client_id, reason="credential_rotated"
        )
        return {
            "ok": True,
            "client_id": client_id,
            "token": token,
            "disconnected": disconnected,
            "failed_leases": len(failed_leases),
        }

    @admin_router.post("/admin/bridge-clients/{client_id}/revoke")
    async def revoke_bridge_client(
        client_id: str,
        _admin: AdminActor,
    ) -> dict[str, Any]:
        revoked = await db.revoke_bridge_client(client_id)
        disconnected = await registry.disconnect(
            client_id, code=4401, reason="credential_rotated"
        )
        failed_leases = await db.fail_in_flight_leases_for_client(
            client_id, reason="credential_revoked"
        )
        return {
            "ok": True,
            "client_id": client_id,
            "revoked": revoked,
            "disconnected": disconnected,
            "failed_leases": len(failed_leases),
        }

    router.include_router(agent_router)
    router.include_router(admin_router)
    return router
