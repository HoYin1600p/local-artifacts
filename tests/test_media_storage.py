"""Tests for WP-1 media storage, magic-byte sniffing, P0 coordination/cancellation, migrations, and quotas."""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import hashlib
import os
import sqlite3
import struct
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.constants import (
    MEDIA_STREAM_CHUNK_BYTES,
    ErrorCode,
    Harness,
)
from local_artifacts.core.contracts import MediaRepository
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import PublishArtifactRequest, UpdateArtifactRequest
from local_artifacts.core.protocol import SSE_ARTIFACT_UPDATED, SSE_MEDIA_CHANGED
from local_artifacts.server.db import SCHEMA_V1_SQL, ArtifactDatabase
from local_artifacts.server.media_sniff import validate_ext_and_mime
from local_artifacts.server.media_store import (
    AsyncFileReader,
    MediaLifecycleCoordinator,
    MediaStore,
    _StreamUploadSession,
    sniff_media_header,
)
from local_artifacts.server.pubsub import InMemoryEventBus


def _make_png(width: int = 32, height: int = 24, extra: bytes = b"") -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + ihdr + extra


def _make_gif(width: int = 16, height: int = 12) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_webp_vp8x(width: int = 640, height: int = 480) -> bytes:
    w_bytes = (width - 1).to_bytes(3, "little")
    h_bytes = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w_bytes + h_bytes
    total_size = 4 + 8 + len(payload)
    return b"RIFF" + struct.pack("<I", total_size) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8l(width: int = 120, height: int = 90) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    total_size = 4 + 8 + len(payload)
    return b"RIFF" + struct.pack("<I", total_size) + b"WEBP" + b"VP8L" + struct.pack("<I", len(payload)) + payload


def _make_webp_vp8(width: int = 320, height: int = 200) -> bytes:
    # 3-byte frame tag + 3-byte start code 9d 01 2a + LE 16-bit w/h
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height) + b"\x00\x00"
    total_size = 4 + 8 + len(payload)
    return b"RIFF" + struct.pack("<I", total_size) + b"WEBP" + b"VP8 " + struct.pack("<I", len(payload)) + payload


def _make_jpeg(width: int = 800, height: int = 600) -> bytes:
    # SOI + APP0 (minimal) + SOF0 + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 6) + b"JFIF"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_mp4(brand: bytes = b"isom", compat: bytes = b"isomiso2avc1mp41") -> bytes:
    body = b"ftyp" + brand + b"\x00\x00\x02\x00" + compat
    return struct.pack(">I", len(body) + 4) + body


def _make_mov(compat: bytes = b"qt  ") -> bytes:
    body = b"ftyp" + b"qt  " + b"\x20\x05\x03\x00" + compat
    return struct.pack(">I", len(body) + 4) + body


def _make_webm(doc_type: bytes = b"webm") -> bytes:
    dt_elem = b"\x42\x82" + bytes([0x80 | len(doc_type)]) + doc_type
    ver_elem = b"\x42\x86\x81\x01"
    ebml_body = ver_elem + dt_elem
    return b"\x1a\x45\xdf\xa3" + bytes([0x80 | len(ebml_body)]) + ebml_body


def _make_mp3_id3() -> bytes:
    return b"ID3\x03\x00\x00\x00\x00\x00\x00"


def _make_mp3_frame() -> bytes:
    # MPEG-1 Layer III, 128kbps, 44.1kHz
    return b"\xff\xfb\x90\x00"


def _make_wav() -> bytes:
    return b"RIFF\x24\x00\x00\x00WAVEfmt "


def _make_ogg() -> bytes:
    return b"OggS\x00\x02\x00\x00"


async def _chunks_from(data: bytes, chunk_size: int) -> AsyncIterator[bytes]:
    for i in range(0, len(data), chunk_size):
        yield data[i : i + chunk_size]


@pytest.fixture
async def media_env(tmp_path: Path, fake_clock: FakeClock):
    coordinator = MediaLifecycleCoordinator(tmp_path / "media")
    db = ArtifactDatabase(
        tmp_path / "artifacts.db",
        clock=fake_clock,
        public_base_url="https://artifacts.example.ts.net",
        media_coordinator=coordinator,
    )
    await db.open()
    db.set_event_bus(InMemoryEventBus())
    store = MediaStore(db.media_dir, coordinator)
    yield db, store, coordinator, fake_clock
    await db.close()


async def _publish_art(db: ArtifactDatabase, *, client_id: str = "client-a") -> str:
    summary, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Media Test",
            html="<p>media</p>",
            harness=Harness.STANDALONE,
            origin_client_id=client_id,
        ),
        public_base_url="https://artifacts.example.ts.net",
    )
    return summary.artifact_id


def test_sniff_all_10_formats_and_dimensions() -> None:
    assert sniff_media_header(_make_png(123, 456), "png", "image/png") == ("image/png", "png", 123, 456)
    assert sniff_media_header(_make_jpeg(640, 480), "jpeg", "image/jpg; charset=binary") == (
        "image/jpeg",
        "jpg",
        640,
        480,
    )
    assert sniff_media_header(_make_gif(16, 12), "gif", "") == ("image/gif", "gif", 16, 12)
    assert sniff_media_header(_make_webp_vp8x(800, 600), "webp", "image/webp") == ("image/webp", "webp", 800, 600)
    assert sniff_media_header(_make_webp_vp8l(120, 90), "webp", "application/octet-stream") == (
        "image/webp",
        "webp",
        120,
        90,
    )
    assert sniff_media_header(_make_webp_vp8(320, 200), "webp", "image/webp") == ("image/webp", "webp", 320, 200)
    assert sniff_media_header(_make_mp4(), "mp4", "video/mp4") == ("video/mp4", "mp4", None, None)
    assert sniff_media_header(_make_mov(), "mov", "video/quicktime") == ("video/quicktime", "mov", None, None)
    # Real-world iPhone/FFmpeg .mov with major="qt  " and "isom" in compatible brands
    assert sniff_media_header(_make_mov(compat=b"qt  isom"), "mov", "video/quicktime") == (
        "video/quicktime",
        "mov",
        None,
        None,
    )
    assert sniff_media_header(_make_webm(), "webm", "video/webm") == ("video/webm", "webm", None, None)
    assert sniff_media_header(_make_mp3_id3(), "mp3", "audio/mp3") == ("audio/mpeg", "mp3", None, None)
    assert sniff_media_header(_make_mp3_frame(), "mp3", "audio/mpeg") == ("audio/mpeg", "mp3", None, None)
    assert sniff_media_header(_make_wav(), "wav", "audio/x-wav") == ("audio/wav", "wav", None, None)
    assert sniff_media_header(_make_ogg(), "ogg", "audio/ogg") == ("audio/ogg", "ogg", None, None)


