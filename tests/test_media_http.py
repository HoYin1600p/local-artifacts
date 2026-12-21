"""Tests for RFC 9110 media byte-range serving, media auth, streaming uploads, and quotas."""

from __future__ import annotations

import asyncio
import hashlib
import struct
import zlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import AuthMode, ErrorCode
from local_artifacts.core.contracts import (
    MediaRow,
    StagedMediaFile,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    ArtifactMediaListResponse,
    ArtifactMediaRecord,
    ReserveArtifactResponse,
)
from local_artifacts.core.security import (
    media_token_bucket_expiry,
    sign_media_token,
)
from local_artifacts.server.app import BodySizeLimitMiddleware, create_app
from local_artifacts.server.auth import (
    BROWSER_SESSION_COOKIE_NAME,
    authenticate_media_request,
    issue_browser_session_cookie,
    media_token_remaining_ttl_sec,
)
from local_artifacts.server.media_range import (
    etag_matches_if_none_match,
    if_range_allows_range,
    parse_single_byte_range,
)
from local_artifacts.server.routes_api import create_api_router
from local_artifacts.server.routes_media import create_media_router


def _build_large_valid_png(min_bytes: int = 6 * 1024 * 1024) -> bytes:
    """Build a valid 1x1 PNG padded with an ancillary ``tEXt`` chunk over ``min_bytes``."""

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = _chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    pad_len = max(0, min_bytes - len(sig) - len(ihdr) - len(idat) - 32)
    text = _chunk(b"tEXt", b"pad\x00" + (b"A" * pad_len))
    iend = _chunk(b"IEND", b"")
    return sig + ihdr + text + idat + iend


# ---------------------------------------------------------------------------
# Pure RFC 9110 Range & Conditional Request Engine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "etag", "expected"),
    [
        (None, '"abc"', False),
        ("", '"abc"', False),
        ("*", '"abc"', True),
        (" * ", '"abc"', True),
        ('"abc"', '"abc"', True),
        ('"xyz"', '"abc"', False),
        ('W/"abc"', '"abc"', True),
        ('"other", "abc", "third"', '"abc"', True),
        ('"other", W/"abc"', '"abc"', True),
        ('"a,b", "abc"', '"abc"', True),
        ('"a,b"', '"a,b"', True),
        ('"abc,def"', '"abc"', False),
        ('w/"abc"', '"abc"', False),  # RFC 9110 weak indicator is case-sensitive W/
        ('"abc"', "", False),
    ],
)
def test_etag_matches_if_none_match_table(header: str | None, etag: str, expected: bool) -> None:
    assert etag_matches_if_none_match(header, etag) is expected


@pytest.mark.parametrize(
    ("header", "etag", "expected"),
    [
        (None, '"abc"', True),
        ("", '"abc"', True),
        ("   ", '"abc"', True),
        ('"abc"', '"abc"', True),
        ('"xyz"', '"abc"', False),
        ('W/"abc"', '"abc"', False),
        ('"abc"', 'W/"abc"', False),
        ("Wed, 21 Oct 2015 07:28:00 GMT", '"abc"', False),
        ('"abc", "def"', '"abc"', False),
        ("not-an-etag", '"abc"', False),
    ],
)
def test_if_range_allows_range_table(header: str | None, etag: str, expected: bool) -> None:
    assert if_range_allows_range(header, etag) is expected


