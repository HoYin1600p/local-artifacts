"""Async and sync HTTP clients for the local-artifacts agent REST API."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote

import httpx

from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import (
    EXT_TO_MEDIA_MIME,
    MEDIA_MIME_TO_EXT,
    MEDIA_STREAM_CHUNK_BYTES,
    ErrorCode,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    AckEventRequest,
    CloseArtifactRequest,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.core.security import generate_id
from local_artifacts.inbox_sync import mark_event_acked_local

RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
_MEDIA_ALIAS_SPEC_RE = re.compile(r"^([A-Za-z0-9._-]+)=(.*)$")


def parse_media_spec(raw: str) -> tuple[str, Path]:
    """Parse ``[alias=]path`` into ``(alias_or_basename, Path)``.

    Treats ``prefix=rest`` as an explicit alias ONLY when ``prefix`` matches
    ``^[A-Za-z0-9._-]+$`` (and ``raw`` is not an existing file on disk), so
    Windows drive letters like ``C:\\foo=bar.png`` and filenames containing
    ``=`` are never mis-split.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("Media spec must not be empty.")
    match = _MEDIA_ALIAS_SPEC_RE.match(cleaned)
    if match and not Path(cleaned).is_file():
        alias = match.group(1)
        path_str = match.group(2).strip()
        if not path_str:
            raise ValueError(f"Media file path must not be empty in spec {raw!r}.")
        return alias, Path(path_str)
    path = Path(cleaned)
    if not path.name:
        raise ValueError(f"Media spec {raw!r} does not point to a file.")
    return path.name, path


def guess_media_mime_and_name(file_path: Path, filename: str | None = None) -> tuple[str, str]:
    """Validate file extension against ``EXT_TO_MEDIA_MIME`` and return ``(mime_type, display_name)``."""
    ext = file_path.suffix.lstrip(".").lower()
    if not ext or ext not in EXT_TO_MEDIA_MIME:
        supported = ", ".join(sorted(EXT_TO_MEDIA_MIME))
        raise ValueError(
            f"Unsupported media file extension {file_path.suffix or '<none>'!r} for {file_path.name!r}. "
            f"Supported extensions: {supported} (SVG/HTML/JS attachments are not allowed)."
        )
    mime_type = EXT_TO_MEDIA_MIME[ext]
    if filename is not None and filename.strip():
        display_name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not display_name:
            raise ValueError("Media filename must not be empty.")
        override_suffix = Path(display_name).suffix
        if override_suffix:
            override_ext = override_suffix.lstrip(".").lower()
            if override_ext not in EXT_TO_MEDIA_MIME:
                supported = ", ".join(sorted(EXT_TO_MEDIA_MIME))
                raise ValueError(
                    f"Unsupported media filename extension {override_suffix!r} for {display_name!r}. "
                    f"Supported extensions: {supported} (SVG/HTML/JS attachments are not allowed)."
                )
    else:
        display_name = file_path.name
    if not display_name:
        raise ValueError("Media filename must not be empty.")
    return mime_type, display_name