def test_sniff_rejects_dangerous_and_mismatched_formats() -> None:
    bad_cases = [
        (b"", "png", "image/png"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "svg", "image/svg+xml"),
        (b"<svg></svg>", "png", "image/png"),
        (b"<!doctype html><script>alert(1)</script>", "html", "text/html"),
        (b"console.log(1)", "js", "application/javascript"),
        (b"<?xml version='1.0'?>", "xml", "application/xml"),
        (b"%PDF-1.7", "pdf", "application/pdf"),
        (b"ID3foo", "mp3", "audio/mpeg"),
        (b"ID3v2 text", "mp3", "audio/mpeg"),
        (b"ID3\x03\x00\x0f\x00\x00\x00\x00", "mp3", "audio/mpeg"),
        (b"\xff\xff\xff\xff", "mp3", "audio/mpeg"),
        (_make_webm(b"matroska"), "webm", "video/webm"),
        (_make_mov(), "mp4", "video/mp4"),
        (_make_mp4(), "mov", "video/quicktime"),
        (_make_png(), "jpg", "image/jpeg"),
        (_make_png(), "png", "image/jpeg"),
        (_make_gif(), "gif", "image/png"),
    ]
    for data, ext, mime in bad_cases:
        with pytest.raises(LocalArtifactsError) as exc:
            sniff_media_header(data, ext, mime)
        assert exc.value.code == ErrorCode.UNSUPPORTED_MEDIA_TYPE


async def test_fragmented_and_oversized_streaming_and_rejected_never_touches_disk(media_env) -> None:
    db, store, _coord, _clock = media_env
    art_id = await _publish_art(db)

    # Rejected upload must NOT even create media_dir
    with pytest.raises(LocalArtifactsError) as exc:
        await store.stage_upload_stream(
            art_id,
            _chunks_from(b"<svg><script>alert(1)</script></svg>", 4),
            filename="evil.png",
            content_type="image/png",
        )
    assert exc.value.code == ErrorCode.UNSUPPORTED_MEDIA_TYPE
    assert not db.media_dir.exists()

    # Short valid file streamed 1 byte at a time
    tiny_gif = _make_gif(4, 4)
    staged_tiny = await store.stage_upload_stream(
        art_id,
        _chunks_from(tiny_gif, 1),
        filename="../../evil/tiny.gif",
        content_type="image/gif",
    )
    assert staged_tiny.size_bytes == len(tiny_gif)
    assert staged_tiny.sha256 == hashlib.sha256(tiny_gif).hexdigest()
    assert staged_tiny.filename == "tiny.gif"
    assert staged_tiny.width == 4
    assert staged_tiny.height == 4
    assert staged_tiny.tmp_path.exists()

    # Oversized single chunk (> 64 KiB) split cleanly into bounded slices
    big_png = _make_png(100, 100, extra=b"A" * (MEDIA_STREAM_CHUNK_BYTES * 3 + 123))
    staged_big = await store.stage_upload_stream(
        art_id,
        _chunks_from(big_png, len(big_png)),
        filename="big.png",
        content_type="image/png",
    )
    assert staged_big.size_bytes == len(big_png)
    assert staged_big.sha256 == hashlib.sha256(big_png).hexdigest()

    # Exceeding max_bytes rejects with PAYLOAD_TOO_LARGE and leaves no .tmp
    with pytest.raises(LocalArtifactsError) as exc_big:
        await store.stage_upload_stream(
            art_id,
            _chunks_from(big_png, 32 * 1024),
            filename="too_big.png",
            content_type="image/png",
            max_bytes=1024,
        )
    assert exc_big.value.code == ErrorCode.PAYLOAD_TOO_LARGE
    tmp_left = list((db.media_dir / art_id).glob("*.tmp"))
    # Only the two previous valid staged files should remain
    assert len(tmp_left) == 2


async def test_p0_1_pause_between_rename_and_commit_vs_gc(media_env, monkeypatch: pytest.MonkeyPatch) -> None:
    db, store, _coord, _clock = media_env
    art_id = await _publish_art(db)
    png = _make_png(10, 10)
    staged = await store.stage_upload_stream(art_id, _chunks_from(png, 1024), filename="race.png")

    renamed_evt = asyncio.Event()
    proceed_evt = asyncio.Event()
    real_replace = os.replace

    def paused_replace(src, dst):
        real_replace(src, dst)
        renamed_evt.set()

    monkeypatch.setattr(os, "replace", paused_replace)

    conn = db._require_writer()
    orig_exec = conn.execute

    async def pause_before_commit(sql: str, *args, **kwargs):
        if sql == "COMMIT" and renamed_evt.is_set():
            await proceed_evt.wait()
        return await orig_exec(sql, *args, **kwargs)

    conn.execute = pause_before_commit  # type: ignore[method-assign]

    upload_task = asyncio.create_task(
        db.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
    )
    await asyncio.wait_for(renamed_evt.wait(), timeout=2.0)

    # Start GC right between os.replace and COMMIT
    gc_task = asyncio.create_task(db.prune_media_orphans(tmp_grace_sec=0))
    await asyncio.sleep(0.05)
    assert not gc_task.done(), "GC must block on coordinator lock while finalization is in flight"

    proceed_evt.set()
    rec, replayed = await upload_task
    stats = await gc_task
    conn.execute = orig_exec  # type: ignore[method-assign]

    assert replayed is False
    assert stats.orphan_files_removed == 0
    assert staged.final_path.exists()
    assert await db.get_artifact_media_row(art_id, rec.media_id) is not None


