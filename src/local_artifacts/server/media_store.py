"""Disk-backed streaming media store, lifecycle coordinator, and stdlib magic-byte sniffer.

Single-process note:
    ``MediaLifecycleCoordinator`` uses an in-process ``asyncio.Lock`` to serialize
    finalization, deletion, and destructive GC decisions against the SQLite writer.
    Multiple independent server processes sharing one ``media_dir`` are NOT supported.

Lock ordering:
    1. ``MediaLifecycleCoordinator.lock()`` (outermost, when held)
    2. ``ArtifactDatabase._write_lock`` / ``ArtifactDatabase._read_lock`` (innermost)
    Streaming uploads/downloads and full directory enumeration run outside the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Self

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    DEFAULT_MAX_MEDIA_BYTES,
    EXT_TO_MEDIA_MIME,
    MAX_CONCURRENT_MEDIA_UPLOADS,
    MEDIA_MIME_TO_EXT,
    MEDIA_STREAM_CHUNK_BYTES,
    ErrorCode,
)
from local_artifacts.core.contracts import StagedMediaFile
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.security import (
    MEDIA_ID_RE,
    generate_id,
    sanitize_media_filename,
    validate_safe_identifier,
)
from local_artifacts.server.media_sniff import (
    _extract_ext_from_filename,
    _normalize_declared_ext,
    _normalize_declared_mime,
    sniff_media_header,
    validate_ext_and_mime,
)

__all__ = [
    "AsyncFileReader",
    "MediaLifecycleCoordinator",
    "MediaStore",
    "_extract_ext_from_filename",
    "_normalize_declared_ext",
    "_normalize_declared_mime",
    "sniff_media_header",
]

logger = logging.getLogger(__name__)

_IS_POSIX = os.name != "nt"


def _is_windows_sharing_violation(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    return isinstance(exc, OSError) and winerror in {5, 32, 33}


def _fsync_dir_best_effort(dir_path: Path) -> None:
    """Best-effort parent directory fsync on POSIX after rename (no-op on Windows)."""
    if not _IS_POSIX:
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(dir_path), flags)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _validate_artifact_id_segment(artifact_id: str) -> str:
    try:
        cleaned = validate_safe_identifier(artifact_id, field_name="artifact_id", allow_empty=False)
    except ValueError as exc:
        raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, f"Invalid artifact_id: {artifact_id!r}")
    return cleaned


def _validate_media_id_segment(media_id: str) -> str:
    cleaned = (media_id or "").strip()
    if not MEDIA_ID_RE.fullmatch(cleaned):
        raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, f"Invalid media_id: {media_id!r}")
    return cleaned


async def _wait_task_settled(task: asyncio.Task[Any]) -> tuple[Any, BaseException | None, asyncio.CancelledError | None]:
    """Wait until a thread-backed task finishes without cancelling the worker."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancelled = exc
            if task.done():
                break
    if task.cancelled():
        return None, None, cancelled or asyncio.CancelledError()
    exc = task.exception()
    if exc is not None:
        return None, exc, cancelled
    return task.result(), None, cancelled


