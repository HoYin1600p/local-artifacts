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
    ArtifactMediaListResponse,
    ArtifactMediaRecord,
    ArtifactSummary,
    CloseArtifactRequest,
    EventRecord,
    PublishArtifactRequest,
    RegisterBridgeClientRequest,
    ReplyArtifactRequest,
    ReserveArtifactResponse,
    UpdateArtifactRequest,
)
from local_artifacts.core.security import validate_safe_identifier
from local_artifacts.server.auth import (
    is_any_valid_bearer,
    require_admin_auth,
    resolve_agent_identity,
)
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.media_store import MediaStore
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
    media_store: MediaStore | None = None,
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

    @agent_router.post("/artifacts/reserve", response_model=ReserveArtifactResponse, status_code=201)
    async def reserve_artifact(
        identity: AgentIdentity,
    ) -> ReserveArtifactResponse:
        actor, scoped_cid = identity
        owner_client_id = scoped_cid or "global"
        return await db.reserve_artifact_id(
            owner_client_id=owner_client_id,
            actor=actor,
        )

    @agent_router.delete("/artifacts/reserve/{artifact_id}")
    async def delete_artifact_reservation(
        artifact_id: str,
        identity: AgentIdentity,
    ) -> dict[str, Any]:
        _actor, scoped_cid = identity
        deleted = await db.delete_reservation(
            artifact_id,
            scoped_client_id=scoped_cid,
        )
        return {"ok": True, "artifact_id": artifact_id, "deleted": deleted}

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

    @agent_router.post(
        "/artifacts/{artifact_id}/media",
        response_model=ArtifactMediaRecord,
        status_code=201,
    )
    async def upload_artifact_media(
        artifact_id: str,
        request: Request,
        response: Response,
        identity: AgentIdentity,
        filename: Annotated[str | None, Query()] = None,
    ) -> ArtifactMediaRecord:
        actor, scoped_cid = identity
        owner = await db.check_media_target_owner(artifact_id)
        _assert_client_scope(scoped_cid, owner)

        idem_key = _idempotency_key(request)
        raw_cl = (request.headers.get("Content-Length") or "").strip()
        content_length: int | None = None
        if raw_cl:
            try:
                content_length = int(raw_cl)
            except ValueError as exc:
                raise LocalArtifactsError(
                    ErrorCode.INVALID_REQUEST,
                    "Invalid Content-Length header.",
                ) from exc
            if content_length < 0:
                raise LocalArtifactsError(
                    ErrorCode.INVALID_REQUEST,
                    "Content-Length must be non-negative.",
                )
            if content_length > config.max_media_bytes:
                raise LocalArtifactsError(
                    ErrorCode.PAYLOAD_TOO_LARGE,
                    f"Media upload exceeds maximum allowed size of {config.max_media_bytes} bytes.",
                )

        art_bytes, art_count, total_bytes = await db.get_media_quota_usage(artifact_id)
        if idem_key is None:
            if art_count >= config.max_artifact_media_count:
                raise LocalArtifactsError(
                    ErrorCode.MEDIA_QUOTA_EXCEEDED,
                    f"Artifact media count limit ({config.max_artifact_media_count}) reached.",
                )
            if content_length is not None:
                if art_bytes + content_length > config.max_artifact_media_bytes:
                    raise LocalArtifactsError(
                        ErrorCode.MEDIA_QUOTA_EXCEEDED,
                        f"Upload would exceed per-artifact media limit ({config.max_artifact_media_bytes} bytes).",
                    )
                if total_bytes + content_length > config.max_total_media_bytes:
                    raise LocalArtifactsError(
                        ErrorCode.MEDIA_QUOTA_EXCEEDED,
                        f"Upload would exceed global media limit ({config.max_total_media_bytes} bytes).",
                    )
            elif art_bytes >= config.max_artifact_media_bytes or total_bytes >= config.max_total_media_bytes:
                raise LocalArtifactsError(
                    ErrorCode.MEDIA_QUOTA_EXCEEDED,
                    "Media storage quota exceeded.",
                )

        store = media_store if media_store is not None else request.app.state.media_store
        raw_filename = (
            (request.headers.get("X-Media-Filename") or "").strip()
            or (filename or "").strip()
            or "media"
        )
        content_type = (request.headers.get("Content-Type") or "").strip()

        staged = await store.stage_upload_stream(
            artifact_id,
            request.stream(),
            filename=raw_filename,
            content_type=content_type,
            max_bytes=config.max_media_bytes,
            clock=clock,
        )
        try:
            record, replayed = await db.insert_artifact_media(
                staged,
                public_base_url=config.public_base_url,
                actor=actor,
                scoped_client_id=scoped_cid,
                max_artifact_bytes=config.max_artifact_media_bytes,
                max_artifact_count=config.max_artifact_media_count,
                max_total_bytes=config.max_total_media_bytes,
                idempotency_key=idem_key,
            )
        except BaseException:
            await store.coordinator.remove_file_safe(staged.tmp_path)
            raise

        if replayed:
            await store.coordinator.remove_file_safe(staged.tmp_path)
            response.status_code = 200
            response.headers["X-Idempotency-Replayed"] = "true"
        return record

    @agent_router.get("/artifacts/{artifact_id}/media", response_model=ArtifactMediaListResponse)
    async def list_artifact_media(
        artifact_id: str,
        identity: AgentIdentity,
    ) -> ArtifactMediaListResponse:
        _actor, scoped_cid = identity
        if scoped_cid is not None:
            owner = await db.check_media_target_owner(artifact_id)
            _assert_client_scope(scoped_cid, owner)
        return await db.list_artifact_media(
            artifact_id,
            public_base_url=config.public_base_url,
        )

    @agent_router.delete("/artifacts/{artifact_id}/media/{media_id}")
    async def delete_artifact_media(
        artifact_id: str,
        media_id: str,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> dict[str, Any]:
        actor, scoped_cid = identity
        replayed = await db.delete_artifact_media_with_replay(
            artifact_id,
            media_id,
            actor=actor,
            scoped_client_id=scoped_cid,
            idempotency_key=_idempotency_key(request),
        )
        if replayed:
            response.headers["X-Idempotency-Replayed"] = "true"
        return {"ok": True, "artifact_id": artifact_id, "media_id": media_id, "deleted": True}

    @agent_router.delete("/artifacts/{artifact_id}")
    async def delete_artifact(
        artifact_id: str,
        request: Request,
        response: Response,
        identity: AgentIdentity,
    ) -> dict[str, Any]:
        actor, scoped_cid = identity
        replayed = await db.delete_artifact_with_replay(
            artifact_id,
            actor=actor,
            scoped_client_id=scoped_cid,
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
        try:
            client_id = validate_safe_identifier(
                client_id,
                field_name="client_id",
                allow_empty=False,
            )
        except ValueError as exc:
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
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