async def test_p0_1_active_staging_older_than_grace_is_never_deleted(media_env) -> None:
    db, store, coord, _clock = media_env
    art_id = await _publish_art(db)
    art_dir = store.artifact_dir(art_id)
    art_dir.mkdir(parents=True, exist_ok=True)

    active_tmp = art_dir / ".med_0123456789abcdef.tmp"
    active_tmp.write_bytes(_make_png(2, 2))
    old_ts = time.time() - 3600
    os.utime(active_tmp, (old_ts, old_ts))

    async with coord.track_staging(active_tmp):
        stats = await db.prune_media_orphans(tmp_grace_sec=10)
        assert stats.tmp_removed == 0
        assert active_tmp.exists()

    # Once staging finishes, GC reclaims the stale .tmp
    stats_after = await db.prune_media_orphans(tmp_grace_sec=10)
    assert stats_after.tmp_removed == 1
    assert not active_tmp.exists()


async def test_p0_2_uncertain_commit_retains_file_and_precommit_failure_cleans(media_env) -> None:
    db, store, _coord, _clock = media_env
    art_id = await _publish_art(db)

    # Case 1: COMMIT actually succeeds, then CancelledError arrives -> final_path MUST remain!
    staged1 = await store.stage_upload_stream(
        art_id, _chunks_from(_make_png(8, 8), 1024), filename="uncertain_ok.png"
    )
    conn = db._require_writer()
    orig_exec = conn.execute
    fired = False

    async def commit_then_cancel(sql: str, *args, **kwargs):
        nonlocal fired
        res = await orig_exec(sql, *args, **kwargs)
        if not fired and sql == "COMMIT":
            fired = True
            raise asyncio.CancelledError()
        return res

    conn.execute = commit_then_cancel  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await db.insert_artifact_media(
            staged1,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
    conn.execute = orig_exec  # type: ignore[method-assign]
    assert staged1.final_path.exists()
    assert await db.get_artifact_media_row(art_id, staged1.media_id) is not None

    # Case 2: COMMIT raises OperationalError before committing & reader check confirms absent -> unlinks final_path
    staged2 = await store.stage_upload_stream(
        art_id, _chunks_from(_make_png(9, 9), 1024), filename="failed_commit.png"
    )
    fired2 = False

    async def fail_commit(sql: str, *args, **kwargs):
        nonlocal fired2
        if not fired2 and sql == "COMMIT":
            fired2 = True
            raise sqlite3.OperationalError("simulated disk error")
        return await orig_exec(sql, *args, **kwargs)

    conn.execute = fail_commit  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError):
        await db.insert_artifact_media(
            staged2,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
    conn.execute = orig_exec  # type: ignore[method-assign]
    assert not staged2.final_path.exists()
    assert await db.get_artifact_media_row(art_id, staged2.media_id) is None

    # Case 3: COMMIT fails AND verification query fails (truly uncertain) -> retains final_path
    staged3 = await store.stage_upload_stream(
        art_id, _chunks_from(_make_png(7, 7), 1024), filename="truly_uncertain.png"
    )
    orig_check = db._check_media_committed_shielded
    fired3 = False

    async def fail_commit3(sql: str, *args, **kwargs):
        nonlocal fired3
        if not fired3 and sql == "COMMIT":
            fired3 = True
            raise sqlite3.OperationalError("simulated uncertain commit")
        return await orig_exec(sql, *args, **kwargs)

    async def fail_check(_mid: str) -> bool:
        raise sqlite3.OperationalError("reader unavailable")

    conn.execute = fail_commit3  # type: ignore[method-assign]
    db._check_media_committed_shielded = fail_check  # type: ignore[method-assign]
    with pytest.raises(sqlite3.OperationalError):
        await db.insert_artifact_media(
            staged3,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
    conn.execute = orig_exec  # type: ignore[method-assign]
    db._check_media_committed_shielded = orig_check  # type: ignore[method-assign]
    assert staged3.final_path.exists()


async def test_p0_4_cancelled_async_file_reader_closes_fd(tmp_path: Path) -> None:
    target = tmp_path / "stream.bin"
    payload = b"0123456789" * 10_000
    target.write_bytes(payload)

    reader = AsyncFileReader()
    await reader.open(target, start=10, end=20_009)
    assert reader.size_bytes == len(payload)

    got = bytearray()
    async for chunk in reader.read_chunks(chunk_size=1024):
        got.extend(chunk)
        if len(got) >= 3072:
            break
    await reader.aclose()
    # On Windows an open FD blocks unlink; succeeding proves the handle is closed.
    assert len(got) == 3072
    assert got == payload[10 : 10 + 3072]

    # 1. Abruptly cancel a consumer using `async with reader2:` while suspended in loop body
    reader2 = AsyncFileReader()
    await reader2.open(target)
    started = asyncio.Event()

    async def consume() -> None:
        async with reader2:
            async for _chunk in reader2.read_chunks(chunk_size=512):
                started.set()
                await asyncio.sleep(10)

    task = asyncio.create_task(consume())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # 2. Abruptly cancel mid-read inside `to_thread(fh.read)`
    reader3 = AsyncFileReader()
    await reader3.open(target)
    gen = reader3.read_chunks(chunk_size=512)
    first_chunk = await gen.__anext__()
    assert len(first_chunk) == 512
    await gen.aclose()

    # 3. Abruptly cancel during `open()` itself
    reader4 = AsyncFileReader()
    open_task = asyncio.create_task(reader4.open(target))
    open_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await open_task
    await reader4.aclose()

    # Must be able to delete file immediately on Windows (zero FD leak).
    target.unlink()
    assert not target.exists()


async def test_windows_deferred_unlink_on_sharing_violation(
    media_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, store, coord, _clock = media_env
    art_id = await _publish_art(db)
    staged = await store.stage_upload_stream(art_id, _chunks_from(_make_png(5, 5), 1024), filename="locked.png")
    rec, _ = await db.insert_artifact_media(
        staged,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id=None,
        max_artifact_bytes=1024 * 1024,
        max_artifact_count=10,
        max_total_bytes=10 * 1024 * 1024,
    )

    locked = True
    real_unlink = Path.unlink

    def fake_unlink(self: Path, missing_ok: bool = False) -> None:
        if locked and self.resolve() == staged.final_path.resolve():
            raise PermissionError(32, "The process cannot access the file because it is being used")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fake_unlink)

    # Logical deletion succeeds even though file is locked
    replayed = await db.delete_artifact_media_with_replay(
        art_id, rec.media_id, actor="agent", idempotency_key="del-med-1"
    )
    assert replayed is False
    assert await db.get_artifact_media_row(art_id, rec.media_id) is None
    assert coord.pending_unlink_count() >= 1

    # Unlock and retry pending unlinks via GC
    locked = False
    stats = await db.prune_media_orphans(tmp_grace_sec=900)
    assert stats.deferred_retried >= 1
    assert not staged.final_path.exists()
    assert coord.pending_unlink_count() == 0


async def test_v1_to_v2_migration_and_cascade_delete(tmp_path: Path, fake_clock: FakeClock) -> None:
    db_path = tmp_path / "v1_upgrade.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(SCHEMA_V1_SQL)
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at_ms) VALUES (1, 'schema_v1', ?)",
            (fake_clock.now_ms(),),
        )
        conn.execute(
            """
            INSERT INTO artifacts (
                artifact_id, title, lifecycle_status, workflow_status, current_version,
                push_mode, debounce_ms, await_input, harness, created_at_ms, updated_at_ms
            ) VALUES ('art_legacy1', 'Legacy', 'active', 'idle', 1, 'explicit_submit', 2000, 0, 'standalone', 1, 1)
            """
        )
        conn.commit()

    db = ArtifactDatabase(db_path, clock=fake_clock)
    await db.open()
    try:
        assert isinstance(db, MediaRepository)
        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
            assert rows == [(1, "schema_v1"), (2, "schema_v2_media")]
    finally:
        await db.close()

    # Repeated open is idempotent
    db2 = ArtifactDatabase(db_path, clock=fake_clock)
    await db2.open()
    try:
        store = MediaStore(db2.media_dir, db2.coordinator)
        staged = await store.stage_upload_stream(
            "art_legacy1", _chunks_from(_make_png(4, 4), 1024), filename="casc.png"
        )
        rec, _ = await db2.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
        assert staged.final_path.exists()
        # Delete artifact -> ON DELETE CASCADE removes media row AND disk dir
        await db2.delete_artifact("art_legacy1")
        assert await db2.get_artifact_media_row("art_legacy1", rec.media_id) is None
        assert not (db2.media_dir / "art_legacy1").exists()
    finally:
        await db2.close()


