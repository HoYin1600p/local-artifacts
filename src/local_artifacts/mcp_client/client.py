"""Async and sync HTTP clients for the local-artifacts agent REST API."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Self

import httpx

from local_artifacts.core.config import ClientConfig
from local_artifacts.core.models import (
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.mcp_client.client_base import (
    AckEventOptions,
    AsyncClientInitOptions,
    AsyncFromConfigOptions,
    GetArtifactOptions,
    ListArtifactsOptions,
    SyncClientInitOptions,
    SyncFromConfigOptions,
    UploadMediaOptions,
    _aiter_file_chunks,
    _BaseArtifactClient,
    _extract_ack_event_id,
    _iter_file_chunks,
    _RequestSpec,
    _sync_local_ack,
    guess_media_mime_and_name,
    parse_media_spec,
    substitute_media_placeholders,
)

__all__ = [
    "ArtifactClient",
    "SyncArtifactClient",
    "_BaseArtifactClient",
    "_RequestSpec",
    "guess_media_mime_and_name",
    "parse_media_spec",
    "substitute_media_placeholders",
]


class ArtifactClient(_BaseArtifactClient):
    """Async REST client for ``local-artifacts`` server agent endpoints."""

    def __init__(
        self,
        base_url: str,
        agent_token: str | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
        bridge_db_path: Path | None = None,
    ) -> None:
        options: AsyncClientInitOptions = {
            "timeout_sec": timeout_sec,
            "max_retries": max_retries,
            "retry_backoff_sec": retry_backoff_sec,
            "transport": transport,
            "bridge_db_path": bridge_db_path,
        }
        self._init_http_client(base_url, agent_token, options, httpx.AsyncClient)

    @classmethod
    def from_config(
        cls,
        config: ClientConfig | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        options: AsyncFromConfigOptions = {
            "timeout_sec": timeout_sec,
            "max_retries": max_retries,
            "retry_backoff_sec": retry_backoff_sec,
            "transport": transport,
        }
        return cls._build_from_config(config, options)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(self, spec: _RequestSpec) -> Any:
        upper_method, path, headers, json_body, params = self._prepare_request(spec)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    upper_method,
                    path,
                    headers=headers,
                    json=json_body,
                    params=params,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                delay = self._next_retry_delay(attempt)
                if delay is not None:
                    await asyncio.sleep(delay)
                    continue
                raise self._network_error(path, exc) from exc

            delay = self._next_retry_delay(attempt, response.status_code)
            if delay is not None:
                await asyncio.sleep(delay)
                continue

            return self._handle_response(response, path)

        raise self._exhausted_error("Request", last_exc)

    async def health(self, *, authenticated: bool = False) -> dict[str, Any]:
        return await self._send(self._spec_health(authenticated=authenticated))

    async def publish(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(self._spec_publish(req, idempotency_key=idempotency_key))

    async def _sync_local_ack_async(self, event_id: str | None) -> None:
        if event_id:
            await asyncio.to_thread(_sync_local_ack, event_id, self._bridge_db_path)

    async def update(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        res = await self._send(self._spec_update(artifact_id, req, idempotency_key=idempotency_key))
        await self._sync_local_ack_async(_extract_ack_event_id(req))
        return res

    async def reply(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        res = await self._send(self._spec_reply(artifact_id, req, idempotency_key=idempotency_key))
        await self._sync_local_ack_async(_extract_ack_event_id(req))
        return res

    async def get_artifact(
        self,
        artifact_id: str,
        *,
        include_html: bool = False,
        version: int | None = None,
        include_events: bool = True,
        events_limit: int = 20,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        options: GetArtifactOptions = {
            "include_html": include_html,
            "version": version,
            "include_events": include_events,
            "events_limit": events_limit,
            "event_id": event_id,
        }
        data = await self._send(self._spec_get_artifact(artifact_id, options))
        if event_id:
            ev = self._validate_event_ownership(artifact_id, event_id, await self.get_event(event_id))
            if isinstance(data, dict):
                data["requested_event"] = ev
        return data

    async def list_artifacts(
        self,
        *,
        lifecycle_status: str | None = None,
        workflow_status: str | None = None,
        harness: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        options: ListArtifactsOptions = {
            "lifecycle_status": lifecycle_status,
            "workflow_status": workflow_status,
            "harness": harness,
            "session_id": session_id,
            "limit": limit,
            "cursor": cursor,
        }
        return await self._send(self._spec_list_artifacts(options))

    async def get_event(self, event_id: str) -> dict[str, Any]:
        return await self._send(self._spec_get_event(event_id))

    async def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: str = "replied",
        artifact_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        options: AckEventOptions = {
            "note": note,
            "status": status,
            "artifact_id": artifact_id,
            "idempotency_key": idempotency_key,
        }
        res = await self._send(self._spec_ack_event(event_id, options))
        await self._sync_local_ack_async(event_id)
        return res

    async def close_artifact(
        self,
        artifact_id: str,
        *,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            self._spec_close_artifact(artifact_id, reason=reason, idempotency_key=idempotency_key)
        )

    async def delete_artifact(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            self._spec_delete_artifact(artifact_id, idempotency_key=idempotency_key)
        )

    async def reserve_artifact(
        self,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(self._spec_reserve_artifact(idempotency_key=idempotency_key))

    async def delete_reservation(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            self._spec_delete_reservation(artifact_id, idempotency_key=idempotency_key)
        )

    async def upload_media(
        self,
        artifact_id: str,
        file_path: str | Path,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        options: UploadMediaOptions = {
            "filename": filename,
            "content_type": content_type,
            "idempotency_key": idempotency_key,
        }
        resolved, path, headers = self._prepare_upload_target(artifact_id, file_path, options)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            stream = _aiter_file_chunks(resolved)
            try:
                response = await self._client.request(
                    "POST",
                    path,
                    headers=headers,
                    content=stream,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                delay = self._next_retry_delay(attempt)
                if delay is not None:
                    await asyncio.sleep(delay)
                    continue
                raise self._network_error(path, exc) from exc
            finally:
                await stream.aclose()

            delay = self._next_retry_delay(attempt, response.status_code)
            if delay is not None:
                await asyncio.sleep(delay)
                continue

            return self._handle_response(response, path)

        raise self._exhausted_error("Media upload", last_exc)

    async def list_media(self, artifact_id: str) -> dict[str, Any]:
        return await self._send(self._spec_list_media(artifact_id))

    async def delete_media(
        self,
        artifact_id: str,
        media_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._send(
            self._spec_delete_media(artifact_id, media_id, idempotency_key=idempotency_key)
        )

    async def _upload_validated_media(
        self,
        artifact_id: str,
        validated: list[tuple[str, Path, str, str]],
    ) -> dict[str, str]:
        replacements: dict[str, str] = {}
        for alias, path, mime_type, display_name in validated:
            uploaded = await self.upload_media(
                artifact_id,
                path,
                filename=display_name,
                content_type=mime_type,
            )
            self._record_uploaded_media(replacements, alias, display_name, uploaded)
        return replacements

    async def publish_with_media(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model, validated = self._prepare_publish_media(req, media_specs)
        if validated is None:
            return await self.publish(model, idempotency_key=idempotency_key)
        reservation = await self.reserve_artifact()
        reserved_id = str(reservation["artifact_id"])
        try:
            replacements = await self._upload_validated_media(reserved_id, validated)
            final_req = self._finalize_publish_media(model, reserved_id, replacements)
            return await self.publish(final_req, idempotency_key=idempotency_key)
        except Exception:
            with contextlib.suppress(Exception):
                await self.delete_reservation(reserved_id)
            raise

    async def update_with_media(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model, validated = self._prepare_update_media(req, media_specs)
        if validated is None:
            return await self.update(artifact_id, model, idempotency_key=idempotency_key)
        replacements = await self._upload_validated_media(artifact_id, validated)
        final_req = self._finalize_update_media(model, replacements)
        return await self.update(artifact_id, final_req, idempotency_key=idempotency_key)


class SyncArtifactClient(_BaseArtifactClient):
    """Synchronous REST client mirroring :class:`ArtifactClient`."""

    def __init__(
        self,
        base_url: str,
        agent_token: str | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.BaseTransport | None = None,
        bridge_db_path: Path | None = None,
    ) -> None:
        options: SyncClientInitOptions = {
            "timeout_sec": timeout_sec,
            "max_retries": max_retries,
            "retry_backoff_sec": retry_backoff_sec,
            "transport": transport,
            "bridge_db_path": bridge_db_path,
        }
        self._init_http_client(base_url, agent_token, options, httpx.Client)

    @classmethod
    def from_config(
        cls,
        config: ClientConfig | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.BaseTransport | None = None,
    ) -> Self:
        options: SyncFromConfigOptions = {
            "timeout_sec": timeout_sec,
            "max_retries": max_retries,
            "retry_backoff_sec": retry_backoff_sec,
            "transport": transport,
        }
        return cls._build_from_config(config, options)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _send(self, spec: _RequestSpec) -> Any:
        upper_method, path, headers, json_body, params = self._prepare_request(spec)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.request(
                    upper_method,
                    path,
                    headers=headers,
                    json=json_body,
                    params=params,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                delay = self._next_retry_delay(attempt)
                if delay is not None:
                    time.sleep(delay)
                    continue
                raise self._network_error(path, exc) from exc

            delay = self._next_retry_delay(attempt, response.status_code)
            if delay is not None:
                time.sleep(delay)
                continue

            return self._handle_response(response, path)

        raise self._exhausted_error("Request", last_exc)

    def health(self, *, authenticated: bool = False) -> dict[str, Any]:
        return self._send(self._spec_health(authenticated=authenticated))

    def publish(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(self._spec_publish(req, idempotency_key=idempotency_key))

    def update(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        res = self._send(self._spec_update(artifact_id, req, idempotency_key=idempotency_key))
        _sync_local_ack(_extract_ack_event_id(req), self._bridge_db_path)
        return res

    def reply(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        res = self._send(self._spec_reply(artifact_id, req, idempotency_key=idempotency_key))
        _sync_local_ack(_extract_ack_event_id(req), self._bridge_db_path)
        return res

    def get_artifact(
        self,
        artifact_id: str,
        *,
        include_html: bool = False,
        version: int | None = None,
        include_events: bool = True,
        events_limit: int = 20,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        options: GetArtifactOptions = {
            "include_html": include_html,
            "version": version,
            "include_events": include_events,
            "events_limit": events_limit,
            "event_id": event_id,
        }
        data = self._send(self._spec_get_artifact(artifact_id, options))
        if event_id:
            ev = self._validate_event_ownership(artifact_id, event_id, self.get_event(event_id))
            if isinstance(data, dict):
                data["requested_event"] = ev
        return data

    def list_artifacts(
        self,
        *,
        lifecycle_status: str | None = None,
        workflow_status: str | None = None,
        harness: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        options: ListArtifactsOptions = {
            "lifecycle_status": lifecycle_status,
            "workflow_status": workflow_status,
            "harness": harness,
            "session_id": session_id,
            "limit": limit,
            "cursor": cursor,
        }
        return self._send(self._spec_list_artifacts(options))

    def get_event(self, event_id: str) -> dict[str, Any]:
        return self._send(self._spec_get_event(event_id))

    def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: str = "replied",
        artifact_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        options: AckEventOptions = {
            "note": note,
            "status": status,
            "artifact_id": artifact_id,
            "idempotency_key": idempotency_key,
        }
        res = self._send(self._spec_ack_event(event_id, options))
        _sync_local_ack(event_id, self._bridge_db_path)
        return res

    def close_artifact(
        self,
        artifact_id: str,
        *,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(
            self._spec_close_artifact(artifact_id, reason=reason, idempotency_key=idempotency_key)
        )

    def delete_artifact(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(
            self._spec_delete_artifact(artifact_id, idempotency_key=idempotency_key)
        )

    def reserve_artifact(
        self,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(self._spec_reserve_artifact(idempotency_key=idempotency_key))

    def delete_reservation(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(
            self._spec_delete_reservation(artifact_id, idempotency_key=idempotency_key)
        )

    def upload_media(
        self,
        artifact_id: str,
        file_path: str | Path,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        options: UploadMediaOptions = {
            "filename": filename,
            "content_type": content_type,
            "idempotency_key": idempotency_key,
        }
        resolved, path, headers = self._prepare_upload_target(artifact_id, file_path, options)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            stream = _iter_file_chunks(resolved)
            try:
                response = self._client.request(
                    "POST",
                    path,
                    headers=headers,
                    content=stream,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                delay = self._next_retry_delay(attempt)
                if delay is not None:
                    time.sleep(delay)
                    continue
                raise self._network_error(path, exc) from exc
            finally:
                close_fn = getattr(stream, "close", None)
                if callable(close_fn):
                    close_fn()

            delay = self._next_retry_delay(attempt, response.status_code)
            if delay is not None:
                time.sleep(delay)
                continue

            return self._handle_response(response, path)

        raise self._exhausted_error("Media upload", last_exc)

    def list_media(self, artifact_id: str) -> dict[str, Any]:
        return self._send(self._spec_list_media(artifact_id))

    def delete_media(
        self,
        artifact_id: str,
        media_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._send(
            self._spec_delete_media(artifact_id, media_id, idempotency_key=idempotency_key)
        )

    def _upload_validated_media(
        self,
        artifact_id: str,
        validated: list[tuple[str, Path, str, str]],
    ) -> dict[str, str]:
        replacements: dict[str, str] = {}
        for alias, path, mime_type, display_name in validated:
            uploaded = self.upload_media(
                artifact_id,
                path,
                filename=display_name,
                content_type=mime_type,
            )
            self._record_uploaded_media(replacements, alias, display_name, uploaded)
        return replacements

    def publish_with_media(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model, validated = self._prepare_publish_media(req, media_specs)
        if validated is None:
            return self.publish(model, idempotency_key=idempotency_key)
        reservation = self.reserve_artifact()
        reserved_id = str(reservation["artifact_id"])
        try:
            replacements = self._upload_validated_media(reserved_id, validated)
            final_req = self._finalize_publish_media(model, reserved_id, replacements)
            return self.publish(final_req, idempotency_key=idempotency_key)
        except Exception:
            with contextlib.suppress(Exception):
                self.delete_reservation(reserved_id)
            raise

    def update_with_media(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model, validated = self._prepare_update_media(req, media_specs)
        if validated is None:
            return self.update(artifact_id, model, idempotency_key=idempotency_key)
        replacements = self._upload_validated_media(artifact_id, validated)
        final_req = self._finalize_update_media(model, replacements)
        return self.update(artifact_id, final_req, idempotency_key=idempotency_key)
