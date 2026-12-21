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
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Self
from urllib.parse import unquote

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

logger = logging.getLogger(__name__)

_IS_POSIX = os.name != "nt"

# Common MIME aliases normalized before cross-checking against the strict 10-format allowlist.
_MIME_ALIASES: dict[str, str] = {
    "image/jpg": "image/jpeg",
    "audio/mp3": "audio/mpeg",
    "audio/x-mp3": "audio/mpeg",
    "audio/x-mpeg": "audio/mpeg",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/vnd.wave": "audio/wav",
    "video/x-quicktime": "video/quicktime",
}

_MP4_BRANDS: frozenset[bytes] = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso3",
        b"iso4",
        b"iso5",
        b"iso6",
        b"iso7",
        b"iso8",
        b"iso9",
        b"mp41",
        b"mp42",
        b"avc1",
        b"M4V ",
        b"M4A ",
        b"M4B ",
        b"M4P ",
        b"f4v ",
        b"f4p ",
        b"f4a ",
        b"f4b ",
        b"dash",
        b"av01",
        b"hev1",
        b"hvc1",
        b"mp71",
        b"MSNV",
    }
)

_JPEG_SOF_MARKERS: frozenset[int] = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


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


def _normalize_declared_ext(declared_ext: str) -> str:
    return (declared_ext or "").strip().lstrip(".").lower()


def _normalize_declared_mime(declared_mime: str) -> str:
    base = (declared_mime or "").split(";", 1)[0].strip().lower()
    return _MIME_ALIASES.get(base, base)


def _extract_ext_from_filename(filename: str) -> str:
    decoded = unquote(filename or "")
    basename = decoded.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if "." not in basename:
        return ""
    return basename.rsplit(".", 1)[1].strip().lower()


def _parse_png_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) >= 24 and prefix[12:16] == b"IHDR":
        width, height = struct.unpack(">II", prefix[16:24])
        if width > 0 and height > 0:
            return int(width), int(height)
    return None, None


def _parse_gif_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) >= 10:
        width, height = struct.unpack("<HH", prefix[6:10])
        if width > 0 and height > 0:
            return int(width), int(height)
    return None, None


