"""Streaming HTTP routes for artifact media (/media/{artifact_id}/{media_target})."""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from local_artifacts.core.clock import Clock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import MEDIA_STREAM_CHUNK_BYTES, ErrorCode
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import (
    MEDIA_ID_RE,
    sanitize_media_filename,
    validate_safe_identifier,
)
from local_artifacts.server.auth import (
    authenticate_media_request,
    media_token_remaining_ttl_sec,
)
from local_artifacts.server.db import ArtifactDatabase
from local_artifacts.server.media_range import (
    etag_matches_if_none_match,
    if_range_allows_range,
    parse_single_byte_range,
)
from local_artifacts.server.media_store import MediaStore


def _parse_media_target(media_target: str) -> tuple[str, str]:
    """Parse ``{media_id}`` or ``{media_id}.{ext}`` into ``(media_id, req_ext_or_empty)``."""
    if "." in media_target:
        media_id, _, req_ext = media_target.partition(".")
        req_ext = req_ext.lower()
        if not req_ext or "." in req_ext or not req_ext.isascii() or not req_ext.isalnum():
            raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media not found.")
    else:
        media_id = media_target
        req_ext = ""
    if not MEDIA_ID_RE.fullmatch(media_id):
        raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media not found.")
    return media_id, req_ext


def create_media_router(
    *,
    config: ServerConfig,
    clock: Clock,
    db: ArtifactDatabase,
    media_store: MediaStore,
) -> APIRouter:
    router = APIRouter(tags=["media"])

    @router.api_route("/media/{artifact_id}/{media_target}", methods=["GET", "HEAD"])
    async def serve_media(
        artifact_id: str,
        media_target: str,
        request: Request,
    ) -> Response:
        try:
            clean_artifact_id = validate_safe_identifier(
                artifact_id,
                field_name="artifact_id",
                allow_empty=False,
            )
        except ValueError as exc:
            raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media not found.") from exc

        media_id, req_ext = _parse_media_target(media_target)
        subject = authenticate_media_request(request, config, clean_artifact_id, clock=clock)

        row = await db.get_artifact_media_row(clean_artifact_id, media_id)
        if row is None:
            raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media not found.")
        if req_ext and req_ext != row.ext.lower():
            raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media not found.")

        etag = f'"{row.sha256}"'
        if subject == "media_token":
            mt = (request.query_params.get("mt") or "").strip()
            remaining = media_token_remaining_ttl_sec(mt, now_sec=clock.now_ms() // 1000)
            cache_control = f"private, max-age={0 if remaining is None else remaining}"
        else:
            cache_control = "private, max-age=31536000, immutable"

        safe_name = sanitize_media_filename(row.filename, row.ext)
        safe_ascii = safe_name.encode("ascii", "ignore").decode("ascii") or f"media.{row.ext}"

        headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "cross-origin",
            "Content-Security-Policy": "default-src 'none'",
            "Content-Disposition": f'inline; filename="{safe_ascii}"',
            "Cache-Control": cache_control,
        }

        if etag_matches_if_none_match(request.headers.get("If-None-Match"), etag):
            return Response(status_code=304, headers=headers)

        if request.method == "HEAD":
            head_headers = {
                **headers,
                "Content-Type": row.mime_type,
                "Content-Length": str(row.size_bytes),
            }
            return Response(status_code=200, headers=head_headers)

        range_header = request.headers.get("Range")
        if range_header and if_range_allows_range(request.headers.get("If-Range"), etag):
            mode, start, end = parse_single_byte_range(range_header, row.size_bytes)
        else:
            mode, start, end = "none", 0, row.size_bytes - 1

        if mode == "unsatisfiable":
            return Response(
                status_code=416,
                headers={**headers, "Content-Range": f"bytes */{row.size_bytes}"},
            )

        if mode == "range":
            status_code = 206
            open_start = start
            open_end: int | None = end
            headers["Content-Range"] = f"bytes {start}-{end}/{row.size_bytes}"
        else:
            status_code = 200
            open_start = 0
            open_end = None

        # Open BEFORE constructing StreamingResponse so missing files return 404, never 200.
        reader = await media_store.open_reader(
            clean_artifact_id,
            media_id,
            row.ext,
            start=open_start,
            end=open_end,
        )

        closed = False

        async def _close_once() -> None:
            nonlocal closed
            if not closed:
                closed = True
                await reader.aclose()

        async def _stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in reader.read_chunks(MEDIA_STREAM_CHUNK_BYTES):
                    yield chunk
            finally:
                await _close_once()

        content_length = (open_end - open_start + 1) if open_end is not None else reader.size_bytes
        return StreamingResponse(
            _stream(),
            status_code=status_code,
            media_type=row.mime_type,
            headers={**headers, "Content-Length": str(content_length)},
            background=BackgroundTask(_close_once),
        )

    return router