@pytest.mark.parametrize(
    ("header", "file_size", "expected"),
    [
        (None, 100, ("none", 0, 99)),
        ("", 100, ("none", 0, 99)),
        ("   ", 100, ("none", 0, 99)),
        ("items=0-10", 100, ("none", 0, 99)),
        ("bytes=0-1, 3-4", 100, ("none", 0, 99)),
        ("bytes=-", 100, ("none", 0, 99)),
        ("bytes=abc-def", 100, ("none", 0, 99)),
        ("bytes=10-5", 100, ("none", 0, 99)),
        ("bytes=0-1-2", 100, ("none", 0, 99)),
        ("bytes =0-5", 100, ("none", 0, 99)),
        ("bytes=0-0", 100, ("range", 0, 0)),
        ("bytes=0-9", 100, ("range", 0, 9)),
        ("bytes=0-999", 100, ("range", 0, 99)),
        ("bytes=50-", 100, ("range", 50, 99)),
        ("bytes=0-", 100, ("range", 0, 99)),
        ("BYTES=10-19", 100, ("range", 10, 19)),
        ("bytes=-10", 100, ("range", 90, 99)),
        ("bytes=-100", 100, ("range", 0, 99)),
        ("bytes=-999", 100, ("range", 0, 99)),
        ("bytes=-0", 100, ("unsatisfiable", 0, 0)),
        ("bytes=100-", 100, ("unsatisfiable", 0, 0)),
        ("bytes=100-150", 100, ("unsatisfiable", 0, 0)),
        ("bytes=0-0", 0, ("unsatisfiable", 0, 0)),
        ("bytes=0-", 0, ("unsatisfiable", 0, 0)),
        ("bytes=-5", 0, ("unsatisfiable", 0, 0)),
        ("bytes=-0", 0, ("unsatisfiable", 0, 0)),
        ("bytes=٠-٥", 100, ("none", 0, 99)),  # non-ASCII digits rejected
    ],
)
def test_parse_single_byte_range_table(
    header: str | None,
    file_size: int,
    expected: tuple[str, int, int],
) -> None:
    assert parse_single_byte_range(header, file_size) == expected


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def test_media_token_remaining_ttl_sec() -> None:
    assert media_token_remaining_ttl_sec("", now_sec=100) is None
    assert media_token_remaining_ttl_sec("not-a-token", now_sec=100) is None
    assert media_token_remaining_ttl_sec("abc.sig", now_sec=100) is None
    assert media_token_remaining_ttl_sec("150.sig", now_sec=100) == 50
    assert media_token_remaining_ttl_sec("90.sig", now_sec=100) == 0


def test_authenticate_media_request_modes_and_isolation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    class _FakeRequest:
        def __init__(
            self,
            *,
            headers: dict[str, str] | None = None,
            cookies: dict[str, str] | None = None,
            query_params: dict[str, str] | None = None,
        ) -> None:
            self.headers = headers or {}
            self.cookies = cookies or {}
            self.query_params = query_params or {}

    now_sec = fake_clock.now_ms() // 1000
    exp = media_token_bucket_expiry(now_sec=now_sec, ttl_sec=600, bucket_sec=300)
    bearer_cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    tok_art1 = sign_media_token(
        bearer_cfg.csrf_secret,
        "art_1",
        expires_at_sec=exp,
        extra_secret=bearer_cfg.browser_token,
    )

    # Valid ?mt= for matching artifact succeeds in BEARER_ONLY
    assert (
        authenticate_media_request(
            _FakeRequest(query_params={"mt": tok_art1}),  # type: ignore[arg-type]
            bearer_cfg,
            "art_1",
            clock=fake_clock,
        )
        == "media_token"
    )

    # Cross-artifact ?mt= rejected
    with pytest.raises(LocalArtifactsError) as exc_cross:
        authenticate_media_request(
            _FakeRequest(query_params={"mt": tok_art1}),  # type: ignore[arg-type]
            bearer_cfg,
            "art_2",
            clock=fake_clock,
        )
    assert exc_cross.value.code == ErrorCode.UNAUTHORIZED

    # Expired ?mt= rejected
    expired_clock = FakeClock((exp + 5) * 1000)
    with pytest.raises(LocalArtifactsError) as exc_exp:
        authenticate_media_request(
            _FakeRequest(query_params={"mt": tok_art1}),  # type: ignore[arg-type]
            bearer_cfg,
            "art_1",
            clock=expired_clock,
        )
    assert exc_exp.value.code == ErrorCode.UNAUTHORIZED

    # Agent and bridge tokens NEVER accepted on /media/
    for bad_tok in (bearer_cfg.agent_token, "test-bridge-token-1"):
        with pytest.raises(LocalArtifactsError) as exc_bad:
            authenticate_media_request(
                _FakeRequest(headers={"Authorization": f"Bearer {bad_tok}"}),  # type: ignore[arg-type]
                bearer_cfg,
                "art_1",
                clock=fake_clock,
            )
        assert exc_bad.value.code == ErrorCode.UNAUTHORIZED

    # Session cookie and browser token succeed
    cookie = issue_browser_session_cookie(bearer_cfg, fake_clock)
    assert (
        authenticate_media_request(
            _FakeRequest(cookies={BROWSER_SESSION_COOKIE_NAME: cookie}),  # type: ignore[arg-type]
            bearer_cfg,
            "art_1",
            clock=fake_clock,
        )
        == "bearer:browser_user"
    )
    assert (
        authenticate_media_request(
            _FakeRequest(headers={"Authorization": f"Bearer {bearer_cfg.browser_token}"}),  # type: ignore[arg-type]
            bearer_cfg,
            "art_1",
            clock=fake_clock,
        )
        == "bearer:browser_user"
    )

    # Tailscale mode rejects ?mt= alone
    with pytest.raises(LocalArtifactsError):
        authenticate_media_request(
            _FakeRequest(query_params={"mt": tok_art1}),  # type: ignore[arg-type]
            server_config,
            "art_1",
            clock=fake_clock,
        )

    # NONE mode allows loopback anonymous
    none_cfg = server_config.model_copy(
        update={
            "auth_mode": AuthMode.NONE,
            "public_base_url": "http://127.0.0.1:8195",
        }
    )
    assert (
        authenticate_media_request(
            _FakeRequest(),  # type: ignore[arg-type]
            none_cfg,
            "art_1",
            clock=fake_clock,
        )
        == "local:anon"
    )