async def test_reservation_publish_v1_quotas_and_replay(media_env) -> None:
    db, store, _coord, clock = media_env

    # Reserve an artifact ID scoped to client-a
    res = await db.reserve_artifact_id(owner_client_id="client-a", actor="agent", ttl_sec=600)
    assert res.artifact_id.startswith("art_")
    assert await db.check_media_target_owner(res.artifact_id) == "client-a"

    # Cross-client upload rejected
    png = _make_png(16, 16)
    staged_bad = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="x.png")
    with pytest.raises(LocalArtifactsError) as exc_own:
        await db.insert_artifact_media(
            staged_bad,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-b",
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
    assert exc_own.value.code == ErrorCode.FORBIDDEN_USER
    assert not staged_bad.tmp_path.exists()

    # Upload 2 items against reserved artifact ID (with idempotent replay on #1)
    staged1 = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="one.png")
    rec1, rep1 = await db.insert_artifact_media(
        staged1,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id="client-a",
        max_artifact_bytes=len(png) * 2,
        max_artifact_count=2,
        max_total_bytes=len(png) * 3,
        idempotency_key="upl-1",
    )
    assert rep1 is False

    # Replay with same idempotency key succeeds even though quota would reject a 3rd distinct item
    staged1_dup = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="one.png")
    rec1_dup, rep1_dup = await db.insert_artifact_media(
        staged1_dup,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id="client-a",
        max_artifact_bytes=len(png),
        max_artifact_count=1,
        max_total_bytes=len(png),
        idempotency_key="upl-1",
    )
    assert rep1_dup is True
    assert rec1_dup.media_id == rec1.media_id
    assert not staged1_dup.tmp_path.exists()
    assert staged1.final_path.exists()

    # Second distinct item fits
    clock.advance_ms(10)
    staged2 = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="two.png")
    rec2, _ = await db.insert_artifact_media(
        staged2,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id="client-a",
        max_artifact_bytes=len(png) * 2,
        max_artifact_count=2,
        max_total_bytes=len(png) * 3,
    )

    # Third exceeds count quota
    staged3 = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="three.png")
    with pytest.raises(LocalArtifactsError) as exc_cnt:
        await db.insert_artifact_media(
            staged3,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=len(png) * 10,
            max_artifact_count=2,
            max_total_bytes=len(png) * 10,
        )
    assert exc_cnt.value.code == ErrorCode.MEDIA_QUOTA_EXCEEDED

    # Byte quota
    staged4 = await store.stage_upload_stream(res.artifact_id, _chunks_from(png, 1024), filename="four.png")
    with pytest.raises(LocalArtifactsError) as exc_byt:
        await db.insert_artifact_media(
            staged4,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=len(png) * 2,
            max_artifact_count=10,
            max_total_bytes=len(png) * 10,
        )
    assert exc_byt.value.code == ErrorCode.MEDIA_QUOTA_EXCEEDED

    # Global byte quota
    art2_id = await _publish_art(db, client_id="client-a")
    staged5 = await store.stage_upload_stream(art2_id, _chunks_from(png, 1024), filename="five.png")
    with pytest.raises(LocalArtifactsError) as exc_tot:
        await db.insert_artifact_media(
            staged5,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=len(png) * 10,
            max_artifact_count=10,
            max_total_bytes=len(png) * 2,
        )
    assert exc_tot.value.code == ErrorCode.MEDIA_QUOTA_EXCEEDED

    # Publish finalized v1 using reserved_artifact_id
    summary, _ = await db.publish_artifact(
        PublishArtifactRequest(
            title="Finalized",
            html="<img src='/media/" + res.artifact_id + "/" + rec1.media_id + "'>",
            harness=Harness.STANDALONE,
            origin_client_id="client-a",
            reserved_artifact_id=res.artifact_id,
        ),
        public_base_url="https://artifacts.example.ts.net",
        scoped_client_id="client-a",
    )
    assert summary.artifact_id == res.artifact_id
    assert summary.version == 1

    # Full artifact response includes ordered media list
    full = await db.get_artifact(res.artifact_id, public_base_url="https://artifacts.example.ts.net")
    assert [m.media_id for m in full.media] == [rec1.media_id, rec2.media_id]
    assert await db.get_media_quota_usage(res.artifact_id) == (len(png) * 2, 2, len(png) * 2)

    # Expired reservation + its media rows and dir are cleaned by prune_media_orphans
    exp_res = await db.reserve_artifact_id(owner_client_id="client-a", actor="agent", ttl_sec=60)
    exp_staged = await store.stage_upload_stream(exp_res.artifact_id, _chunks_from(png, 1024), filename="exp.png")
    exp_rec, _ = await db.insert_artifact_media(
        exp_staged,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id="client-a",
        max_artifact_bytes=1024 * 1024,
        max_artifact_count=10,
        max_total_bytes=10 * 1024 * 1024,
    )
    clock.advance_ms(61_000)
    stats_exp = await db.prune_media_orphans(tmp_grace_sec=900)
    assert stats_exp.reservations_removed == 1
    assert stats_exp.orphan_dirs_removed >= 1
    assert await db.get_artifact_media_row(exp_res.artifact_id, exp_rec.media_id) is None
    assert not (db.media_dir / exp_res.artifact_id).exists()

    # Explicit delete_reservation removes both media rows and disk dir
    del_res = await db.reserve_artifact_id(owner_client_id="client-a", actor="agent", ttl_sec=600)
    del_staged = await store.stage_upload_stream(del_res.artifact_id, _chunks_from(png, 1024), filename="del.png")
    del_rec, _ = await db.insert_artifact_media(
        del_staged,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id="client-a",
        max_artifact_bytes=1024 * 1024,
        max_artifact_count=10,
        max_total_bytes=10 * 1024 * 1024,
    )
    assert await db.delete_reservation(del_res.artifact_id, scoped_client_id="client-a") is True
    assert await db.get_artifact_media_row(del_res.artifact_id, del_rec.media_id) is None
    assert not (db.media_dir / del_res.artifact_id).exists()