class MediaLifecycleCoordinator:
    """Single-process coordinator for staging, finalization, deletion, and GC safety."""

    def __init__(
        self,
        media_dir: Path | None = None,
        *,
        max_concurrent_uploads: int = MAX_CONCURRENT_MEDIA_UPLOADS,
    ) -> None:
        self._media_dir: Path | None = Path(media_dir) if media_dir is not None else None
        self._lock = asyncio.Lock()
        self._active_staging: set[Path] = set()
        self._staging_semaphore = asyncio.Semaphore(max(1, int(max_concurrent_uploads)))
        self._pending_unlinks: set[Path] = set()

    def lock(self) -> asyncio.Lock:
        return self._lock

    def acquire_staging_slot(self) -> asyncio.Semaphore:
        return self._staging_semaphore

    def has_pending_unlinks(self) -> bool:
        return bool(self._pending_unlinks)

    def pending_unlink_count(self) -> int:
        return len(self._pending_unlinks)

    def is_active_staging(self, path: Path) -> bool:
        return path.resolve() in self._active_staging

    def has_active_staging_under(self, dir_path: Path) -> bool:
        target = dir_path.resolve()
        return any(active.is_relative_to(target) for active in self._active_staging)

    @asynccontextmanager
    async def track_staging(self, path: Path) -> AsyncIterator[Path]:
        resolved = path.resolve()
        self._active_staging.add(resolved)
        try:
            yield path
        finally:
            self._active_staging.discard(resolved)

    def _unlink_file_sync(self, path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            if _is_windows_sharing_violation(exc):
                return False
            raise

    def _rmdir_if_empty_sync(self, dir_path: Path) -> bool:
        try:
            dir_path.rmdir()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def _remove_dir_entries_sync(self, dir_path: Path) -> tuple[bool, list[Path]]:
        """Remove files in an artifact media directory; return ``(dir_removed, deferred_paths)``."""
        deferred: list[Path] = []
        if not dir_path.exists():
            return True, deferred
        try:
            entries = list(os.scandir(dir_path))
        except FileNotFoundError:
            return True, deferred
        except OSError as exc:
            if _is_windows_sharing_violation(exc):
                deferred.append(dir_path.resolve())
                return False, deferred
            raise

        for entry in entries:
            entry_path = Path(entry.path)
            try:
                if entry.is_dir(follow_symlinks=False):
                    ok, sub_deferred = self._remove_dir_entries_sync(entry_path)
                    if not ok:
                        deferred.extend(sub_deferred)
                else:
                    if not self._unlink_file_sync(entry_path):
                        deferred.append(entry_path.resolve())
            except FileNotFoundError:
                continue
            except OSError as exc:
                if _is_windows_sharing_violation(exc):
                    deferred.append(entry_path.resolve())
                else:
                    raise

        if not self._rmdir_if_empty_sync(dir_path) and dir_path.exists():
            deferred.append(dir_path.resolve())
            return False, deferred
        return True, deferred

    async def remove_file_safe(self, path: Path) -> bool:
        """Unlink a file safely, deferring Windows sharing violations into ``_pending_unlinks``."""
        resolved = path.resolve()
        try:
            removed = await asyncio.to_thread(self._unlink_file_sync, path)
        except OSError as exc:
            if _is_windows_sharing_violation(exc):
                self._pending_unlinks.add(resolved)
                return False
            logger.warning("Failed to remove media file %s: %s", path, exc)
            self._pending_unlinks.add(resolved)
            return False
        if removed:
            self._pending_unlinks.discard(resolved)
            return True
        self._pending_unlinks.add(resolved)
        return False

    async def rmdir_if_empty_safe(self, dir_path: Path) -> bool:
        """Attempt to remove an empty directory without failing if non-empty or locked."""
        try:
            return await asyncio.to_thread(self._rmdir_if_empty_sync, dir_path)
        except OSError:
            return False

    async def remove_artifact_dir_safe(self, artifact_id: str) -> bool:
        """Remove ``<media_dir>/<artifact_id>/``, deferring any locked files on Windows."""
        if self._media_dir is None:
            return True
        clean_id = _validate_artifact_id_segment(artifact_id)
        root = self._media_dir.resolve()
        target = (root / clean_id).resolve()
        if not target.is_relative_to(root) or target == root:
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, f"Unsafe artifact_id path: {artifact_id!r}")
        if not await asyncio.to_thread(target.exists):
            self._pending_unlinks.discard(target)
            return True
        try:
            dir_removed, deferred = await asyncio.to_thread(self._remove_dir_entries_sync, target)
        except OSError as exc:
            logger.warning("Failed to remove media directory %s: %s", target, exc)
            self._pending_unlinks.add(target)
            return False
        for p in deferred:
            self._pending_unlinks.add(p)
        if dir_removed:
            self._pending_unlinks.discard(target)
            return True
        return False

    async def retry_pending_unlinks(self) -> int:
        """Retry deferred file/directory removals; return count successfully cleared."""
        if not self._pending_unlinks:
            return 0
        # Retry files before parent directories so empty dirs can be removed on the same pass.
        candidates = sorted(self._pending_unlinks, key=lambda p: len(p.parts), reverse=True)
        cleared = 0
        for path in candidates:
            if not await asyncio.to_thread(path.exists):
                self._pending_unlinks.discard(path)
                cleared += 1
                continue
            try:
                is_dir = await asyncio.to_thread(path.is_dir)
                if is_dir:
                    ok, deferred = await asyncio.to_thread(self._remove_dir_entries_sync, path)
                    for sub in deferred:
                        self._pending_unlinks.add(sub)
                    if ok:
                        self._pending_unlinks.discard(path)
                        cleared += 1
                else:
                    if await asyncio.to_thread(self._unlink_file_sync, path):
                        self._pending_unlinks.discard(path)
                        cleared += 1
            except OSError as exc:
                if not _is_windows_sharing_violation(exc):
                    logger.debug("Deferred unlink retry failed for %s: %s", path, exc)
        return cleared