# ---------------------------------------------------------------------------
# Fakes for isolated HTTP route tests (runs independently of WP-1)
# ---------------------------------------------------------------------------


class _FakeReader:
    def __init__(self, data: bytes, *, chunk_size: int = 8) -> None:
        self._data = data
        self.size_bytes = len(data)
        self._chunk_size = chunk_size
        self.close_calls = 0

    async def read_chunks(self, chunk_size: int = 65536) -> AsyncIterator[bytes]:
        step = min(self._chunk_size, chunk_size)
        for i in range(0, len(self._data), step):
            yield self._data[i : i + step]
            await asyncio.sleep(0)

    async def aclose(self) -> None:
        self.close_calls += 1


class _FakeCoordinator:
    def __init__(self) -> None:
        self.removed_paths: list[Path] = []

    async def remove_file_safe(self, path: Path) -> None:
        self.removed_paths.append(path)


class _FakeMediaStore:
    def __init__(self) -> None:
        self.coordinator = _FakeCoordinator()
        self.files: dict[tuple[str, str, str], bytes] = {}
        self.open_calls: int = 0
        self.readers: list[_FakeReader] = []
        self.last_stage_kwargs: dict[str, Any] = {}
        self.stage_bytes_read: int = 0

    async def open_reader(
        self,
        artifact_id: str,
        media_id: str,
        ext: str,
        *,
        start: int = 0,
        end: int | None = None,
    ) -> _FakeReader:
        self.open_calls += 1
        key = (artifact_id, media_id, ext)
        if key not in self.files:
            raise LocalArtifactsError(ErrorCode.MEDIA_NOT_FOUND, "Media file missing.")
        blob = self.files[key]
        slice_end = len(blob) - 1 if end is None else end
        reader = _FakeReader(blob[start : slice_end + 1])
        self.readers.append(reader)
        return reader

    async def stage_upload_stream(
        self,
        artifact_id: str,
        stream: AsyncIterator[bytes],
        *,
        filename: str,
        content_type: str = "",
        max_bytes: int = 100 * 1024 * 1024,
        clock: Any = None,
    ) -> StagedMediaFile:
        self.last_stage_kwargs = {
            "artifact_id": artifact_id,
            "filename": filename,
            "content_type": content_type,
            "max_bytes": max_bytes,
        }
        chunks: list[bytes] = []
        async for chunk in stream:
            self.stage_bytes_read += len(chunk)
            chunks.append(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise LocalArtifactsError(ErrorCode.PAYLOAD_TOO_LARGE, "Too large.")
        mid = "med_" + ("a" * 24)
        digest = hashlib.sha256(data).hexdigest()
        return StagedMediaFile(
            media_id=mid,
            artifact_id=artifact_id,
            filename=filename,
            mime_type=content_type or "image/png",
            ext="png",
            size_bytes=len(data),
            sha256=digest,
            tmp_path=Path(f"/tmp/{mid}.tmp"),
            final_path=Path(f"/tmp/{mid}.png"),
        )


class _FakeMediaDB:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.rows: dict[tuple[str, str], MediaRow] = {}
        self.owners: dict[str, str] = {"art_1": "workstation-a", "art_2": "workstation-b"}
        self.quota_usage: tuple[int, int, int] = (0, 0, 0)
        self.reserved_calls: list[tuple[str, str]] = []
        self.deleted_reservations: list[tuple[str, str | None]] = []
        self.replay_next: bool = False
        self.revoked_clients: list[str] = []

    async def get_artifact_media_row(self, artifact_id: str, media_id: str) -> MediaRow | None:
        return self.rows.get((artifact_id, media_id))

    async def is_bridge_client_revoked(self, client_id: str) -> bool:
        return False

    async def authenticate_client_agent_token(self, token: str) -> str | None:
        return None

    async def reserve_artifact_id(self, *, owner_client_id: str, actor: str, ttl_sec: int = 3600) -> ReserveArtifactResponse:
        self.reserved_calls.append((owner_client_id, actor))
        return ReserveArtifactResponse(artifact_id="art_reserved_1", expires_at_ms=self.clock.now_ms() + ttl_sec * 1000)

    async def delete_reservation(self, artifact_id: str, *, scoped_client_id: str | None = None) -> bool:
        self.deleted_reservations.append((artifact_id, scoped_client_id))
        return artifact_id == "art_reserved_1"

    async def check_media_target_owner(self, artifact_id: str) -> str:
        if artifact_id not in self.owners:
            raise LocalArtifactsError(ErrorCode.ARTIFACT_NOT_FOUND, "Not found.")
        return self.owners[artifact_id]

    async def get_media_quota_usage(self, artifact_id: str) -> tuple[int, int, int]:
        return self.quota_usage

    async def insert_artifact_media(
        self,
        staged: StagedMediaFile,
        *,
        public_base_url: str,
        actor: str,
        scoped_client_id: str | None,
        max_artifact_bytes: int,
        max_artifact_count: int,
        max_total_bytes: int,
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactMediaRecord, bool]:
        row = MediaRow(
            media_id=staged.media_id,
            artifact_id=staged.artifact_id,
            filename=staged.filename,
            mime_type=staged.mime_type,
            ext=staged.ext,
            size_bytes=staged.size_bytes,
            sha256=staged.sha256,
            width=1,
            height=1,
            duration_ms=None,
            created_at_ms=self.clock.now_ms(),
        )
        self.rows[(row.artifact_id, row.media_id)] = row
        return row.to_record(public_base_url), self.replay_next

    async def list_artifact_media(self, artifact_id: str, *, public_base_url: str) -> ArtifactMediaListResponse:
        items = [r.to_record(public_base_url) for (aid, _), r in self.rows.items() if aid == artifact_id]
        return ArtifactMediaListResponse(
            artifact_id=artifact_id,
            total_bytes=sum(i.size_bytes for i in items),
            items=items,
        )

    async def delete_artifact_media_with_replay(
        self,
        artifact_id: str,
        media_id: str,
        *,
        actor: str,
        scoped_client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool:
        self.rows.pop((artifact_id, media_id), None)
        return self.replay_next

    async def revoke_bridge_client(self, client_id: str) -> bool:
        self.revoked_clients.append(client_id)
        return True

    async def fail_in_flight_leases_for_client(self, client_id: str, *, reason: str) -> list[str]:
        return []


class _FakeRegistry:
    async def disconnect(self, client_id: str, *, code: int = 4401, reason: str = "") -> bool:
        return False

    def connected_clients(self) -> list[str]:
        return []


def _make_isolated_app(
    cfg: ServerConfig,
    clock: FakeClock,
    db: _FakeMediaDB,
    store: _FakeMediaStore,
) -> FastAPI:
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware, media_upload_max_bytes=cfg.max_media_bytes)

    @app.exception_handler(LocalArtifactsError)
    async def _handle_err(_req: Any, exc: LocalArtifactsError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_envelope())

    app.state.config = cfg
    app.state.clock = clock
    app.state.db = db
    app.state.media_store = store
    app.include_router(
        create_api_router(
            config=cfg,
            clock=clock,
            db=db,  # type: ignore[arg-type]
            registry=_FakeRegistry(),  # type: ignore[arg-type]
            media_store=store,  # type: ignore[arg-type]
        )
    )
    app.include_router(
        create_media_router(
            config=cfg,
            clock=clock,
            db=db,  # type: ignore[arg-type]
            media_store=store,  # type: ignore[arg-type]
        )
    )
    return app


def test_media_routes_range_headers_head_304_416_and_mt_ttl(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    db = _FakeMediaDB(fake_clock)
    store = _FakeMediaStore()
    media_id = "med_" + ("1" * 24)
    payload = b"0123456789abcdef" * 4  # 64 bytes
    digest = hashlib.sha256(payload).hexdigest()
    db.rows[("art_1", media_id)] = MediaRow(
        media_id=media_id,
        artifact_id="art_1",
        filename='evil"name/../../clip.png',
        mime_type="image/png",
        ext="png",
        size_bytes=len(payload),
        sha256=digest,
        width=1,
        height=1,
        duration_ms=None,
        created_at_ms=fake_clock.now_ms(),
    )
    store.files[("art_1", media_id, "png")] = payload
    etag = f'"{digest}"'

    now_sec = fake_clock.now_ms() // 1000
    exp = now_sec + 420
    mt = sign_media_token(cfg.csrf_secret, "art_1", expires_at_sec=exp, extra_secret=cfg.browser_token)
    mt_other = sign_media_token(cfg.csrf_secret, "art_2", expires_at_sec=exp, extra_secret=cfg.browser_token)

    app = _make_isolated_app(cfg, fake_clock, db, store)
    with TestClient(app) as client:
        # Cross-artifact ?mt= rejected
        assert client.get(f"/media/art_1/{media_id}?mt={mt_other}").status_code == 401
        # Unicode-digit ?mt= rejected with 401 (never 500)
        assert client.get(f"/media/art_1/{media_id}?mt=².abc").status_code == 401
        # Agent and bridge tokens rejected
        assert (
            client.get(
                f"/media/art_1/{media_id}",
                headers={"Authorization": f"Bearer {cfg.agent_token}"},
            ).status_code
            == 401
        )
        assert (
            client.get(
                f"/media/art_1/{media_id}",
                headers={"Authorization": "Bearer test-bridge-token-1"},
            ).status_code
            == 401
        )

        # Malformed media_id / wrong .ext -> 404
        assert client.get(f"/media/art_1/not-a-media-id?mt={mt}").status_code == 404
        assert client.get(f"/media/art_1/{media_id}.jpg?mt={mt}").status_code == 404
        assert store.open_calls == 0

        # If-None-Match (weak + list + *) -> 304 with ZERO file opens
        r_304 = client.get(
            f"/media/art_1/{media_id}?mt={mt}",
            headers={"If-None-Match": f'"other", W/{etag}'},
        )
        assert r_304.status_code == 304
        assert r_304.headers["ETag"] == etag
        assert r_304.headers["Cache-Control"] == "private, max-age=420"
        assert store.open_calls == 0

        # HEAD ignores Range and opens ZERO file handles
        r_head = client.head(
            f"/media/art_1/{media_id}.png?mt={mt}",
            headers={"Range": "bytes=0-3"},
        )
        assert r_head.status_code == 200
        assert r_head.headers["Content-Length"] == str(len(payload))
        assert r_head.headers["Accept-Ranges"] == "bytes"
        assert r_head.headers["X-Content-Type-Options"] == "nosniff"
        assert r_head.headers["Cross-Origin-Resource-Policy"] == "cross-origin"
        assert r_head.headers["Content-Security-Policy"] == "default-src 'none'"
        assert r_head.headers["Content-Disposition"] == 'inline; filename="clip.png"'
        assert store.open_calls == 0

        # Unsatisfiable Range -> 416 with ZERO file opens
        r_416 = client.get(
            f"/media/art_1/{media_id}?mt={mt}",
            headers={"Range": "bytes=999-"},
        )
        assert r_416.status_code == 416
        assert r_416.headers["Content-Range"] == f"bytes */{len(payload)}"
        assert store.open_calls == 0

        # Valid 206 Range with matching strong If-Range
        r_206 = client.get(
            f"/media/art_1/{media_id}?mt={mt}",
            headers={"Range": "bytes=4-11", "If-Range": etag},
        )
        assert r_206.status_code == 206
        assert r_206.content == payload[4:12]
        assert r_206.headers["Content-Range"] == f"bytes 4-11/{len(payload)}"
        assert r_206.headers["Content-Length"] == "8"
        assert store.readers[-1].close_calls == 1

        # Weak If-Range / HTTP-date If-Range -> ignore Range -> 200 full body
        for bad_ir in (f"W/{etag}", '"mismatch"', "Wed, 21 Oct 2015 07:28:00 GMT"):
            r_200 = client.get(
                f"/media/art_1/{media_id}",
                headers={
                    "Authorization": f"Bearer {cfg.browser_token}",
                    "Range": "bytes=0-3",
                    "If-Range": bad_ir,
                },
            )
            assert r_200.status_code == 200
            assert r_200.content == payload
            assert r_200.headers["Cache-Control"] == "private, max-age=31536000, immutable"

        # Missing backing file -> 404 (never 200!)
        store.files.pop(("art_1", media_id, "png"))
        r_missing = client.get(f"/media/art_1/{media_id}?mt={mt}")
        assert r_missing.status_code == 404
        assert r_missing.json()["error"]["code"] == ErrorCode.MEDIA_NOT_FOUND.value


async def test_media_streaming_reader_closed_on_cancellation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
) -> None:
    cfg = server_config.model_copy(update={"auth_mode": AuthMode.BEARER_ONLY})
    db = _FakeMediaDB(fake_clock)
    store = _FakeMediaStore()
    media_id = "med_" + ("2" * 24)
    payload = b"abcdefgh" * 32
    digest = hashlib.sha256(payload).hexdigest()
    db.rows[("art_1", media_id)] = MediaRow(
        media_id=media_id,
        artifact_id="art_1",
        filename="stream.png",
        mime_type="image/png",
        ext="png",
        size_bytes=len(payload),
        sha256=digest,
        width=1,
        height=1,
        duration_ms=None,
        created_at_ms=fake_clock.now_ms(),
    )
    store.files[("art_1", media_id, "png")] = payload
    app = _make_isolated_app(cfg, fake_clock, db, store)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8195") as client,
        client.stream(
            "GET",
            f"/media/art_1/{media_id}",
            headers={"Authorization": f"Bearer {cfg.browser_token}"},
        ) as resp,
    ):
        assert resp.status_code == 200
        async for chunk in resp.aiter_bytes():
            assert chunk
            break  # abort stream mid-flight
    assert store.readers[-1].close_calls == 1