async def test_clean_hourly_prune_zero_sqlite_writes(media_env) -> None:
    db, store, _coord, _clock = media_env
    tx_calls = 0
    orig_tx = db._transaction

    def counting_tx():
        nonlocal tx_calls
        tx_calls += 1
        return orig_tx()

    db._transaction = counting_tx  # type: ignore[method-assign]

    # Case 1: media_dir does not exist, no expired reservations -> zero writes
    stats_empty = await db.prune_media_orphans()
    assert stats_empty.total() == 0
    assert tx_calls == 0

    # Case 2: media_dir exists with valid committed media only -> zero writes
    db._transaction = orig_tx  # type: ignore[method-assign]
    art_id = await _publish_art(db)
    staged = await store.stage_upload_stream(art_id, _chunks_from(_make_png(3, 3), 1024), filename="clean.png")
    await db.insert_artifact_media(
        staged,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id=None,
        max_artifact_bytes=1024 * 1024,
        max_artifact_count=10,
        max_total_bytes=10 * 1024 * 1024,
    )

    tx_calls = 0
    db._transaction = counting_tx  # type: ignore[method-assign]
    stats_clean = await db.prune_media_orphans()
    assert stats_clean.total() == 0
    assert tx_calls == 0
    db._transaction = orig_tx  # type: ignore[method-assign]


async def test_gc_batch_limit_resume_cursor_avoids_starvation(media_env) -> None:
    """Orphans past batch_limit must be collected across subsequent prune_media_orphans calls."""
    db, store, _coord, _clock = media_env
    png = _make_png(2, 2)
    valid_ids: list[str] = []
    # Create 10 valid artifacts with sorted IDs before 2 orphan dirs
    for _ in range(10):
        aid = await _publish_art(db)
        valid_ids.append(aid)
        staged = await store.stage_upload_stream(aid, _chunks_from(png, 1024), filename="ok.png")
        await db.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )

    # Create orphan dirs that sort strictly AFTER all valid art_* hex IDs
    orphan1 = db.media_dir / "art_zzzz_orphan_1"
    orphan2 = db.media_dir / "art_zzzz_orphan_2"
    orphan1.mkdir(parents=True, exist_ok=True)
    orphan2.mkdir(parents=True, exist_ok=True)
    (orphan1 / "med_0000000000000001.png").write_bytes(png)
    (orphan2 / "med_0000000000000002.png").write_bytes(png)

    total_removed = 0
    for _ in range(10):
        stats = await db.prune_media_orphans(batch_limit=6)
        total_removed += stats.orphan_dirs_removed
        if db._gc_resume_after is None and not orphan1.exists() and not orphan2.exists():
            break

    assert total_removed == 2
    assert not orphan1.exists()
    assert not orphan2.exists()
    assert db._gc_resume_after is None


async def test_finalize_sync_fsync_failure_closes_handle_and_removes_tmp(
    media_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, store, _coord, _clock = media_env
    art_id = await _publish_art(db)

    def failing_fsync(_fd: int) -> None:
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="simulated fsync failure"):
        await store.stage_upload_stream(
            art_id, _chunks_from(_make_png(4, 4), 1024), filename="fsync_fail.png"
        )

    art_dir = db.media_dir / art_id
    # If handle were leaked on Windows, remove_file_safe would hit PermissionError and leave .tmp.
    assert list(art_dir.glob("*.tmp")) == []