def _parse_webp_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    if len(prefix) < 20:
        return None, None
    chunk_type = prefix[12:16]
    if chunk_type == b"VP8X" and len(prefix) >= 30:
        width = int.from_bytes(prefix[24:27], "little") + 1
        height = int.from_bytes(prefix[27:30], "little") + 1
        if width > 0 and height > 0:
            return width, height
    elif chunk_type == b"VP8L" and len(prefix) >= 25 and prefix[20] == 0x2F:
        bits = struct.unpack("<I", prefix[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        if width > 0 and height > 0:
            return width, height
    elif chunk_type == b"VP8 " and len(prefix) >= 30 and prefix[23:26] == b"\x9d\x01\x2a":
        width = struct.unpack("<H", prefix[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", prefix[28:30])[0] & 0x3FFF
        if width > 0 and height > 0:
            return width, height
    return None, None


def _parse_jpeg_dimensions(prefix: bytes) -> tuple[int | None, int | None]:
    length = len(prefix)
    idx = 2
    while idx < length:
        if prefix[idx] != 0xFF:
            idx += 1
            continue
        while idx < length and prefix[idx] == 0xFF:
            idx += 1
        if idx >= length:
            break
        marker = prefix[idx]
        idx += 1
        # Standalone markers without length payload
        if marker in {0x00, 0x01} or 0xD0 <= marker <= 0xD8:
            continue
        if marker in {0xD9, 0xDA}:
            break
        if idx + 2 > length:
            break
        seg_len = struct.unpack(">H", prefix[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > length:
            break
        if marker in _JPEG_SOF_MARKERS and seg_len >= 7:
            height, width = struct.unpack(">HH", prefix[idx + 3 : idx + 7])
            if width > 0 and height > 0:
                return int(width), int(height)
            return None, None
        idx += seg_len
    return None, None


def _read_ebml_vint(data: bytes, offset: int) -> tuple[int, int] | None:
    """Decode an EBML variable-size integer, returning ``(value, next_offset)`` or ``None``."""
    if offset >= len(data):
        return None
    first = data[offset]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        length += 1
        mask >>= 1
    if length > 8 or offset + length > len(data):
        return None
    value = first & (mask - 1)
    for i in range(1, length):
        value = (value << 8) | data[offset + i]
    return value, offset + length


def _sniff_webm(prefix: bytes) -> bool:
    """Check EBML header signature and verify DocType is ``webm`` within the bounded prefix."""
    if len(prefix) < 4 or prefix[0:4] != b"\x1a\x45\xdf\xa3":
        return False
    size_res = _read_ebml_vint(prefix, 4)
    if size_res is None:
        return False
    ebml_size, header_start = size_res
    header_end = min(len(prefix), header_start + ebml_size)
    pos = header_start
    while pos + 2 <= header_end:
        id_start = pos
        if prefix[pos : pos + 2] == b"\x42\x82":
            len_res = _read_ebml_vint(prefix, pos + 2)
            if len_res is None:
                return False
            str_len, str_start = len_res
            str_end = str_start + str_len
            if str_end > len(prefix):
                return False
            doc_type = prefix[str_start:str_end].rstrip(b"\x00").lower()
            return doc_type == b"webm"
        # Advance across sibling EBML header elements if possible
        first = prefix[pos]
        id_len = 1
        id_mask = 0x80
        while id_len <= 4 and not (first & id_mask):
            id_len += 1
            id_mask >>= 1
        if id_len > 4 or pos + id_len > header_end:
            break
        elem_len_res = _read_ebml_vint(prefix, pos + id_len)
        if elem_len_res is None:
            break
        elem_size, elem_data_start = elem_len_res
        next_pos = elem_data_start + elem_size
        if next_pos <= id_start or next_pos > header_end:
            break
        pos = next_pos
    return False


def _sniff_ftyp(prefix: bytes) -> str | None:
    """Distinguish ISO BMFF MP4 from Apple QuickTime MOV using ``ftyp`` major/compatible brands."""
    if len(prefix) < 12 or prefix[4:8] != b"ftyp":
        return None
    box_size = struct.unpack(">I", prefix[0:4])[0]
    major = prefix[8:12]
    compat_start = 16
    if box_size == 1:
        if len(prefix) < 20:
            return None
        ext_size = struct.unpack(">Q", prefix[8:16])[0]
        major = prefix[16:20]
        compat_start = 24
        box_end = min(len(prefix), ext_size) if ext_size >= 24 else len(prefix)
    elif box_size == 0:
        box_end = len(prefix)
    elif box_size >= 12:
        box_end = min(len(prefix), box_size)
    else:
        return None

    compat_brands: list[bytes] = []
    pos = compat_start
    while pos + 4 <= box_end:
        compat_brands.append(prefix[pos : pos + 4])
        pos += 4

    has_mp4_brand = major in _MP4_BRANDS or any(b in _MP4_BRANDS for b in compat_brands)
    if major == b"qt  " and not has_mp4_brand:
        return "video/quicktime"
    if has_mp4_brand:
        return "video/mp4"
    if b"qt  " in compat_brands:
        return "video/quicktime"
    return None


def _sniff_mp3(prefix: bytes) -> bool:
    """Match ID3v2 header or valid MPEG audio frame sync header."""
    if prefix.startswith(b"ID3"):
        if len(prefix) < 10:
            return False
        ver_major = prefix[3]
        ver_minor = prefix[4]
        size_bytes = prefix[6:10]
        return ver_major < 0xFF and ver_minor < 0xFF and all(b < 0x80 for b in size_bytes)
    if len(prefix) >= 3 and prefix[0] == 0xFF and (prefix[1] & 0xE0) == 0xE0:
        mpeg_ver = (prefix[1] >> 3) & 0x03
        layer = (prefix[1] >> 1) & 0x03
        bitrate_idx = (prefix[2] >> 4) & 0x0F
        sample_rate_idx = (prefix[2] >> 2) & 0x03
        return mpeg_ver != 0x01 and layer != 0x00 and bitrate_idx != 0x0F and sample_rate_idx != 0x03
    return False


def sniff_media_header(
    prefix: bytes,
    declared_ext: str,
    declared_mime: str = "",
) -> tuple[str, str, int | None, int | None]:
    """Validate declared ext/MIME against magic bytes using pure stdlib parsing.

    Returns ``(canonical_mime, canonical_ext, width, height)``. Raises
    ``LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, ...)`` on any
    unsupported format, empty input, or extension/MIME/magic-byte mismatch.

    Note: Container header validation cannot guarantee that a browser supports
    every internal audio/video codec inside an MP4, MOV, WebM, or OGG stream.
    """
    if not prefix:
        raise LocalArtifactsError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, "Empty media upload is not allowed.")

    ext = _normalize_declared_ext(declared_ext)
    if ext not in EXT_TO_MEDIA_MIME:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported media file extension: {declared_ext!r}.",
        )
    expected_mime = EXT_TO_MEDIA_MIME[ext]
    canonical_ext = MEDIA_MIME_TO_EXT[expected_mime]

    norm_mime = _normalize_declared_mime(declared_mime)
    if norm_mime and norm_mime != "application/octet-stream":
        if norm_mime not in MEDIA_MIME_TO_EXT:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Unsupported media Content-Type: {declared_mime!r}.",
            )
        if norm_mime != expected_mime:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Content-Type {norm_mime!r} does not match file extension '.{canonical_ext}'.",
            )

    sniffed_mime: str | None = None
    width: int | None = None
    height: int | None = None

    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        sniffed_mime = "image/png"
        width, height = _parse_png_dimensions(prefix)
    elif prefix.startswith((b"GIF87a", b"GIF89a")):
        sniffed_mime = "image/gif"
        width, height = _parse_gif_dimensions(prefix)
    elif len(prefix) >= 12 and prefix[0:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        sniffed_mime = "image/webp"
        width, height = _parse_webp_dimensions(prefix)
    elif prefix.startswith(b"\xff\xd8\xff"):
        sniffed_mime = "image/jpeg"
        width, height = _parse_jpeg_dimensions(prefix)
    elif len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        sniffed_mime = _sniff_ftyp(prefix)
    elif prefix.startswith(b"\x1a\x45\xdf\xa3"):
        if _sniff_webm(prefix):
            sniffed_mime = "video/webm"
    elif len(prefix) >= 12 and prefix[0:4] == b"RIFF" and prefix[8:12] == b"WAVE":
        sniffed_mime = "audio/wav"
    elif len(prefix) >= 4 and prefix[0:4] == b"OggS":
        sniffed_mime = "audio/ogg"
    elif _sniff_mp3(prefix):
        sniffed_mime = "audio/mpeg"

    if sniffed_mime is None:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Unrecognized or unsupported media content for extension '.{canonical_ext}'.",
        )
    if sniffed_mime != expected_mime:
        raise LocalArtifactsError(
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Media content ({sniffed_mime}) does not match declared extension '.{canonical_ext}'.",
        )
    return sniffed_mime, canonical_ext, width, height


async def _wait_task_settled(task: asyncio.Task[Any]) -> tuple[Any, BaseException | None, asyncio.CancelledError | None]:
    """Wait until a thread-backed task finishes even if repeated CancelledError arrives."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:  # noqa: BLE001 - task.exception() is returned to caller below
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
        if not declared_ext or declared_ext not in EXT_TO_MEDIA_MIME:
            raise LocalArtifactsError(
                ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"Unsupported media file extension in filename {filename!r}.",
            )
        # Validate declared MIME early before acquiring slot / touching stream if clearly invalid.
        norm_mime = _normalize_declared_mime(content_type)
        expected_mime = EXT_TO_MEDIA_MIME[declared_ext]
        if norm_mime and norm_mime != "application/octet-stream":
            if norm_mime not in MEDIA_MIME_TO_EXT:
                raise LocalArtifactsError(
                    ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    f"Unsupported media Content-Type: {content_type!r}.",
                )
            if norm_mime != expected_mime:
                raise LocalArtifactsError(
                    ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                    f"Content-Type {norm_mime!r} does not match extension '.{MEDIA_MIME_TO_EXT[expected_mime]}'.",
                )

        async with self.coordinator.acquire_staging_slot():
            prefix = bytearray()
            remainder_slices: list[bytes] = []
            prefix_bytes_seen = 0
            sniffed = False
            canonical_mime = ""
            canonical_ext = ""
            width: int | None = None
            height: int | None = None
            safe_filename = ""
            media_id = ""
            tmp_file_path: Path | None = None
            final_file_path: Path | None = None
            fh: Any = None
            inflight: asyncio.Task[Any] | None = None
            hasher = hashlib.sha256()
            size_bytes = 0
            created_tmp = False

            def _ensure_dirs_and_open(target: Path) -> Any:
                self.media_dir.mkdir(parents=True, exist_ok=True)
                target.parent.mkdir(parents=True, exist_ok=True)
                if _IS_POSIX:
                    with contextlib.suppress(OSError):
                        os.chmod(self.media_dir, 0o750)
                        os.chmod(target.parent, 0o750)
                return open(target, "wb")  # noqa: SIM115

            def _finalize_sync(handle: Any, target: Path) -> None:
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                if _IS_POSIX:
                    os.chmod(target, 0o640)

            async def _write_slice(data: bytes) -> None:
                nonlocal inflight
                assert fh is not None
                task = asyncio.create_task(asyncio.to_thread(fh.write, data))
                inflight = task
                _res, exc, cancelled = await _wait_task_settled(task)
                inflight = None
                if cancelled is not None:
                    raise cancelled
                if exc is not None:
                    raise exc

            try:
                async for raw_chunk in stream:
                    if not raw_chunk:
                        continue
                    view = memoryview(raw_chunk)
                    offset = 0
                    while offset < len(view):
                        step = min(MEDIA_STREAM_CHUNK_BYTES, len(view) - offset)
                        piece = bytes(view[offset : offset + step])
                        offset += step

                        if not sniffed:
                            if prefix_bytes_seen + len(piece) > max_bytes:
                                raise LocalArtifactsError(
                                    ErrorCode.PAYLOAD_TOO_LARGE,
                                    f"Media upload exceeds maximum allowed size of {max_bytes} bytes.",
                                )
                            needed = MEDIA_STREAM_CHUNK_BYTES - len(prefix)
                            if needed > 0:
                                take = piece[:needed]
                                prefix.extend(take)
                                prefix_bytes_seen += len(take)
                                leftover = piece[needed:]
                                if leftover:
                                    remainder_slices.append(leftover)
                                    prefix_bytes_seen += len(leftover)
                            else:
                                remainder_slices.append(piece)
                                prefix_bytes_seen += len(piece)

                            if len(prefix) >= MEDIA_STREAM_CHUNK_BYTES:
                                canonical_mime, canonical_ext, width, height = sniff_media_header(
                                    bytes(prefix), declared_ext, content_type
                                )
                                sniffed = True
                                safe_filename = sanitize_media_filename(filename, canonical_ext)
                                media_id = generate_id("med")
                                tmp_file_path = self.tmp_path(clean_art, media_id)
                                final_file_path = self.media_path(clean_art, media_id, canonical_ext)
                                # Track staging before creating the file on disk (P0 #1).
                                self._enter_staging_manual(tmp_file_path)
                                open_task = asyncio.create_task(
                                    asyncio.to_thread(_ensure_dirs_and_open, tmp_file_path)
                                )
                                inflight = open_task
                                opened_fh, exc, cancelled = await _wait_task_settled(open_task)
                                inflight = None
                                if cancelled is not None:
                                    if opened_fh is not None:
                                        ct = asyncio.create_task(asyncio.to_thread(opened_fh.close))
                                        await _wait_task_settled(ct)
                                    created_tmp = tmp_file_path.exists()
                                    raise cancelled
                                if exc is not None:
                                    created_tmp = tmp_file_path.exists()
                                    raise exc
                                fh = opened_fh
                                created_tmp = True

                                # Flush prefix + any leftover from the chunk that crossed 64 KiB
                                prefix_bytes = bytes(prefix)
                                hasher.update(prefix_bytes)
                                await _write_slice(prefix_bytes)
                                size_bytes += len(prefix_bytes)
                                prefix.clear()
                                for rem in remainder_slices:
                                    hasher.update(rem)
                                    await _write_slice(rem)
                                    size_bytes += len(rem)
                                remainder_slices.clear()
                        else:
                            if size_bytes + len(piece) > max_bytes:
                                raise LocalArtifactsError(
                                    ErrorCode.PAYLOAD_TOO_LARGE,
                                    f"Media upload exceeds maximum allowed size of {max_bytes} bytes.",
                                )
                            hasher.update(piece)
                            await _write_slice(piece)
                            size_bytes += len(piece)

                # Stream hit EOF before reaching 64 KiB (short valid file or empty upload)
                if not sniffed:
                    if len(prefix) == 0:
                        raise LocalArtifactsError(
                            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                            "Empty media upload is not allowed.",
                        )
                    canonical_mime, canonical_ext, width, height = sniff_media_header(
                        bytes(prefix), declared_ext, content_type
                    )
                    sniffed = True
                    safe_filename = sanitize_media_filename(filename, canonical_ext)
                    media_id = generate_id("med")
                    tmp_file_path = self.tmp_path(clean_art, media_id)
                    final_file_path = self.media_path(clean_art, media_id, canonical_ext)
                    self._enter_staging_manual(tmp_file_path)
                    open_task = asyncio.create_task(
                        asyncio.to_thread(_ensure_dirs_and_open, tmp_file_path)
                    )
                    inflight = open_task
                    opened_fh, exc, cancelled = await _wait_task_settled(open_task)
                    inflight = None
                    if cancelled is not None:
                        if opened_fh is not None:
                            ct = asyncio.create_task(asyncio.to_thread(opened_fh.close))
                            await _wait_task_settled(ct)
                        created_tmp = tmp_file_path.exists()
                        raise cancelled
                    if exc is not None:
                        created_tmp = tmp_file_path.exists()
                        raise exc
                    fh = opened_fh
                    created_tmp = True

                    prefix_bytes = bytes(prefix)
                    hasher.update(prefix_bytes)
                    await _write_slice(prefix_bytes)
                    size_bytes += len(prefix_bytes)
                    prefix.clear()

                assert fh is not None and tmp_file_path is not None and final_file_path is not None
                handle_to_finalize = fh
                fh = None
                fin_task = asyncio.create_task(
                    asyncio.to_thread(_finalize_sync, handle_to_finalize, tmp_file_path)
                )
                inflight = fin_task
                _fin_res, fin_exc, fin_cancelled = await _wait_task_settled(fin_task)
                inflight = None
                if fin_cancelled is not None:
                    raise fin_cancelled
                if fin_exc is not None:
                    raise fin_exc

                return StagedMediaFile(
                    media_id=media_id,
                    artifact_id=clean_art,
                    filename=safe_filename,
                    mime_type=canonical_mime,
                    ext=canonical_ext,
                    size_bytes=size_bytes,
                    sha256=hasher.hexdigest(),
                    tmp_path=tmp_file_path,
                    final_path=final_file_path,
                    width=width,
                    height=height,
                    duration_ms=None,
                )
            except BaseException:
                if inflight is not None:
                    res, _exc, _cancelled = await _wait_task_settled(inflight)
                    inflight = None
                    if fh is None and hasattr(res, "close"):
                        fh = res
                if fh is not None:
                    close_task = asyncio.create_task(asyncio.to_thread(fh.close))
                    await _wait_task_settled(close_task)
                    fh = None
                if created_tmp and tmp_file_path is not None:
                    await self.coordinator.remove_file_safe(tmp_file_path)
                raise
            finally:
                if tmp_file_path is not None:
                    self._exit_staging_manual(tmp_file_path)

    def _enter_staging_manual(self, path: Path) -> None:
        self.coordinator._active_staging.add(path.resolve())

    def _exit_staging_manual(self, path: Path) -> None:
        self.coordinator._active_staging.discard(path.resolve())