def substitute_media_placeholders(html: str, replacements: dict[str, str]) -> str:
    """Replace exact ``media:<alias_or_basename>`` placeholder tokens in HTML in one pass.

    Enforces leading and trailing token boundaries so shorter names never
    clobber longer prefix matches (e.g. ``media:img`` will not modify
    ``media:img2``, ``media:img.png``, or ``socialmedia:img``).
    """
    if not html or not replacements or "media:" not in html:
        return html
    ordered_keys = sorted((k for k in replacements if k), key=len, reverse=True)
    if not ordered_keys:
        return html
    alternation = "|".join(re.escape(key) for key in ordered_keys)
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_./:-])media:(?:{alternation})(?=$|[\s\"'`),;>?#&<\]}}])"
    )
    prefix_len = len("media:")
    return pattern.sub(lambda match: replacements[match.group(0)[prefix_len:]], html)


def _validate_media_specs(media_specs: Sequence[str] | None) -> list[tuple[str, Path, str, str]]:
    """Parse and validate all local media files before making any remote calls."""
    validated: list[tuple[str, Path, str, str]] = []
    seen_aliases: set[str] = set()
    for raw in media_specs or ():
        alias, path = parse_media_spec(raw)
        if alias in seen_aliases:
            raise ValueError(f"Duplicate media alias/name {alias!r} in media specs.")
        seen_aliases.add(alias)
        if not path.is_file():
            raise ValueError(f"Media file not found: {path}")
        if path.stat().st_size <= 0:
            raise ValueError(f"Media file is empty: {path}")
        mime_type, display_name = guess_media_mime_and_name(path)
        validated.append((alias, path, mime_type, display_name))
    return validated


def _prepare_media_upload(
    file_path: str | Path,
    *,
    filename: str | None = None,
    content_type: str | None = None,
) -> tuple[Path, str, str, int]:
    """Validate a single media file and return ``(path, mime_type, display_name, size_bytes)``."""
    resolved = Path(file_path)
    if not resolved.is_file():
        raise ValueError(f"Media file not found: {resolved}")
    size_bytes = resolved.stat().st_size
    if size_bytes <= 0:
        raise ValueError(f"Media file is empty: {resolved}")
    guessed_mime, display_name = guess_media_mime_and_name(resolved, filename=filename)
    if content_type is not None and content_type.strip():
        effective_mime = content_type.split(";", 1)[0].strip().lower()
        if effective_mime not in MEDIA_MIME_TO_EXT:
            supported = ", ".join(sorted(MEDIA_MIME_TO_EXT))
            raise ValueError(
                f"Unsupported media content type {effective_mime!r}. "
                f"Supported types: {supported} (SVG/HTML/JS attachments are not allowed)."
            )
    else:
        effective_mime = guessed_mime
    return resolved, effective_mime, display_name, size_bytes


def _iter_file_chunks(path: Path, chunk_size: int = MEDIA_STREAM_CHUNK_BYTES) -> Iterator[bytes]:
    """Yield raw file bytes in bounded chunks (O(1) memory)."""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            yield chunk


async def _aiter_file_chunks(
    path: Path, chunk_size: int = MEDIA_STREAM_CHUNK_BYTES
) -> AsyncIterator[bytes]:
    """Yield raw file bytes asynchronously without blocking the event loop."""
    fh = await asyncio.to_thread(path.open, "rb")
    try:
        while True:
            chunk = await asyncio.to_thread(fh.read, chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        await asyncio.to_thread(fh.close)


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
    if status_code == 415:
        return ErrorCode.UNSUPPORTED_MEDIA_TYPE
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


def _extract_ack_event_id(req: Any) -> str | None:
    raw = getattr(req, "ack_event_id", None)
    if raw is None and isinstance(req, dict):
        raw = req.get("ack_event_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _sync_local_ack(event_id: str | None, db_path: Path | None = None) -> None:
    if event_id:
        with contextlib.suppress(Exception):
            mark_event_acked_local(event_id, db_path=db_path)


def _model_to_dict(payload: Any) -> dict[str, Any]:
    if hasattr(payload, "model_dump"):
        return payload.model_dump(mode="json", exclude_none=True)
    if isinstance(payload, dict):
        return dict(payload)
    raise TypeError(f"Expected Pydantic model or dict, got {type(payload).__name__}")


def _build_headers(
    agent_token: str,
    idempotency_key: str | None = None,
    *,
    include_auth: bool = True,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    if include_auth and agent_token:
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


@dataclass(frozen=True)
class _RequestSpec:
    method: str
    path: str
    json_body: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    idempotency_key: str | None = None
    include_auth: bool = True


class _BaseArtifactClient:
    """Shared request-spec builders and response handling for sync/async clients."""

    def __init__(
        self,
        base_url: str,
        agent_token: str = "",
        *,
        max_retries: int = 3,
        retry_backoff_sec: float = 0.25,
        bridge_db_path: Path | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.agent_token = agent_token
        self.max_retries = max(0, int(max_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))
        self._bridge_db_path = Path(bridge_db_path) if bridge_db_path is not None else None

    def _prepare_request(
        self, spec: _RequestSpec
    ) -> tuple[str, str, dict[str, str], dict[str, Any] | None, dict[str, Any] | None]:
        upper_method = spec.method.upper()
        is_mutating = upper_method in MUTATING_METHODS
        idem_key = spec.idempotency_key
        if is_mutating and not idem_key:
            idem_key = generate_id("idem", 12)
        headers = _build_headers(
            self.agent_token,
            idem_key if is_mutating else None,
            include_auth=spec.include_auth,
        )
        params = _filter_params(spec.params) if spec.params else None
        return upper_method, spec.path, headers, spec.json_body, params

    def _handle_response(self, response: httpx.Response, path: str) -> Any:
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

    @staticmethod
    def _validate_event_ownership(artifact_id: str, event_id: str, event_data: Any) -> Any:
        if isinstance(event_data, dict) and event_data.get("artifact_id") and event_data["artifact_id"] != artifact_id:
            raise LocalArtifactsError(
                ErrorCode.EVENT_NOT_FOUND,
                f"Event {event_id!r} does not belong to artifact {artifact_id!r}.",
                status_code=404,
            )
        return event_data

    @staticmethod
    def _spec_health(*, authenticated: bool = False) -> _RequestSpec:
        return _RequestSpec("GET", "/api/v1/health", include_auth=authenticated)

    @staticmethod
    def _spec_publish(
        req: PublishArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        model = req if isinstance(req, PublishArtifactRequest) else PublishArtifactRequest(**req)
        return _RequestSpec(
            "POST",
            "/api/v1/artifacts",
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_update(
        artifact_id: str,
        req: UpdateArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        model = req if isinstance(req, UpdateArtifactRequest) else UpdateArtifactRequest(**req)
        return _RequestSpec(
            "PATCH",
            _artifact_path(artifact_id),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_reply(
        artifact_id: str,
        req: ReplyArtifactRequest | dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        model = req if isinstance(req, ReplyArtifactRequest) else ReplyArtifactRequest(**req)
        return _RequestSpec(
            "POST",
            _artifact_path(artifact_id, "/reply"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_get_artifact(
        artifact_id: str,
        *,
        include_html: bool = False,
        version: int | None = None,
        include_events: bool = True,
        events_limit: int = 20,
    ) -> _RequestSpec:
        params: dict[str, Any] = {
            "include_html": str(bool(include_html)).lower(),
            "include_events": str(bool(include_events)).lower(),
            "events_limit": int(events_limit),
        }
        if version is not None:
            params["version"] = int(version)
        return _RequestSpec("GET", _artifact_path(artifact_id), params=params)

    @staticmethod
    def _spec_list_artifacts(
        *,
        lifecycle_status: str | None = None,
        workflow_status: str | None = None,
        harness: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> _RequestSpec:
        return _RequestSpec(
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

    @staticmethod
    def _spec_get_event(event_id: str) -> _RequestSpec:
        return _RequestSpec("GET", _event_path(event_id))

    @staticmethod
    def _spec_ack_event(
        event_id: str,
        *,
        note: str = "",
        status: str = "replied",
        artifact_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        model = AckEventRequest(note=note, status=status)  # type: ignore[arg-type]
        params = {"artifact_id": artifact_id} if artifact_id else None
        return _RequestSpec(
            "POST",
            _event_path(event_id, "/ack"),
            json_body=_model_to_dict(model),
            params=params,
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_close_artifact(
        artifact_id: str,
        *,
        reason: str = "",
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        model = CloseArtifactRequest(reason=reason)
        return _RequestSpec(
            "POST",
            _artifact_path(artifact_id, "/close"),
            json_body=_model_to_dict(model),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_delete_artifact(
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        return _RequestSpec(
            "DELETE",
            _artifact_path(artifact_id),
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_reserve_artifact(*, idempotency_key: str | None = None) -> _RequestSpec:
        return _RequestSpec(
            "POST",
            "/api/v1/artifacts/reserve",
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_delete_reservation(
        artifact_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        return _RequestSpec(
            "DELETE",
            f"/api/v1/artifacts/reserve/{quote(artifact_id, safe='')}",
            idempotency_key=idempotency_key,
        )

    @staticmethod
    def _spec_list_media(artifact_id: str) -> _RequestSpec:
        return _RequestSpec("GET", _artifact_path(artifact_id, "/media"))

    @staticmethod
    def _spec_delete_media(
        artifact_id: str,
        media_id: str,
        *,
        idempotency_key: str | None = None,
    ) -> _RequestSpec:
        return _RequestSpec(
            "DELETE",
            _artifact_path(artifact_id, f"/media/{quote(media_id, safe='')}"),
            idempotency_key=idempotency_key,
        )

    def _prepare_media_headers(
        self,
        *,
        mime_type: str,
        display_name: str,
        size_bytes: int,
        idempotency_key: str | None = None,
    ) -> dict[str, str]:
        idem_key = idempotency_key or generate_id("idem", 12)
        headers = _build_headers(self.agent_token, idem_key, include_auth=True)
        headers["Content-Type"] = mime_type
        headers["Content-Length"] = str(size_bytes)
        headers["X-Media-Filename"] = quote(display_name, safe="")
        return headers


class ArtifactClient(_BaseArtifactClient):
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
        bridge_db_path: Path | None = None,
    ) -> None:
        super().__init__(
            base_url,
            agent_token,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            bridge_db_path=bridge_db_path,
        )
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
    ) -> Self:
        cfg = config or ClientConfig.load()
        return cls(
            cfg.server_url,
            cfg.agent_token,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            transport=transport,
            bridge_db_path=cfg.bridge_db_path,
        )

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

            return self._handle_response(response, path)

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Request failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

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
        data = await self._send(
            self._spec_get_artifact(
                artifact_id,
                include_html=include_html,
                version=version,
                include_events=include_events,
                events_limit=events_limit,
            )
        )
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
        return await self._send(
            self._spec_list_artifacts(
                lifecycle_status=lifecycle_status,
                workflow_status=workflow_status,
                harness=harness,
                session_id=session_id,
                limit=limit,
                cursor=cursor,
            )
        )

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
        res = await self._send(
            self._spec_ack_event(
                event_id,
                note=note,
                status=status,
                artifact_id=artifact_id,
                idempotency_key=idempotency_key,
            )
        )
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
        resolved, effective_mime, display_name, size_bytes = _prepare_media_upload(
            file_path,
            filename=filename,
            content_type=content_type,
        )
        path = _artifact_path(artifact_id, "/media")
        headers = self._prepare_media_headers(
            mime_type=effective_mime,
            display_name=display_name,
            size_bytes=size_bytes,
            idempotency_key=idempotency_key,
        )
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
                if attempt < self.max_retries:
                    await asyncio.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                    continue
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Network error contacting {self.base_url}{path}: {exc}",
                    status_code=503,
                ) from exc
            finally:
                await stream.aclose()

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                await asyncio.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                continue

            return self._handle_response(response, path)

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Media upload failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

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

    async def publish_with_media(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, PublishArtifactRequest) else PublishArtifactRequest(**req)
        if not media_specs:
            return await self.publish(model, idempotency_key=idempotency_key)
        validated = _validate_media_specs(media_specs)
        reservation = await self.reserve_artifact()
        reserved_id = str(reservation["artifact_id"])
        try:
            replacements: dict[str, str] = {}
            for alias, path, mime_type, display_name in validated:
                uploaded = await self.upload_media(
                    reserved_id,
                    path,
                    filename=display_name,
                    content_type=mime_type,
                )
                src = str(uploaded["src"])
                replacements[alias] = src
                replacements.setdefault(display_name, src)
            updated_html = substitute_media_placeholders(model.html, replacements)
            final_req = model.model_copy(
                update={"html": updated_html, "reserved_artifact_id": reserved_id}
            )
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
        model = req if isinstance(req, UpdateArtifactRequest) else UpdateArtifactRequest(**req)
        if not media_specs:
            return await self.update(artifact_id, model, idempotency_key=idempotency_key)
        validated = _validate_media_specs(media_specs)
        replacements: dict[str, str] = {}
        for alias, path, mime_type, display_name in validated:
            uploaded = await self.upload_media(
                artifact_id,
                path,
                filename=display_name,
                content_type=mime_type,
            )
            src = str(uploaded["src"])
            replacements[alias] = src
            replacements.setdefault(display_name, src)
        final_req = (
            model.model_copy(update={"html": substitute_media_placeholders(model.html, replacements)})
            if model.html is not None
            else model
        )
        return await self.update(artifact_id, final_req, idempotency_key=idempotency_key)


class SyncArtifactClient(_BaseArtifactClient):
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
        bridge_db_path: Path | None = None,
    ) -> None:
        super().__init__(
            base_url,
            agent_token,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            bridge_db_path=bridge_db_path,
        )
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
    ) -> Self:
        cfg = config or ClientConfig.load()
        return cls(
            cfg.server_url,
            cfg.agent_token,
            timeout_sec=timeout_sec,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            transport=transport,
            bridge_db_path=cfg.bridge_db_path,
        )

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

            return self._handle_response(response, path)

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Request failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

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
        data = self._send(
            self._spec_get_artifact(
                artifact_id,
                include_html=include_html,
                version=version,
                include_events=include_events,
                events_limit=events_limit,
            )
        )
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
        return self._send(
            self._spec_list_artifacts(
                lifecycle_status=lifecycle_status,
                workflow_status=workflow_status,
                harness=harness,
                session_id=session_id,
                limit=limit,
                cursor=cursor,
            )
        )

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
        res = self._send(
            self._spec_ack_event(
                event_id,
                note=note,
                status=status,
                artifact_id=artifact_id,
                idempotency_key=idempotency_key,
            )
        )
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
        resolved, effective_mime, display_name, size_bytes = _prepare_media_upload(
            file_path,
            filename=filename,
            content_type=content_type,
        )
        path = _artifact_path(artifact_id, "/media")
        headers = self._prepare_media_headers(
            mime_type=effective_mime,
            display_name=display_name,
            size_bytes=size_bytes,
            idempotency_key=idempotency_key,
        )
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
                if attempt < self.max_retries:
                    time.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                    continue
                raise LocalArtifactsError(
                    ErrorCode.INTERNAL_ERROR,
                    f"Network error contacting {self.base_url}{path}: {exc}",
                    status_code=503,
                ) from exc
            finally:
                close_fn = getattr(stream, "close", None)
                if callable(close_fn):
                    close_fn()

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                time.sleep(_backoff_seconds(self.retry_backoff_sec, attempt))
                continue

            return self._handle_response(response, path)

        raise LocalArtifactsError(
            ErrorCode.INTERNAL_ERROR,
            f"Media upload failed after {self.max_retries + 1} attempts: {last_exc}",
            status_code=503,
        )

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

    def publish_with_media(
        self,
        req: PublishArtifactRequest | dict[str, Any],
        media_specs: Sequence[str] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        model = req if isinstance(req, PublishArtifactRequest) else PublishArtifactRequest(**req)
        if not media_specs:
            return self.publish(model, idempotency_key=idempotency_key)
        validated = _validate_media_specs(media_specs)
        reservation = self.reserve_artifact()
        reserved_id = str(reservation["artifact_id"])
        try:
            replacements: dict[str, str] = {}
            for alias, path, mime_type, display_name in validated:
                uploaded = self.upload_media(
                    reserved_id,
                    path,
                    filename=display_name,
                    content_type=mime_type,
                )
                src = str(uploaded["src"])
                replacements[alias] = src
                replacements.setdefault(display_name, src)
            updated_html = substitute_media_placeholders(model.html, replacements)
            final_req = model.model_copy(
                update={"html": updated_html, "reserved_artifact_id": reserved_id}
            )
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
        model = req if isinstance(req, UpdateArtifactRequest) else UpdateArtifactRequest(**req)
        if not media_specs:
            return self.update(artifact_id, model, idempotency_key=idempotency_key)
        validated = _validate_media_specs(media_specs)
        replacements: dict[str, str] = {}
        for alias, path, mime_type, display_name in validated:
            uploaded = self.upload_media(
                artifact_id,
                path,
                filename=display_name,
                content_type=mime_type,
            )
            src = str(uploaded["src"])
            replacements[alias] = src
            replacements.setdefault(display_name, src)
        final_req = (
            model.model_copy(update={"html": substitute_media_placeholders(model.html, replacements)})
            if model.html is not None
            else model
        )
        return self.update(artifact_id, final_req, idempotency_key=idempotency_key)
