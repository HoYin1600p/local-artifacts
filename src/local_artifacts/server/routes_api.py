"""Agent and Admin REST API routes (/api/v1/...)."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Query, Request, Response

from local_artifacts.core.clock import Clock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import (
    SDK_VERSION,
    Harness,
    LifecycleStatus,
    WorkflowStatus,
)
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
from local_artifacts.server.auth import require_admin_auth, require_agent_auth
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.routes_bridge import LiveBridgeRegistry


def _idempotency_key(request: Request) -> str | None:
    raw = (request.headers.get("Idempotency-Key") or "").strip()
    return raw or None


def create_api_router(
    *,
    config: ServerConfig,
    clock: Clock,
    db: ArtifactDatabase,
    registry: LiveBridgeRegistry,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["api"])

    @router.get("/health")
    async def health() -> dict[str, Any]:
        cursor = await db.current_cursor()
        return {
            "ok": True,
            "version": SDK_VERSION,
            "sqlite_version": sqlite3.sqlite_version,
            "connected_bridges": registry.connected_clients(),
            "stream_cursor": cursor,
            "server_time_ms": clock.now_ms(),
        }

    @router.post("/artifacts", response_model=ArtifactSummary, status_code=201)
    async def publish_artifact(
        body: PublishArtifactRequest,
        request: Request,
        response: Response,
    ) -> ArtifactSummary:
        actor = require_agent_auth(request, config)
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

    @router.patch("/artifacts/{artifact_id}", response_model=ArtifactSummary)
    async def update_artifact(
        artifact_id: str,
        body: UpdateArtifactRequest,
        request: Request,
        response: Response,
    ) -> ArtifactSummary:
        actor = require_agent_auth(request, config)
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

    @router.post("/artifacts/{artifact_id}/reply", response_model=ArtifactSummary)
    async def reply_to_artifact(
        artifact_id: str,
        body: ReplyArtifactRequest,
        request: Request,
        response: Response,
    ) -> ArtifactSummary:
        actor = require_agent_auth(request, config)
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

    @router.get("/artifacts", response_model=ArtifactListResponse)
    async def list_artifacts(
        request: Request,
        lifecycle_status: LifecycleStatus | None = Query(default=None),
        workflow_status: WorkflowStatus | None = Query(default=None),
        harness: Harness | None = Query(default=None),
        session_id: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
        cursor: str | None = Query(default=None),
    ) -> ArtifactListResponse:
        require_agent_auth(request, config)
        return await db.list_artifacts(
            public_base_url=config.public_base_url,
            lifecycle_status=lifecycle_status,
            workflow_status=workflow_status,
            harness=harness,
            session_id=session_id,
            limit=limit,
            cursor=cursor,
        )

    @router.get("/artifacts/{artifact_id}", response_model=ArtifactFullResponse)
    async def get_artifact(
        artifact_id: str,
        request: Request,
        include_html: bool = Query(default=False),
        version: int | None = Query(default=None, ge=1),
        include_events: bool = Query(default=True),
        events_limit: int = Query(default=20, ge=0, le=200),
    ) -> ArtifactFullResponse:
        require_agent_auth(request, config)
        return await db.get_artifact(
            artifact_id,
            public_base_url=config.public_base_url,
            include_html=include_html,
            version=version,
            include_events=include_events,
            events_limit=events_limit,
        )

    @router.get("/events/{event_id}", response_model=EventRecord)
    async def get_event(event_id: str, request: Request) -> EventRecord:
        require_agent_auth(request, config)
        return await db.get_event(event_id)

    @router.post("/events/{event_id}/ack", response_model=ArtifactSummary)
    async def ack_event(
        event_id: str,
        body: AckEventRequest,
        request: Request,
        artifact_id: str | None = Query(default=None),
    ) -> ArtifactSummary:
        actor = require_agent_auth(request, config)
        return await db.ack_event(
            event_id,
            note=body.note,
            status=body.status,
            artifact_id=artifact_id,
            actor=actor,
        )

    @router.post("/artifacts/{artifact_id}/close", response_model=ArtifactSummary)
    async def close_artifact(
        artifact_id: str,
        body: CloseArtifactRequest,
        request: Request,
        response: Response,
    ) -> ArtifactSummary:
        actor = require_agent_auth(request, config)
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

    @router.delete("/artifacts/{artifact_id}")
    async def delete_artifact(artifact_id: str, request: Request) -> dict[str, Any]:
        actor = require_agent_auth(request, config)
        await db.delete_artifact(artifact_id, actor=actor)
        return {"ok": True, "artifact_id": artifact_id}

    @router.post("/admin/bridge-clients", status_code=201)
    async def register_bridge_client(
        body: RegisterBridgeClientRequest,
        request: Request,
    ) -> dict[str, Any]:
        require_admin_auth(request, config)
        client_id, token = await db.register_bridge_client(body.client_id, body.token)
        return {"ok": True, "client_id": client_id, "token": token}

    return router