class AsyncFileReader:
    """Cancellation-safe async binary file reader ensuring zero FD leaks on Windows/POSIX."""

    def __init__(self) -> None:
        self._fh: Any = None
        self._inflight: asyncio.Task[Any] | None = None
        self._remaining: int = 0
        self._closed: bool = False
        self.size_bytes: int = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def open(self, path: Path, start: int = 0, end: int | None = None) -> AsyncFileReader:
        if self._fh is not None or self._closed:
            raise RuntimeError("AsyncFileReader cannot be reopened")
        if start < 0:
            raise ValueError("start offset must be >= 0")
        if end is not None and end < start:
            raise ValueError("end offset must be >= start")

        def _open_and_seek() -> tuple[Any, int, int]:
            fh = open(path, "rb")  # noqa: SIM115
            try:
                total_size = os.fstat(fh.fileno()).st_size
                if start >= total_size:
                    remaining = 0
                else:
                    fh.seek(start)
                    effective_end = total_size - 1 if end is None else min(end, total_size - 1)
                    remaining = max(0, effective_end - start + 1)
                return fh, total_size, remaining
            except BaseException:
                fh.close()
                raise

        task = asyncio.create_task(asyncio.to_thread(_open_and_seek))
        self._inflight = task
        result, exc, cancelled = await _wait_task_settled(task)
        self._inflight = None

        if cancelled is not None:
            if result is not None:
                fh = result[0]
                close_task = asyncio.create_task(asyncio.to_thread(fh.close))
                await _wait_task_settled(close_task)
            self._closed = True
            raise cancelled
        if exc is not None:
            self._closed = True
            if isinstance(exc, FileNotFoundError):
                raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, f"Media file not found: {path.name}") from exc
            raise exc

        fh, total_size, remaining = result
        self._fh = fh
        self.size_bytes = int(total_size)
        self._remaining = int(remaining)
        return self

    async def read_chunks(self, chunk_size: int = MEDIA_STREAM_CHUNK_BYTES) -> AsyncIterator[bytes]:
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1")
        if self._fh is None or self._closed:
            return
        try:
            while self._remaining > 0 and not self._closed:
                to_read = min(chunk_size, self._remaining)
                fh = self._fh
                if fh is None:
                    break
                task = asyncio.create_task(asyncio.to_thread(fh.read, to_read))
                self._inflight = task
                data, exc, cancelled = await _wait_task_settled(task)
                self._inflight = None
                if cancelled is not None:
                    raise cancelled
                if exc is not None:
                    raise exc
                if not data:
                    break
                self._remaining -= len(data)
                yield data
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        inflight = self._inflight
        if inflight is not None:
            result, _exc, _cancelled = await _wait_task_settled(inflight)
            self._inflight = None
            if self._fh is None and isinstance(result, tuple) and result:
                self._fh = result[0]
        self._closed = True
        fh, self._fh = self._fh, None
        if fh is not None:
            close_task = asyncio.create_task(asyncio.to_thread(fh.close))
            await _wait_task_settled(close_task)