async def test_api_media_upload_prechecks_body_limits_and_revoke_validation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
    admin_headers: dict[str, str],
) -> None:
    cfg = server_config.model_copy(
        update={
            "max_media_bytes": 10 * 1024 * 1024,
            "max_artifact_media_bytes": 12 * 1024 * 1024,
            "max_total_media_bytes": 20 * 1024 * 1024,
            "max_artifact_media_count": 2,
            "client_agent_tokens": {
                "workstation-a": "scoped-a",
                "workstation-b": "scoped-b",
            },
        }
    )
    db = _FakeMediaDB(fake_clock)
    store = _FakeMediaStore()
    app = _make_isolated_app(cfg, fake_clock, db, store)
    hdr_a = {"Authorization": "Bearer scoped-a"}
    hdr_b = {"Authorization": "Bearer scoped-b"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8195") as client:
        # Unauthenticated chunked upload rejected 401 BEFORE reading a single byte
        unauth_reads = 0

        async def _unauth_gen() -> AsyncIterator[bytes]:
            nonlocal unauth_reads
            unauth_reads += 1
            yield b"x" * (1024 * 1024)

        r_unauth = await client.post("/api/v1/artifacts/art_1/media", content=_unauth_gen())
        assert r_unauth.status_code == 401
        assert unauth_reads == 0

        # Non-media POST still capped at 5 MiB by BodySizeLimitMiddleware
        r_big_json = await client.post(
            "/api/v1/artifacts",
            headers=agent_headers,
            content=b"a" * (6 * 1024 * 1024),
        )
        assert r_big_json.status_code == 413

        # Reserve / delete reservation
        r_res = await client.post("/api/v1/artifacts/reserve", headers=hdr_a)
        assert r_res.status_code == 201
        assert r_res.json()["artifact_id"] == "art_reserved_1"
        assert db.reserved_calls[-1] == ("workstation-a", "agent:workstation-a")

        r_del_res = await client.delete("/api/v1/artifacts/reserve/art_reserved_1", headers=hdr_a)
        assert r_del_res.status_code == 200
        assert r_del_res.json()["deleted"] is True

        # Cross-client media access forbidden
        assert (await client.post("/api/v1/artifacts/art_1/media", headers=hdr_b, content=b"abc")).status_code == 403
        assert (await client.get("/api/v1/artifacts/art_1/media", headers=hdr_b)).status_code == 403

        # Pre-check Content-Length > max_media_bytes rejected BEFORE staging
        r_cl_big = await client.post(
            "/api/v1/artifacts/art_1/media",
            headers={**hdr_a, "Content-Length": str(cfg.max_media_bytes + 1)},
            content=b"",
        )
        assert r_cl_big.status_code == 413
        assert r_cl_big.json()["error"]["code"] == ErrorCode.PAYLOAD_TOO_LARGE.value
        assert store.stage_bytes_read == 0

        # Pre-check quota exceeded (bytes & count) before staging
        db.quota_usage = (cfg.max_artifact_media_bytes - 10, 1, cfg.max_artifact_media_bytes - 10)
        r_quota = await client.post(
            "/api/v1/artifacts/art_1/media",
            headers={**hdr_a, "Content-Length": "100"},
            content=b"",
        )
        assert r_quota.status_code == 413
        assert r_quota.json()["error"]["code"] == ErrorCode.MEDIA_QUOTA_EXCEEDED.value
        assert store.stage_bytes_read == 0

        db.quota_usage = (0, cfg.max_artifact_media_count, 0)
        r_cnt = await client.post(
            "/api/v1/artifacts/art_1/media",
            headers=hdr_a,
            content=b"hello",
        )
        assert r_cnt.status_code == 413
        assert r_cnt.json()["error"]["code"] == ErrorCode.MEDIA_QUOTA_EXCEEDED.value
        assert store.stage_bytes_read == 0

        # Valid >5 MiB streaming upload succeeds with X-Media-Filename precedence over ?filename=
        db.quota_usage = (0, 0, 0)
        big_png = _build_large_valid_png(6 * 1024 * 1024)

        async def _chunk_gen() -> AsyncIterator[bytes]:
            step = 512 * 1024
            for i in range(0, len(big_png), step):
                yield big_png[i : i + step]

        r_up = await client.post(
            "/api/v1/artifacts/art_1/media?filename=query.png",
            headers={**hdr_a, "X-Media-Filename": "header.png", "Content-Type": "image/png"},
            content=_chunk_gen(),
        )
        assert r_up.status_code == 201
        assert store.last_stage_kwargs["filename"] == "header.png"
        assert r_up.json()["size_bytes"] == len(big_png)
        mid = r_up.json()["media_id"]

        # Idempotent replay returns 200 + X-Idempotency-Replayed: true (DB owns .tmp cleanup)
        db.replay_next = True
        r_rep = await client.post(
            "/api/v1/artifacts/art_1/media?filename=query.png",
            headers={**hdr_a, "Idempotency-Key": "k-1", "Content-Type": "image/png"},
            content=b"tiny",
        )
        assert r_rep.status_code == 200
        assert r_rep.headers.get("X-Idempotency-Replayed") == "true"
        assert store.coordinator.removed_paths == []

        # List + Delete media with replay header
        r_list = await client.get("/api/v1/artifacts/art_1/media", headers=hdr_a)
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 1

        r_del = await client.delete(
            f"/api/v1/artifacts/art_1/media/{mid}",
            headers={**hdr_a, "Idempotency-Key": "del-m-1"},
        )
        assert r_del.status_code == 200
        assert r_del.headers.get("X-Idempotency-Replayed") == "true"
        assert r_del.json() == {"ok": True, "artifact_id": "art_1", "media_id": mid, "deleted": True}

        # Follow-up 5b: revoke validates client_id
        r_bad_rev = await client.post(
            "/api/v1/admin/bridge-clients/-evil-flag/revoke",
            headers=admin_headers,
        )
        assert r_bad_rev.status_code == 400
        assert r_bad_rev.json()["error"]["code"] == ErrorCode.INVALID_REQUEST.value
        assert db.revoked_clients == []


async def test_e2e_real_streaming_upload_over_5mib_and_range_download(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
) -> None:
    """Full create_app integration test: real >5 MiB PNG upload + 206 byte-range download."""
    app = create_app(server_config, clock=fake_clock, extra_allowed_hosts=["testserver"])
    big_png = _build_large_valid_png(6 * 1024 * 1024)

    async def _stream_png() -> AsyncIterator[bytes]:
        step = 256 * 1024
        for i in range(0, len(big_png), step):
            yield big_png[i : i + step]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://artifacts.example.ts.net",
        ) as client:
            r_res = await client.post("/api/v1/artifacts/reserve", headers=agent_headers)
            assert r_res.status_code == 201
            art_id = r_res.json()["artifact_id"]

            r_up = await client.post(
                f"/api/v1/artifacts/{art_id}/media",
                headers={
                    "Authorization": agent_headers["Authorization"],
                    "Content-Type": "image/png",
                    "X-Media-Filename": "big.png",
                },
                content=_stream_png(),
            )
            assert r_up.status_code == 201
            rec = r_up.json()
            assert rec["size_bytes"] == len(big_png)
            assert rec["width"] == 1
            assert rec["height"] == 1

            r_206 = await client.get(
                rec["src"],
                headers={
                    "Tailscale-User-Login": "alice@example.com",
                    "Range": "bytes=0-15",
                },
            )
            assert r_206.status_code == 206
            assert r_206.content == big_png[:16]
            assert r_206.headers["Content-Range"] == f"bytes 0-15/{len(big_png)}"