async def test_global_reservation_and_scoped_publish_permissions(media_env) -> None:
    db, store, _coord, _clock = media_env
    png = _make_png(6, 6)

    # Global reservation (owner_client_id="") + non-empty origin_client_id publishes v1 OK
    global_res = await db.reserve_artifact_id(owner_client_id="", actor="agent", ttl_sec=600)
    staged = await store.stage_upload_stream(global_res.artifact_id, _chunks_from(png, 1024), filename="g.png")
    await db.insert_artifact_media(
        staged,
        public_base_url="https://artifacts.example.ts.net",
        actor="agent",
        scoped_client_id=None,
        max_artifact_bytes=1024 * 1024,
        max_artifact_count=10,
        max_total_bytes=10 * 1024 * 1024,
    )

    # Client-scoped token MUST NOT publish a global reservation
    with pytest.raises(LocalArtifactsError) as exc_global:
        await db.publish_artifact(
            PublishArtifactRequest(
                title="Hijack Global",
                html="<p>no</p>",
                harness=Harness.STANDALONE,
                origin_client_id="client-a",
                reserved_artifact_id=global_res.artifact_id,
            ),
            public_base_url="https://artifacts.example.ts.net",
            scoped_client_id="client-a",
        )
    assert exc_global.value.code == ErrorCode.FORBIDDEN_USER

    # Global agent publishing with non-empty origin_client_id succeeds as v1
    summary, replayed = await db.publish_artifact(
        PublishArtifactRequest(
            title="Global Reserved",
            html="<p>ok</p>",
            harness=Harness.STANDALONE,
            origin_client_id="ws-pc",
            reserved_artifact_id=global_res.artifact_id,
        ),
        public_base_url="https://artifacts.example.ts.net",
        scoped_client_id=None,
    )
    assert replayed is False
    assert summary.artifact_id == global_res.artifact_id
    assert summary.version == 1
    assert summary.origin_client_id == "ws-pc"

    # Client-scoped token MUST NOT publish another client's reservation
    other_res = await db.reserve_artifact_id(owner_client_id="client-b", actor="agent", ttl_sec=600)
    with pytest.raises(LocalArtifactsError) as exc_other:
        await db.publish_artifact(
            PublishArtifactRequest(
                title="Hijack Other",
                html="<p>no</p>",
                harness=Harness.STANDALONE,
                origin_client_id="client-a",
                reserved_artifact_id=other_res.artifact_id,
            ),
            public_base_url="https://artifacts.example.ts.net",
            scoped_client_id="client-a",
        )
    assert exc_other.value.code == ErrorCode.FORBIDDEN_USER


def _drain_queue(q: asyncio.Queue) -> list:
    items = []
    while True:
        try:
            items.append(q.get_nowait())
        except asyncio.QueueEmpty:
            break
    return items


async def test_media_changelog_published_vs_reservation_replay_and_failures(media_env) -> None:
    db, store, _coord, _clock = media_env
    bus: InMemoryEventBus = db._event_bus
    q = bus.subscribe_queue()
    png = _make_png(12, 12)
    try:
        # Reservation upload & delete MUST emit ZERO SSE_MEDIA_CHANGED (live or durable).
        res = await db.reserve_artifact_id(owner_client_id="client-a", actor="agent", ttl_sec=600)
        res_staged = await store.stage_upload_stream(
            res.artifact_id, _chunks_from(png, 1024), filename="res.png"
        )
        res_rec, _ = await db.insert_artifact_media(
            res_staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
        await db.delete_artifact_media_with_replay(
            res.artifact_id, res_rec.media_id, actor="agent", scoped_client_id="client-a"
        )
        assert [e for e in _drain_queue(q) if e.change_type == SSE_MEDIA_CHANGED] == []
        res_changes, _ = await db.read_changes_after(0, artifact_id=res.artifact_id)
        assert [e for e in res_changes if e.change_type == SSE_MEDIA_CHANGED] == []

        # Published upload emits EXACTLY 1 durable row + live event with minimal payload.
        art_id = await _publish_art(db, client_id="client-a")
        _drain_queue(q)
        staged = await store.stage_upload_stream(art_id, _chunks_from(png, 1024), filename="pub.png")
        rec, rep = await db.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
            idempotency_key="upl-evt-1",
        )
        assert rep is False
        live_up = [e for e in _drain_queue(q) if e.change_type == SSE_MEDIA_CHANGED]
        assert len(live_up) == 1
        assert live_up[0].payload == {
            "artifact_id": art_id,
            "action": "uploaded",
            "media_id": rec.media_id,
        }

        # Idempotent upload replay emits NO duplicate event.
        staged_dup = await store.stage_upload_stream(art_id, _chunks_from(png, 1024), filename="pub.png")
        rec_dup, rep_dup = await db.insert_artifact_media(
            staged_dup,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id="client-a",
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
            idempotency_key="upl-evt-1",
        )
        assert rep_dup is True
        assert rec_dup.media_id == rec.media_id
        assert _drain_queue(q) == []

        # Quota failure and auth failure emit NO phantom events.
        staged_q = await store.stage_upload_stream(art_id, _chunks_from(png, 1024), filename="q.png")
        with pytest.raises(LocalArtifactsError) as exc_q:
            await db.insert_artifact_media(
                staged_q,
                public_base_url="https://artifacts.example.ts.net",
                actor="agent",
                scoped_client_id="client-a",
                max_artifact_bytes=1024 * 1024,
                max_artifact_count=1,
                max_total_bytes=10 * 1024 * 1024,
            )
        assert exc_q.value.code == ErrorCode.MEDIA_QUOTA_EXCEEDED
        staged_auth = await store.stage_upload_stream(art_id, _chunks_from(png, 1024), filename="a.png")
        with pytest.raises(LocalArtifactsError) as exc_a:
            await db.insert_artifact_media(
                staged_auth,
                public_base_url="https://artifacts.example.ts.net",
                actor="agent",
                scoped_client_id="client-b",
                max_artifact_bytes=1024 * 1024,
                max_artifact_count=10,
                max_total_bytes=10 * 1024 * 1024,
            )
        assert exc_a.value.code == ErrorCode.FORBIDDEN_USER
        assert _drain_queue(q) == []

        # Published delete emits EXACTLY 1 durable row + live event.
        del_rep = await db.delete_artifact_media_with_replay(
            art_id,
            rec.media_id,
            actor="agent",
            scoped_client_id="client-a",
            idempotency_key="del-evt-1",
        )
        assert del_rep is False
        live_del = [e for e in _drain_queue(q) if e.change_type == SSE_MEDIA_CHANGED]
        assert len(live_del) == 1
        assert live_del[0].payload == {
            "artifact_id": art_id,
            "action": "deleted",
            "media_id": rec.media_id,
        }

        # Idempotent delete replay emits NO duplicate event.
        del_rep2 = await db.delete_artifact_media_with_replay(
            art_id,
            rec.media_id,
            actor="agent",
            scoped_client_id="client-a",
            idempotency_key="del-evt-1",
        )
        assert del_rep2 is True
        assert _drain_queue(q) == []

        durable, _ = await db.read_changes_after(0, artifact_id=art_id)
        media_durable = [e for e in durable if e.change_type == SSE_MEDIA_CHANGED]
        assert [e.payload["action"] for e in media_durable] == ["uploaded", "deleted"]
    finally:
        bus.unsubscribe_queue(q)