class _StreamUploadSession:
    """Cancellation-safe streaming upload session backing ``MediaStore.stage_upload_stream``."""

    def __init__(
        self,
        store: MediaStore,
        artifact_id: str,
        filename: str,
        meta: tuple[str, str, int],
    ) -> None:
        declared_ext, content_type, max_bytes = meta
        self.store = store
        self.clean_art = artifact_id
        self.filename = filename
        self.declared_ext = declared_ext
        self.content_type = content_type
        self.max_bytes = max_bytes

        self.prefix = bytearray()
        self.remainder_slices: list[bytes] = []
        self.prefix_bytes_seen = 0
        self.sniffed = False
        self.canonical_mime = ""
        self.canonical_ext = ""
        self.width: int | None = None
        self.height: int | None = None
        self.safe_filename = ""
        self.media_id = ""
        self.tmp_file_path: Path | None = None
        self.final_file_path: Path | None = None
        self.fh: Any = None
        self.inflight: asyncio.Task[Any] | None = None
        self.hasher = hashlib.sha256()
        self.size_bytes = 0
        self.created_tmp = False
        self._staging_entered = False

    def _ensure_dirs_and_open(self, target: Path) -> Any:
        # Retry once on FileNotFoundError if empty-dir cleanup raced between mkdir and open.
        for attempt in range(2):
            self.store.media_dir.mkdir(parents=True, exist_ok=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            if _IS_POSIX:
                with contextlib.suppress(OSError):
                    self.store.media_dir.chmod(stat.S_IRWXU)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
                    target.parent.chmod(stat.S_IRWXU)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            try:
                return open(target, "wb")  # noqa: SIM115
            except FileNotFoundError:
                if attempt == 1:
                    raise
        raise AssertionError("unreachable")

    @staticmethod
    def _finalize_sync(handle: Any, target: Path) -> None:
        try:
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            handle.close()
        if _IS_POSIX:
            os.chmod(target, 0o640)

    async def _write_slice(self, data: bytes) -> None:
        if self.fh is None:
            raise RuntimeError("Staging file handle is not open")
        task = asyncio.create_task(asyncio.to_thread(self.fh.write, data))
        self.inflight = task
        _res, exc, cancelled = await _wait_task_settled(task)
        self.inflight = None
        if cancelled is not None:
            raise cancelled
        if exc is not None:
            raise exc

    async def _open_staging_file(self, tmp_path: Path) -> Any:
        # Track staging before creating the file on disk (P0 #1).
        self.store._enter_staging_manual(tmp_path)
        self._staging_entered = True
        open_task = asyncio.create_task(
            asyncio.to_thread(self._ensure_dirs_and_open, tmp_path)
        )
        self.inflight = open_task
        opened_fh, exc, cancelled = await _wait_task_settled(open_task)
        self.inflight = None
        if cancelled is not None:
            if opened_fh is not None:
                ct = asyncio.create_task(asyncio.to_thread(opened_fh.close))
                await _wait_task_settled(ct)
            self.created_tmp = await asyncio.to_thread(tmp_path.exists)
            raise cancelled
        if exc is not None:
            self.created_tmp = await asyncio.to_thread(tmp_path.exists)
            raise exc
        self.created_tmp = True
        return opened_fh

    async def _open_and_flush_prefix(self) -> None:
        (
            self.canonical_mime,
            self.canonical_ext,
            self.width,
            self.height,
        ) = sniff_media_header(bytes(self.prefix), self.declared_ext, self.content_type)
        self.sniffed = True
        self.safe_filename = sanitize_media_filename(self.filename, self.canonical_ext)
        self.media_id = generate_id("med")
        self.tmp_file_path = self.store.tmp_path(self.clean_art, self.media_id)
        self.final_file_path = self.store.media_path(
            self.clean_art, self.media_id, self.canonical_ext
        )
        self.fh = await self._open_staging_file(self.tmp_file_path)

        # Flush prefix + any leftover from the chunk that crossed 64 KiB
        prefix_bytes = bytes(self.prefix)
        self.hasher.update(prefix_bytes)
        await self._write_slice(prefix_bytes)
        self.size_bytes += len(prefix_bytes)
        self.prefix.clear()
        for rem in self.remainder_slices:
            self.hasher.update(rem)
            await self._write_slice(rem)
            self.size_bytes += len(rem)
        self.remainder_slices.clear()

    def _raise_if_too_large(self, next_total: int) -> None:
        if next_total > self.max_bytes:
            raise LocalArtifactsError(
                ErrorCode.PAYLOAD_TOO_LARGE,
                f"Media upload exceeds maximum allowed size of {self.max_bytes} bytes.",
            )

    async def _consume_piece(self, piece: bytes) -> None:
        if not self.sniffed:
            self._raise_if_too_large(self.prefix_bytes_seen + len(piece))
            needed = MEDIA_STREAM_CHUNK_BYTES - len(self.prefix)
            if needed > 0:
                take = piece[:needed]
                self.prefix.extend(take)
                self.prefix_bytes_seen += len(take)
                leftover = piece[needed:]
                if leftover:
                    self.remainder_slices.append(leftover)
                    self.prefix_bytes_seen += len(leftover)
            else:
                self.remainder_slices.append(piece)
                self.prefix_bytes_seen += len(piece)
            if len(self.prefix) >= MEDIA_STREAM_CHUNK_BYTES:
                await self._open_and_flush_prefix()
            return

        self._raise_if_too_large(self.size_bytes + len(piece))
        self.hasher.update(piece)
        await self._write_slice(piece)
        self.size_bytes += len(piece)

    async def feed_chunk(self, raw_chunk: bytes) -> None:
        if not raw_chunk:
            return
        view = memoryview(raw_chunk)
        offset = 0
        while offset < len(view):
            step = min(MEDIA_STREAM_CHUNK_BYTES, len(view) - offset)
            piece = bytes(view[offset : offset + step])
            offset += step
            await self._consume_piece(piece)

    async def finalize(self) -> StagedMediaFile:
        if not self.sniffed:
            if len(self.prefix) == 0:
                raise LocalArtifactsError(
                    ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    "Empty media upload is not allowed.",
                )
            await self._open_and_flush_prefix()

        if self.fh is None or self.tmp_file_path is None or self.final_file_path is None:
            raise RuntimeError("Staging upload state was not initialized")
        # Transfer handle ownership before async finalization so cleanup never double-closes.
        handle_to_finalize, self.fh = self.fh, None
        fin_task = asyncio.create_task(
            asyncio.to_thread(self._finalize_sync, handle_to_finalize, self.tmp_file_path)
        )
        self.inflight = fin_task
        _fin_res, fin_exc, fin_cancelled = await _wait_task_settled(fin_task)
        self.inflight = None
        if fin_cancelled is not None:
            raise fin_cancelled
        if fin_exc is not None:
            raise fin_exc

        return StagedMediaFile(
            media_id=self.media_id,
            artifact_id=self.clean_art,
            filename=self.safe_filename,
            mime_type=self.canonical_mime,
            ext=self.canonical_ext,
            size_bytes=self.size_bytes,
            sha256=self.hasher.hexdigest(),
            tmp_path=self.tmp_file_path,
            final_path=self.final_file_path,
            width=self.width,
            height=self.height,
            duration_ms=None,
        )

    async def cleanup_on_error(self) -> None:
        if self.inflight is not None:
            res, _exc, _cancelled = await _wait_task_settled(self.inflight)
            self.inflight = None
            if self.fh is None and hasattr(res, "close"):
                self.fh = res
        if self.fh is not None:
            handle, self.fh = self.fh, None
            close_task = asyncio.create_task(asyncio.to_thread(handle.close))
            await _wait_task_settled(close_task)
        if self.created_tmp and self.tmp_file_path is not None:
            await self.store.coordinator.remove_file_safe(self.tmp_file_path)

    def exit_staging(self) -> None:
        if self._staging_entered and self.tmp_file_path is not None:
            self._staging_entered = False
            self.store._exit_staging_manual(self.tmp_file_path)


class MediaStore:
    """Disk-backed media storage under ``<db_dir>/media/<artifact_id>/<media_id>.<ext>``."""

    def __init__(self, media_dir: Path, coordinator: MediaLifecycleCoordinator) -> None:
        self.media_dir = Path(media_dir)
        self.coordinator = coordinator
        if self.coordinator._media_dir is None:
            self.coordinator._media_dir = self.media_dir

    def _assert_under_root(self, candidate: Path) -> Path:
        root = self.media_dir.resolve()
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "Media path escapes storage root.")
        return resolved

    def artifact_dir(self, artifact_id: str) -> Path:
        clean_art = _validate_artifact_id_segment(artifact_id)
        path = self.media_dir / clean_art
        self._assert_under_root(path)
        return path

    def media_path(self, artifact_id: str, media_id: str, ext: str) -> Path:
        clean_art = _validate_artifact_id_segment(artifact_id)
        clean_med = _validate_media_id_segment(media_id)
        norm_ext = _normalize_declared_ext(ext)
        if norm_ext not in EXT_TO_MEDIA_MIME:
            raise LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, f"Unsupported extension: {ext!r}")
        canonical_ext = MEDIA_MIME_TO_EXT[EXT_TO_MEDIA_MIME[norm_ext]]
        path = self.media_dir / clean_art / f"{clean_med}.{canonical_ext}"
        self._assert_under_root(path)
        return path

    def tmp_path(self, artifact_id: str, media_id: str) -> Path:
        clean_art = _validate_artifact_id_segment(artifact_id)
        clean_med = _validate_media_id_segment(media_id)
        path = self.media_dir / clean_art / f".{clean_med}.tmp"
        self._assert_under_root(path)
        return path

    async def open_reader(
        self,
        artifact_id: str,
        media_id: str,
        ext: str,
        *,
        start: int = 0,
        end: int | None = None,
    ) -> AsyncFileReader:
        path = self.media_path(artifact_id, media_id, ext)
        reader = AsyncFileReader()
        return await reader.open(path, start=start, end=end)

    async def stage_upload_stream(
        self,
        artifact_id: str,
        stream: AsyncIterator[bytes],
        *,
        filename: str,
        content_type: str = "",
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
        clock: Clock | None = None,
    ) -> StagedMediaFile:
        """Stream an upload to a sibling ``.tmp`` file with sniffing before touching SSD."""
        _ = clock
        clean_art = _validate_artifact_id_segment(artifact_id)
        declared_ext = _extract_ext_from_filename(filename)
        if not declared_ext:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Unsupported media file extension in filename {filename!r}.",
            )
        # Validate declared ext/MIME early before acquiring slot / touching stream.
        validate_ext_and_mime(declared_ext, content_type)

        async with self.coordinator.acquire_staging_slot():
            session = _StreamUploadSession(
                self,
                clean_art,
                filename,
                (declared_ext, content_type, max_bytes),
            )
            try:
                async for raw_chunk in stream:
                    await session.feed_chunk(raw_chunk)
                return await session.finalize()
            except BaseException:
                await session.cleanup_on_error()
                raise
            finally:
                session.exit_staging()

    def _enter_staging_manual(self, path: Path) -> None:
        self.coordinator._active_staging.add(path.resolve())

    def _exit_staging_manual(self, path: Path) -> None:
        self.coordinator._active_staging.discard(path.resolve())
