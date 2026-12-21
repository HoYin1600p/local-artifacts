"""Async and sync HTTP clients for the local-artifacts agent REST API."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote

import httpx

from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import ErrorCode
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    AckEventRequest,
    CloseArtifactRequest,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.core.security import generate_id

RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def _status_to_error_code(status_code: int) -> ErrorCode:
    if status_code == 400:
        return ErrorCode.INVALID_REQUEST
    if status_code == 401:
        return ErrorCode.UNAUTHORIZED
    if status_code == 403:
        return ErrorCode.FORBIDDEN_USER
    if status_code == 404:
        return ErrorCode.ARTIFACT_NOT_FOUND
    if status_code == 409:
        return ErrorCode.STATE_CONFLICT
    if status_code == 410:
        return ErrorCode.STREAM_CURSOR_EXPIRED
    if status_code == 413:
        return ErrorCode.PAYLOAD_TOO_LARGE
    if status_code == 422:
        return ErrorCode.INVALID_REQUEST
    if status_code == 429:
        return ErrorCode.RATE_LIMITED
    return ErrorCode.INTERNAL_ERROR


def _parse_error_response(response: httpx.Response) -> LocalArtifactsError:
    status_code = response.status_code
    try:
        body = response.json()
    except ValueError:
        text = (response.text or "").strip()[:400]
        return LocalArtifactsError(
            _status_to_error_code(status_code),
            f"HTTP {status_code}: {text or response.reason_phrase}",
            status_code=status_code,
        )

    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        raw_code = str(err.get("code") or "")
        try:
            code = ErrorCode(raw_code)
        except ValueError:
            code = _status_to_error_code(status_code)
        message = str(err.get("message") or response.reason_phrase or f"HTTP {status_code}")
        details = err.get("details") if isinstance(err.get("details"), dict) else {}
        return LocalArtifactsError(code, message, status_code=status_code, details=details)

    detail = body.get("detail") if isinstance(body, dict) else None
    msg = str(detail) if detail else f"HTTP {status_code}: {response.reason_phrase}"
    return LocalArtifactsError(_status_to_error_code(status_code), msg, status_code=status_code)


def _model_to_dict(payload: Any) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(mode="json", exclude_none=True)
    if isinstance(payload, dict):
        return dict(payload)
    raise TypeError(f"Expected Pydantic model or dict, got {type(payload).__name__}")


def _build_headers(agent_token: str, idempotency_key: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if agent_token:
        headers["Authorization"] = f"Bearer {agent_token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _artifact_path(artifact_id: str, suffix: str = "") -> str:
    return f"/api/v1/artifacts/{quote(artifact_id, safe='')}{suffix}"


def _event_path(event_id: str, suffix: str = "") -> str:
    return f"/api/v1/events/{quote(event_id, safe='')}{suffix}"


def _backoff_seconds(base_sec: float, attempt: int) -> float:
    return min(base_sec * (2**attempt), 4.0)


def _filter_params(raw: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if v is not None and v != ""}


class ArtifactClient:
    """Async REST client for ``local-artifacts`` server agent endpoints."""

    def __init__(
        self,
        base_url: str,
        agent_token: str = "",
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.agent_token = agent_token
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_sec,
            transport=transport,
        )

    @classmethod
    def from_config(
        cls,
        config: ClientConfig | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> ArtifactClient:
        cfg = config or ClientConfig.load()
        return cls(
            cfg.server_url,
            cfg.agent_token,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            transport=transport,
        )

    async def __aenter__(self) -> ArtifactClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        upper_method = method.upper()
        idem_key = idempotency_key
        if upper_method in MUTATING_METHODS and not idem_key:
            idem_key = generate_id("idem", 12)
        headers = _build_headers(self.agent_token, idem_key if upper_method in MUTATING_METHODS else None)

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self._client.request(
                    upper_method,
                    path,
                    headers=headers,
                    json=json_body,
                    params=_filter_params(params) if params else None,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                    continue
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Network error contacting {self.base_url}{path}: {exc}",
                    status_code=503,
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                await asyncio.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                continue

            if response.status_code >= 400:
                raise _parse_error_response(response)

            if response.status_code == 204 or not response.content:
                return {"ok": True}
            try:
                return response.json()
            except ValueError as exc:
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Invalid JSON response from {self.base_url}{path}",
                    status_code=response.status_code,
                ) from exc

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Request failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "/api/v1/health")

    async def publish(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, PublishArtifactRequest) else PublishArtifactRequest(**req)
        return await self._request(
            "POST",
            "/api/v1/artifacts",
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    async def update(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, UpdateArtifactRequest) else UpdateArtifactRequest(**req)
        return await self._request(
            "PATCH",
            _artifact_path(artifact_id),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    async def reply(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, ReplyArtifactRequest) else ReplyArtifactRequest(**req)
        return await self._request(
            "POST",
            _artifact_path(artifact_id, "/reply"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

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
        params: dict[str, Any] = {
            "include_html": str(bool(include_html)).lower(),
            "include_events": str(bool(include_events)).lower(),
            "events_limit": int(events_limit),
        }
        if version is not None:
            params["version"] = int(version)
        data = await self._request("GET", _artifact_path(artifact_id), params=params)
        if event_id:
            ev = await self.get_event(event_id)
            if isinstance(ev, dict) and ev.get("artifact_id") and ev["artifact_id"] != artifact_id:
                raise LocalArtifactsError(
                    ErrorCode.EVENT_NOT_FOUND,
                    f"Event {event_id!r} does not belong to artifact {artifact_id!r}.",
                    status_code=404,
                )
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
        return await self._request(
            "GET",
            "/api/v1/artifacts",
            params={
                "lifecycle_status": lifecycle_status,
                "workflow_status": workflow_status,
                "harness": harness,
                "session_id": session_id,
                "limit": int(limit),
                "cursor": cursor,
            },
        )

    async def get_event(self, event_id: str) -> dict[str, Any]:
        return await self._request("GET", _event_path(event_id))

    async def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: str = "replied",
        artifact_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = AckEventRequest(note=note, status=status)  # type: ignore[arg-type]
        params = {"artifact_id": artifact_id} if artifact_id else None
        return await self._request(
            "POST",
            _event_path(event_id, "/ack"),
            json_body=_model_to_dict(model),
            params=params,
            idempotency_key=idempotency_key,
        )

    async def close_artifact(
        self,
        artifact_id: str,
        *,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = CloseArtifactRequest(reason=reason)
        return await self._request(
            "POST",
            _artifact_path(artifact_id, "/close"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    async def delete_artifact(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._request(
            "DELETE",
            _artifact_path(artifact_id),
            idempotency_key=idempotency_key,
        )


class SyncArtifactClient:
    """Synchronous REST client mirroring :class:`ArtifactClient`."""

    def __init__(
        self,
        base_url: str,
        agent_token: str = "",
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.agent_token = agent_token
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_sec,
            transport=transport,
        )

    @classmethod
    def from_config(
        cls,
        config: ClientConfig | None = None,
        *,
        timeout_sec: float = 30.0,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        transport: httpx.BaseTransport | None = None,
    ) -> SyncArtifactClient:
        cfg = config or ClientConfig.load()
        return cls(
            cfg.server_url,
            cfg.agent_token,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            transport=transport,
        )

    def __enter__(self) -> SyncArtifactClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        upper_method = method.upper()
        idem_key = idempotency_key
        if upper_method in MUTATING_METHODS and not idem_key:
            idem_key = generate_id("idem", 12)
        headers = _build_headers(self.agent_token, idem_key if upper_method in MUTATING_METHODS else None)

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.request(
                    upper_method,
                    path,
                    headers=headers,
                    json=json_body,
                    params=_filter_params(params) if params else None,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                    continue
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Network error contacting {self.base_url}{path}: {exc}",
                    status_code=503,
                ) from exc

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                time.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                continue

            if response.status_code >= 400:
                raise _parse_error_response(response)

            if response.status_code == 204 or not response.content:
                return {"ok": True}
            try:
                return response.json()
            except ValueError as exc:
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Invalid JSON response from {self.base_url}{path}",
                    status_code=response.status_code,
                ) from exc

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Request failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/v1/health")

    def publish(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, PublishArtifactRequest) else PublishArtifactRequest(**req)
        return self._request(
            "POST",
            "/api/v1/artifacts",
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    def update(
        self,
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, UpdateArtifactRequest) else UpdateArtifactRequest(**req)
        return self._request(
            "PATCH",
            _artifact_path(artifact_id),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    def reply(
        self,
        artifact_id: str,
        req: ReplyArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, ReplyArtifactRequest) else ReplyArtifactRequest(**req)
        return self._request(
            "POST",
            _artifact_path(artifact_id, "/reply"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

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
        params: dict[str, Any] = {
            "include_html": str(bool(include_html)).lower(),
            "include_events": str(bool(include_events)).lower(),
            "events_limit": int(events_limit),
        }
        if version is not None:
            params["version"] = int(version)
        data = self._request("GET", _artifact_path(artifact_id), params=params)
        if event_id:
            ev = self.get_event(event_id)
            if isinstance(ev, dict) and ev.get("artifact_id") and ev["artifact_id"] != artifact_id:
                raise LocalArtifactsError(
                    ErrorCode.EVENT_NOT_FOUND,
                    f"Event {event_id!r} does not belong to artifact {artifact_id!r}.",
                    status_code=404,
                )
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
        return self._request(
            "GET",
            "/api/v1/artifacts",
            params={
                "lifecycle_status": lifecycle_status,
                "workflow_status": workflow_status,
                "harness": harness,
                "session_id": session_id,
                "limit": int(limit),
                "cursor": cursor,
            },
        )

    def get_event(self, event_id: str) -> dict[str, Any]:
        return self._request("GET", _event_path(event_id))

    def ack_event(
        self,
        event_id: str,
        *,
        note: str = "",
        status: str = "replied",
        artifact_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = AckEventRequest(note=note, status=status)  # type: ignore[arg-type]
        params = {"artifact_id": artifact_id} if artifact_id else None
        return self._request(
            "POST",
            _event_path(event_id, "/ack"),
            json_body=_model_to_dict(model),
            params=params,
            idempotency_key=idempotency_key,
        )

    def close_artifact(
        self,
        artifact_id: str,
        *,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = CloseArtifactRequest(reason=reason)
        return self._request(
            "POST",
            _artifact_path(artifact_id, "/close"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    def delete_artifact(
        self,
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "DELETE",
            _artifact_path(artifact_id),
            idempotency_key=idempotency_key,
        )