async def test_delete_emits_media_changed_before_fs_cleanup_yields(
    media_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, store, coord, _clock = media_env
    bus: InMemoryEventBus = db._event_bus
    q = bus.subscribe_queue()
    try:
        art_id = await _publish_art(db)
        staged = await store.stage_upload_stream(
            art_id, _chunks_from(_make_png(6, 6), 1024), filename="order.png"
        )
        rec, _ = await db.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
        _drain_queue(q)

        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        real_remove = coord.remove_file_safe

        async def paused_remove(path: Path) -> bool:
            cleanup_started.set()
            await release_cleanup.wait()
            return await real_remove(path)

        monkeypatch.setattr(coord, "remove_file_safe", paused_remove)
        del_task = asyncio.create_task(
            db.delete_artifact_media_with_replay(art_id, rec.media_id, actor="agent")
        )
        await asyncio.wait_for(cleanup_started.wait(), timeout=2.0)

        # SSE_MEDIA_CHANGED MUST already be emitted BEFORE filesystem cleanup finishes.
        pre_events = _drain_queue(q)
        assert len(pre_events) == 1
        assert pre_events[0].change_type == SSE_MEDIA_CHANGED
        assert pre_events[0].payload == {
            "artifact_id": art_id,
            "action": "deleted",
            "media_id": rec.media_id,
        }

        # Concurrent artifact update while delete cleanup is paused gets a strictly higher sequence.
        await db.update_artifact(
            art_id,
            UpdateArtifactRequest(html="<p>v2</p>"),
            public_base_url="https://artifacts.example.ts.net",
        )
        post_events = _drain_queue(q)
        assert any(e.change_type == SSE_ARTIFACT_UPDATED for e in post_events)
        upd_entry = next(e for e in post_events if e.change_type == SSE_ARTIFACT_UPDATED)
        assert pre_events[0].change_seq < upd_entry.change_seq

        release_cleanup.set()
        await del_task
    finally:
        bus.unsubscribe_queue(q)


async def test_media_changelog_commit_cancel_emits_and_uncertain_failure_does_not(
    media_env,
) -> None:
    db, store, _coord, _clock = media_env
    bus: InMemoryEventBus = db._event_bus
    q = bus.subscribe_queue()
    try:
        art_id = await _publish_art(db)
        _drain_queue(q)
        conn = db._require_writer()
        orig_exec = conn.execute

        # Case 1: COMMIT succeeds, then CancelledError hits await -> MUST emit live + durable.
        staged1 = await store.stage_upload_stream(
            art_id, _chunks_from(_make_png(5, 5), 1024), filename="cancel_ok.png"
        )
        fired1 = False

        async def commit_then_cancel(sql: str, *args, **kwargs):
            nonlocal fired1
            res = await orig_exec(sql, *args, **kwargs)
            if not fired1 and sql == "COMMIT":
                fired1 = True
                raise asyncio.CancelledError()
            return res

        conn.execute = commit_then_cancel  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await db.insert_artifact_media(
                staged1,
                public_base_url="https://artifacts.example.ts.net",
                actor="agent",
                scoped_client_id=None,
                max_artifact_bytes=1024 * 1024,
                max_artifact_count=10,
                max_total_bytes=10 * 1024 * 1024,
            )
        conn.execute = orig_exec  # type: ignore[method-assign]
        ev1 = [e for e in _drain_queue(q) if e.change_type == SSE_MEDIA_CHANGED]
        assert len(ev1) == 1
        assert ev1[0].payload["media_id"] == staged1.media_id
        durable1, _ = await db.read_changes_after(0, artifact_id=art_id)
        assert any(
            e.change_type == SSE_MEDIA_CHANGED and e.payload["media_id"] == staged1.media_id
            for e in durable1
        )

        # Case 2: COMMIT fails AND verification fails (truly uncertain) -> MUST NOT fabricate event.
        staged2 = await store.stage_upload_stream(
            art_id, _chunks_from(_make_png(6, 6), 1024), filename="uncertain_fail.png"
        )
        orig_check = db._check_media_committed_shielded
        fired2 = False

        async def fail_commit(sql: str, *args, **kwargs):
            nonlocal fired2
            if not fired2 and sql == "COMMIT":
                fired2 = True
                raise sqlite3.OperationalError("simulated uncertain commit")
            return await orig_exec(sql, *args, **kwargs)

        async def fail_check(_mid: str) -> bool:
            raise sqlite3.OperationalError("reader down")

        conn.execute = fail_commit  # type: ignore[method-assign]
        db._check_media_committed_shielded = fail_check  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await db.insert_artifact_media(
                staged2,
                public_base_url="https://artifacts.example.ts.net",
                actor="agent",
                scoped_client_id=None,
                max_artifact_bytes=1024 * 1024,
                max_artifact_count=10,
                max_total_bytes=10 * 1024 * 1024,
            )
        conn.execute = orig_exec  # type: ignore[method-assign]
        db._check_media_committed_shielded = orig_check  # type: ignore[method-assign]
        assert _drain_queue(q) == []

        # Case 3: COMMIT raises AFTER actually committing AND verification confirms True -> emits live!
        staged3 = await store.stage_upload_stream(
            art_id, _chunks_from(_make_png(7, 7), 1024), filename="uncertain_committed.png"
        )
        fired3 = False

        async def commit_then_err(sql: str, *args, **kwargs):
            nonlocal fired3
            res = await orig_exec(sql, *args, **kwargs)
            if not fired3 and sql == "COMMIT":
                fired3 = True
                raise sqlite3.OperationalError("connection blip after commit")
            return res

        conn.execute = commit_then_err  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await db.insert_artifact_media(
                staged3,
                public_base_url="https://artifacts.example.ts.net",
                actor="agent",
                scoped_client_id=None,
                max_artifact_bytes=1024 * 1024,
                max_artifact_count=10,
                max_total_bytes=10 * 1024 * 1024,
            )
        conn.execute = orig_exec  # type: ignore[method-assign]
        ev3 = [e for e in _drain_queue(q) if e.change_type == SSE_MEDIA_CHANGED]
        assert len(ev3) == 1
        assert ev3[0].payload["media_id"] == staged3.media_id
    finally:
        bus.unsubscribe_queue(q)


async def test_media_equal_timestamp_orders_deterministically_by_media_id(media_env) -> None:
    db, store, _coord, _clock = media_env
    art_id = await _publish_art(db)
    png = _make_png(4, 4)
    uploaded_ids = []
    for idx in range(3):
        staged = await store.stage_upload_stream(
            art_id, _chunks_from(png, 1024), filename=f"same_{idx}.png"
        )
        rec, _ = await db.insert_artifact_media(
            staged,
            public_base_url="https://artifacts.example.ts.net",
            actor="agent",
            scoped_client_id=None,
            max_artifact_bytes=1024 * 1024,
            max_artifact_count=10,
            max_total_bytes=10 * 1024 * 1024,
        )
        uploaded_ids.append(rec.media_id)

    listed = await db.list_artifact_media(
        art_id, public_base_url="https://artifacts.example.ts.net"
    )
    full = await db.get_artifact(art_id, public_base_url="https://artifacts.example.ts.net")
    expected_order = sorted(uploaded_ids)
    assert [m.media_id for m in listed.items] == expected_order
    assert [m.media_id for m in full.media] == expected_order


async def test_stream_upload_exact_limit_and_boundary_crossing_chunk(media_env) -> None:
    """Chunk crossing 64 KiB boundary and exact max_bytes limit must succeed cleanly."""
    db, store, coord, _clock = media_env
    art_id = await _publish_art(db)

    payload = _make_png(16, 16, extra=b"B" * (MEDIA_STREAM_CHUNK_BYTES + 250))

    async def _crossing_chunks() -> AsyncIterator[bytes]:
        # First chunk stops 10 bytes short of 64 KiB; second crosses 64 KiB by 100 bytes.
        split1 = MEDIA_STREAM_CHUNK_BYTES - 10
        split2 = MEDIA_STREAM_CHUNK_BYTES + 100
        yield payload[:split1]
        yield payload[split1:split2]
        yield payload[split2:]

    staged = await store.stage_upload_stream(
        art_id,
        _crossing_chunks(),
        filename="exact.png",
        content_type="image/png",
        max_bytes=len(payload),
    )
    assert staged.size_bytes == len(payload)
    assert staged.sha256 == hashlib.sha256(payload).hexdigest()
    assert staged.tmp_path.exists()
    assert not coord.is_active_staging(staged.tmp_path)

    # One byte smaller than payload must reject with PAYLOAD_TOO_LARGE and clean up.
    with pytest.raises(LocalArtifactsError) as exc:
        await store.stage_upload_stream(
            art_id,
            _crossing_chunks(),
            filename="one_over.png",
            content_type="image/png",
            max_bytes=len(payload) - 1,
        )
    assert exc.value.code == ErrorCode.PAYLOAD_TOO_LARGE
    assert len(list((db.media_dir / art_id).glob("*.tmp"))) == 1


async def test_stream_upload_cancel_during_open_write_and_fsync(
    media_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling during open, write, or fsync must settle worker, close FD, unlink .tmp, and release slot."""
    db, store, coord, _clock = media_env
    art_id = await _publish_art(db)
    art_dir = store.artifact_dir(art_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    png = _make_png(12, 12, extra=b"C" * (MEDIA_STREAM_CHUNK_BYTES + 64))

    # 1. Cancel during open()
    entered_open = asyncio.Event()
    real_open = builtins.open

    def slow_open(file, mode="r", *args, **kwargs):
        if mode == "wb" and str(file).endswith(".tmp"):
            entered_open.set()
            time.sleep(0.05)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", slow_open)
    t_open = asyncio.create_task(
        store.stage_upload_stream(art_id, _chunks_from(png, len(png)), filename="c_open.png")
    )
    await asyncio.wait_for(entered_open.wait(), timeout=2.0)
    t_open.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_open
    monkeypatch.setattr(builtins, "open", real_open)
    assert list(art_dir.glob("*.tmp")) == []
    assert not coord.has_active_staging_under(art_dir)

    # 2. Cancel during write()
    entered_write = asyncio.Event()
    orig_write_slice = _StreamUploadSession._write_slice

    async def slow_write(self: _StreamUploadSession, data: bytes) -> None:
        entered_write.set()
        await asyncio.sleep(5.0)
        await orig_write_slice(self, data)

    monkeypatch.setattr(_StreamUploadSession, "_write_slice", slow_write)
    t_write = asyncio.create_task(
        store.stage_upload_stream(art_id, _chunks_from(png, len(png)), filename="c_write.png")
    )
    await asyncio.wait_for(entered_write.wait(), timeout=2.0)
    t_write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_write
    monkeypatch.setattr(_StreamUploadSession, "_write_slice", orig_write_slice)
    assert list(art_dir.glob("*.tmp")) == []
    assert not coord.has_active_staging_under(art_dir)

    # 3. Cancel during fsync (inside _finalize_sync)
    entered_fsync = asyncio.Event()
    real_fsync = os.fsync

    def slow_fsync(fd: int) -> None:
        entered_fsync.set()
        time.sleep(0.05)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    t_fin = asyncio.create_task(
        store.stage_upload_stream(art_id, _chunks_from(png, len(png)), filename="c_fsync.png")
    )
    await asyncio.wait_for(entered_fsync.wait(), timeout=2.0)
    t_fin.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_fin
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert list(art_dir.glob("*.tmp")) == []
    assert not coord.has_active_staging_under(art_dir)

    # Semaphore capacity must be fully restored after all three cancellations.
    assert coord.acquire_staging_slot()._value == 4


def test_validate_ext_and_mime_accepts_bare_extension() -> None:
    """Shared validator must handle bare extensions like 'png' (not just filenames)."""
    assert validate_ext_and_mime("png", "image/png") == ("image/png", "png")
    assert validate_ext_and_mime(".JPEG", "image/jpg; charset=utf-8") == ("image/jpeg", "jpg")
    assert validate_ext_and_mime("webp", "application/octet-stream") == ("image/webp", "webp")
    with pytest.raises(LocalArtifactsError) as exc:
        validate_ext_and_mime("svg", "image/svg+xml")
    assert exc.value.code == ErrorCode.UNSUPPORTED_MEDIA_TYPE