async def test_reservation_publish_global_and_scoped_isolation(
    server_config: ServerConfig,
    fake_clock: FakeClock,
    agent_headers: dict[str, str],
) -> None:
    """Global reservation publishes with origin_client_id; scoped tokens cannot hijack reservations."""
    cfg = server_config.model_copy(
        update={
            "client_agent_tokens": {
                "workstation-a": "scoped-a",
                "workstation-b": "scoped-b",
            }
        }
    )
    app = create_app(cfg, clock=fake_clock, extra_allowed_hosts=["testserver"])
    hdr_a = {"Authorization": "Bearer scoped-a", "Content-Type": "application/json"}
    hdr_b = {"Authorization": "Bearer scoped-b", "Content-Type": "application/json"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://artifacts.example.ts.net",
        ) as client:
            # (a) Global agent token reserves -> publishes with non-empty origin_client_id="ws-pc" -> 201 v1
            r_global_res = await client.post("/api/v1/artifacts/reserve", headers=agent_headers)
            assert r_global_res.status_code == 201
            global_res_id = r_global_res.json()["artifact_id"]

            r_global_pub = await client.post(
                "/api/v1/artifacts",
                headers=agent_headers,
                json={
                    "title": "Global Reserved",
                    "html": "<p>ok</p>",
                    "harness": "standalone",
                    "origin_client_id": "ws-pc",
                    "reserved_artifact_id": global_res_id,
                },
            )
            assert r_global_pub.status_code == 201
            assert r_global_pub.json()["artifact_id"] == global_res_id
            assert r_global_pub.json()["version"] == 1
            assert r_global_pub.json()["origin_client_id"] == "ws-pc"

            # (b1) Client-scoped token cannot publish a global (owner_client_id="") reservation -> 403
            r_global_res2 = await client.post("/api/v1/artifacts/reserve", headers=agent_headers)
            assert r_global_res2.status_code == 201
            global_res_id2 = r_global_res2.json()["artifact_id"]

            r_hijack_global = await client.post(
                "/api/v1/artifacts",
                headers=hdr_a,
                json={
                    "title": "Hijack Global",
                    "html": "<p>no</p>",
                    "harness": "standalone",
                    "origin_client_id": "workstation-a",
                    "reserved_artifact_id": global_res_id2,
                },
            )
            assert r_hijack_global.status_code == 403
            assert r_hijack_global.json()["error"]["code"] == ErrorCode.FORBIDDEN_USER.value

            # (b2) Client-scoped token cannot publish another client's reservation -> 403
            r_b_res = await client.post("/api/v1/artifacts/reserve", headers=hdr_b)
            assert r_b_res.status_code == 201
            b_res_id = r_b_res.json()["artifact_id"]

            r_hijack_b = await client.post(
                "/api/v1/artifacts",
                headers=hdr_a,
                json={
                    "title": "Hijack B",
                    "html": "<p>no</p>",
                    "harness": "standalone",
                    "origin_client_id": "workstation-a",
                    "reserved_artifact_id": b_res_id,
                },
            )
            assert r_hijack_b.status_code == 403
            assert r_hijack_b.json()["error"]["code"] == ErrorCode.FORBIDDEN_USER.value

            # Owning client-scoped token can still publish its own reservation
            r_b_pub = await client.post(
                "/api/v1/artifacts",
                headers=hdr_b,
                json={
                    "title": "Own B",
                    "html": "<p>ok</p>",
                    "harness": "standalone",
                    "origin_client_id": "workstation-b",
                    "reserved_artifact_id": b_res_id,
                },
            )
            assert r_b_pub.status_code == 201
            assert r_b_pub.json()["artifact_id"] == b_res_id
