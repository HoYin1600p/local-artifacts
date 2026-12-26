"""Unit tests for session detection, ArtifactClient, MCP server, and unified CLI."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import local_artifacts
from local_artifacts import __version__
from local_artifacts.bridge import discovery as disc_mod
from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import MEDIA_STREAM_CHUNK_BYTES, ErrorCode, Harness
from local_artifacts.core.errors import LocalArtifactsError, error_envelope
from local_artifacts.mcp_client import cli, cli_ops, client_base
from local_artifacts.mcp_client.client import (
    ArtifactClient,
    SyncArtifactClient,
    guess_media_mime_and_name,
    parse_media_spec,
    substitute_media_placeholders,
)
from local_artifacts.mcp_client.client_base import _reject_unknown_kwargs
from local_artifacts.mcp_client.mcp_server import _import_mcp_server, create_mcp_server
from local_artifacts.mcp_client.session_detect import resolve_session_context


def _extract_tool_result(res: Any) -> tuple[bool, dict[str, Any]]:
    """Normalize MCP tool return shapes across ``mcp 2.x`` (CallToolResult) and ``mcp 1.x``."""
    if hasattr(res, "is_error"):
        is_err = bool(res.is_error)
        text = res.content[0].text
        return is_err, json.loads(text)
    if hasattr(res, "isError"):
        is_err = bool(res.isError)
        text = res.content[0].text
        return is_err, json.loads(text)
    if isinstance(res, tuple) and len(res) == 2:
        content, structured = res
        if isinstance(structured, dict):
            return False, structured
        return False, json.loads(content[0].text)
    if isinstance(res, list) and res:
        return False, json.loads(res[0].text)
    raise AssertionError(f"Unsupported MCP call_tool result shape: {type(res)!r}")


# ---------------------------------------------------------------------------
# session_detect tests
# ---------------------------------------------------------------------------


def test_session_detect_antigravity_prefers_real_cwd_over_stale_pwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    ctx = resolve_session_context(
        env={
            "ANTIGRAVITY_CONVERSATION_ID": "conv-abc-123",
            "ANTIGRAVITY_PROJECT_ID": "proj-xyz",
            "PWD": "/nonexistent/stale/msys/path",
        }
    )
    assert ctx.harness == Harness.ANTIGRAVITY
    assert ctx.session_id == "conv-abc-123"
    assert ctx.project_id == "proj-xyz"
    assert Path(ctx.cwd).resolve() == tmp_path.resolve()
    assert ctx.source == "env:antigravity"


def test_session_detect_accepts_matching_pwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    ctx = resolve_session_context(
        env={
            "ANTIGRAVITY_CONVERSATION_ID": "conv-abc-123",
            "PWD": str(tmp_path),
        }
    )
    assert ctx.cwd == str(tmp_path)


def test_session_detect_hermes() -> None:
    ctx = resolve_session_context(
        env={
            "HERMES_SESSION_ID": "hermes-sess-42",
            "HERMES_SESSION_PROFILE": "work",
        }
    )
    assert ctx.harness == Harness.HERMES
    assert ctx.session_id == "hermes-sess-42"
    assert ctx.profile == "work"
    assert ctx.source == "env:hermes"


def test_session_detect_codex() -> None:
    ctx = resolve_session_context(env={"CODEX_THREAD_ID": "thread-999"})
    assert ctx.harness == Harness.CODEX
    assert ctx.session_id == "thread-999"
    assert ctx.source == "env:codex"


def test_session_detect_explicit_overrides_env() -> None:
    ctx = resolve_session_context(
        harness="codex",
        session_id="override-thread",
        env={
            "ANTIGRAVITY_CONVERSATION_ID": "conv-abc",
            "ANTIGRAVITY_PROJECT_ID": "proj-abc",
        },
    )
    assert ctx.harness == Harness.CODEX
    assert ctx.session_id == "override-thread"
    assert ctx.project_id == ""
    assert ctx.source == "explicit"


def test_session_detect_rejects_unwakeable_interactive() -> None:
    with pytest.raises(LocalArtifactsError) as exc_info:
        resolve_session_context(harness="antigravity", await_input=True, env={})
    assert exc_info.value.code == ErrorCode.SESSION_UNAVAILABLE
    assert "session_id" in exc_info.value.message
    assert "local-artifacts publish" in exc_info.value.message

    with pytest.raises(LocalArtifactsError) as exc_info2:
        resolve_session_context(await_input=True, env={})
    assert exc_info2.value.code == ErrorCode.SESSION_UNAVAILABLE


def test_session_detect_allows_explicit_standalone() -> None:
    ctx = resolve_session_context(harness="standalone", await_input=True, env={})
    assert ctx.harness == Harness.STANDALONE
    assert ctx.session_id == ""

    ctx2 = resolve_session_context(await_input=False, env={})
    assert ctx2.harness == Harness.STANDALONE
    assert ctx2.session_id == ""


def test_session_detect_never_reads_csrf_token() -> None:
    src = Path(cli.__file__).parent / "session_detect.py"
    text = src.read_text(encoding="utf-8")
    assert "ANTIGRAVITY_CSRF_TOKEN" not in text


# ---------------------------------------------------------------------------
# ArtifactClient & SyncArtifactClient tests
# ---------------------------------------------------------------------------


def _sample_media(
    artifact_id: str = "art_1",
    media_id: str = "med_0123456789abcdef",
    filename: str = "shot.png",
    mime_type: str = "image/png",
    size_bytes: int = 1234,
) -> dict[str, Any]:
    src = f"/media/{artifact_id}/{media_id}"
    return {
        "media_id": media_id,
        "artifact_id": artifact_id,
        "filename": filename,
        "mime_type": mime_type,
        "size_bytes": size_bytes,
        "sha256": "a" * 64,
        "src": src,
        "url": f"https://artifacts.example.ts.net{src}",
        "width": 100,
        "height": 80,
        "duration_ms": None,
        "created_at_ms": 1,
    }


def _sample_summary(artifact_id: str = "art_1", version: int = 1) -> dict[str, Any]:
    return {
        "artifact_id": artifact_id,
        "url": f"https://artifacts.example.ts.net/a/{artifact_id}",
        "title": "Demo",
        "description": "",
        "lifecycle_status": "active",
        "workflow_status": "waiting_for_input",
        "latest_delivery_status": None,
        "display_badge": "waiting_for_input",
        "push_mode": "explicit_submit",
        "debounce_ms": 2000,
        "version": version,
        "harness": "antigravity",
        "session_id": "conv-1",
        "binding_id": "bnd_1",
        "origin_client_id": "ws-1",
        "bridge_online": True,
        "latest_user_event_seq": 0,
        "latest_handled_event_seq": 0,
        "last_agent_reply": None,
        "last_agent_reply_at_ms": None,
        "created_at_ms": 1,
        "updated_at_ms": 1,
        "archived_at_ms": None,
    }


async def test_health_omits_auth_header_unless_requested() -> None:
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"ok": True, "version": "0.1.0"})

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "secret-agent-token",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert (await client.health())["version"] == "0.1.0"
        assert (await client.health(authenticated=True))["ok"] is True

    assert seen_auth == [None, "Bearer secret-agent-token"]

    sync_auth: list[str | None] = []

    def sync_handler(request: httpx.Request) -> httpx.Response:
        sync_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"ok": True, "version": "0.1.0"})

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "secret-agent-token",
        transport=httpx.MockTransport(sync_handler),
    ) as sclient:
        sclient.health()
        sclient.health(authenticated=True)

    assert sync_auth == [None, "Bearer secret-agent-token"]


async def test_async_client_retries_with_stable_idempotency_key() -> None:
    seen_keys: list[str | None] = []
    seen_auth: list[str | None] = []
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        seen_keys.append(request.headers.get("Idempotency-Key"))
        seen_auth.append(request.headers.get("Authorization"))
        if attempts == 1:
            raise httpx.ConnectError("transient drop", request=request)
        if attempts == 2:
            return httpx.Response(503, json={"error": {"code": "INTERNAL_ERROR", "message": "busy"}})
        if attempts == 3:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(201, json=_sample_summary())

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "secret-agent-token",
        max_retries=3,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        res = await client.publish(
            {
                "title": "Demo",
                "html": "<h1>Hi</h1>",
                "harness": "antigravity",
                "session_id": "conv-1",
            }
        )

    assert res["artifact_id"] == "art_1"
    assert attempts == 4
    assert all(k is not None and k.startswith("idem_") for k in seen_keys)
    assert len(set(seen_keys)) == 1
    assert all(a == "Bearer secret-agent-token" for a in seen_auth)


async def test_async_client_maps_error_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json=error_envelope(
                ErrorCode.VERSION_CONFLICT,
                "Expected version 1, current version is 3",
                {"current_version": 3},
            ),
        )

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(LocalArtifactsError) as exc_info:
            await client.update("art_1", {"title": "New", "expected_version": 1})

    err = exc_info.value
    assert err.code == ErrorCode.VERSION_CONFLICT
    assert err.status_code == 409
    assert "current version is 3" in err.message
    assert err.details == {"current_version": 3}


async def test_async_client_all_endpoints_and_event_lookup() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        if request.method == "POST" and path == "/api/v1/artifacts":
            return httpx.Response(201, json=_sample_summary())
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_1":
            return httpx.Response(200, json=_sample_summary(version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_1/reply":
            return httpx.Response(200, json=_sample_summary(version=2))
        if request.method == "GET" and path == "/api/v1/artifacts":
            return httpx.Response(200, json={"items": [_sample_summary()], "next_cursor": "cur_2", "stream_cursor": 5})
        if request.method == "GET" and path == "/api/v1/artifacts/art_1":
            return httpx.Response(200, json={"artifact": _sample_summary(version=2), "recent_events": []})
        if request.method == "GET" and path == "/api/v1/events/evt_1":
            return httpx.Response(200, json={"event_id": "evt_1", "artifact_id": "art_1", "payload": {"big": "x" * 5000}})
        if request.method == "GET" and path == "/api/v1/events/evt_other":
            return httpx.Response(200, json={"event_id": "evt_other", "artifact_id": "art_other", "payload": {}})
        if request.method == "POST" and path == "/api/v1/events/evt_1/ack":
            return httpx.Response(200, json=_sample_summary(version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_1/close":
            return httpx.Response(200, json=_sample_summary(version=2))
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_1":
            return httpx.Response(200, json={"ok": True, "artifact_id": "art_1", "deleted": True})
        return httpx.Response(404, json=error_envelope(ErrorCode.ARTIFACT_NOT_FOUND, "not found"))

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert (await client.health())["ok"] is True
        await client.publish({"title": "Demo", "html": "<p>a</p>", "harness": "antigravity", "session_id": "c1"})
        await client.update("art_1", {"title": "Demo 2", "expected_version": 1})
        await client.reply("art_1", {"message": "Done", "status": "replied"})
        lst = await client.list_artifacts(lifecycle_status="active", limit=10, cursor="cur_1")
        assert lst["next_cursor"] == "cur_2"
        full = await client.get_artifact("art_1", include_html=True, version=2, event_id="evt_1")
        assert full["requested_event"]["payload"]["big"] == "x" * 5000
        with pytest.raises(LocalArtifactsError) as mismatch:
            await client.get_artifact("art_1", event_id="evt_other")
        assert mismatch.value.code == ErrorCode.EVENT_NOT_FOUND
        ev = await client.get_event("evt_1")
        assert len(ev["payload"]["big"]) == 5000
        await client.ack_event("evt_1", note="ok", status="idle", artifact_id="art_1")
        await client.close_artifact("art_1", reason="done")
        deleted = await client.delete_artifact("art_1")
        assert deleted == {"ok": True, "artifact_id": "art_1", "deleted": True}


def test_sync_client_retries_504() -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(504, text="gateway timeout")
        return httpx.Response(200, json={"ok": True, "version": "0.1.0"})

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.health() == {"ok": True, "version": "0.1.0"}
    assert count == 2


# ---------------------------------------------------------------------------
# MCP Server tests
# ---------------------------------------------------------------------------


def test_mcp_cli_help_and_version_exit_cleanly() -> None:
    help_proc = subprocess.run(
        [sys.executable, "-m", "local_artifacts.mcp_client.mcp_server", "--help"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert help_proc.returncode == 0
    assert "local-artifacts-mcp" in help_proc.stdout

    ver_proc = subprocess.run(
        [sys.executable, "-m", "local_artifacts.mcp_client.mcp_server", "--version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert ver_proc.returncode == 0
    assert __version__ in ver_proc.stdout


async def test_mcp_server_tools_and_annotations(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_PROJECT_ID", "HERMES_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(var, raising=False)

    published_bodies: list[dict[str, Any]] = []
    reserved_ids: list[str] = []
    uploaded_headers: list[dict[str, str]] = []
    media_file = tmp_path / "hero.png"
    media_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 128)
    svg_file = tmp_path / "bad.svg"
    svg_file.write_text("<svg></svg>", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/artifacts/reserve":
            rid = f"art_res_{len(reserved_ids) + 1}"
            reserved_ids.append(rid)
            return httpx.Response(201, json={"artifact_id": rid, "expires_at_ms": 9999999999})
        if request.method == "POST" and path.endswith("/media"):
            aid = path.split("/")[4]
            uploaded_headers.append(dict(request.headers))
            return httpx.Response(201, json=_sample_media(artifact_id=aid, media_id="med_0000111122223333", filename="hero.png"))
        if request.method == "GET" and path == "/api/v1/artifacts/art_mcp/media":
            return httpx.Response(
                200,
                json={
                    "artifact_id": "art_mcp",
                    "total_bytes": 136,
                    "items": [_sample_media(artifact_id="art_mcp", media_id="med_0000111122223333")],
                },
            )
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_mcp/media/med_0000111122223333":
            return httpx.Response(200, json={"ok": True, "deleted": True})
        if request.method == "POST" and path == "/api/v1/artifacts":
            published_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=_sample_summary("art_mcp", version=1))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_mcp":
            return httpx.Response(200, json=_sample_summary("art_mcp", version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_mcp/reply":
            return httpx.Response(200, json=_sample_summary("art_mcp", version=2))
        if request.method == "GET" and path == "/api/v1/artifacts/art_mcp":
            return httpx.Response(200, json={"artifact": _sample_summary("art_mcp", version=2), "recent_events": []})
        if request.method == "GET" and path == "/api/v1/events/evt_9":
            return httpx.Response(200, json={"event_id": "evt_9", "artifact_id": "art_mcp", "payload": {"k": "v"}})
        if request.method == "GET" and path == "/api/v1/artifacts":
            return httpx.Response(200, json={"items": [_sample_summary("art_mcp", version=2)], "next_cursor": None})
        if request.method == "POST" and path == "/api/v1/events/evt_9/ack":
            return httpx.Response(200, json=_sample_summary("art_mcp", version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_mcp/close":
            return httpx.Response(200, json={"artifact_id": "art_mcp", "lifecycle_status": "archived", "version": 2})
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_mcp":
            return httpx.Response(200, json={"ok": True, "artifact_id": "art_mcp", "deleted": True})
        return httpx.Response(404, json=error_envelope(ErrorCode.ARTIFACT_NOT_FOUND, "missing"))

    client = ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        transport=httpx.MockTransport(handler),
    )
    server = create_mcp_server(
        config=ClientConfig(server_url="https://artifacts.example.ts.net", agent_token="tok", client_id="ws-test"),
        client=client,
    )
    try:
        tools = await server.list_tools()
        by_name = {t.name: t for t in tools}
        expected = {
            "publish_artifact",
            "update_artifact",
            "reply_to_artifact",
            "get_artifact",
            "get_event",
            "list_artifacts",
            "ack_event",
            "close_artifact",
            "upload_media",
            "list_media",
            "delete_media",
        }
        assert set(by_name.keys()) == expected
        assert len(by_name) == 11

        for ro_name in ("get_artifact", "get_event", "list_artifacts", "list_media"):
            ann = by_name[ro_name].annotations
            assert ann is not None
            dumped = ann.model_dump(by_alias=True)
            assert dumped["readOnlyHint"] is True
            assert dumped["destructiveHint"] is False
            assert dumped["idempotentHint"] is True
            assert dumped["openWorldHint"] is False

        for safe_idem_name in ("ack_event",):
            ann = by_name[safe_idem_name].annotations
            assert ann is not None
            dumped = ann.model_dump(by_alias=True)
            assert dumped["readOnlyHint"] is False
            assert dumped["destructiveHint"] is False
            assert dumped["idempotentHint"] is True
            assert dumped["openWorldHint"] is False

        for safe_name in ("publish_artifact", "reply_to_artifact", "upload_media"):
            ann = by_name[safe_name].annotations
            assert ann is not None
            dumped = ann.model_dump(by_alias=True)
            assert dumped["readOnlyHint"] is False
            assert dumped["destructiveHint"] is False
            assert dumped["idempotentHint"] is False
            assert dumped["openWorldHint"] is False

        for dest_name in ("update_artifact", "close_artifact", "delete_media"):
            dumped = by_name[dest_name].annotations.model_dump(by_alias=True)
            assert dumped["readOnlyHint"] is False
            assert dumped["destructiveHint"] is True
            assert dumped["idempotentHint"] is False
            assert dumped["openWorldHint"] is False

        # Invoke publish_artifact through MCP dispatch; notify_only omits cwd.
        pub_res = await server.call_tool(
            "publish_artifact",
            {
                "title": "MCP Demo",
                "html": "<p>hello</p>",
                "harness": "hermes",
                "session_id": "h-sess-1",
                "cwd": "/home/secret-user/project",
                "on_closed": "notify_only",
            },
        )
        is_err, pub_payload = _extract_tool_result(pub_res)
        assert not is_err
        assert pub_payload["version"] == 1
        assert pub_payload["current_version"] == 1
        assert published_bodies[0]["fallback_target"]["cwd"] == ""

        # Invoke publish_artifact with media_paths -> reserve -> upload -> substitute -> publish v1
        pub_media_res = await server.call_tool(
            "publish_artifact",
            {
                "title": "MCP Media",
                "html": '<img src="media:cover"><img src="media:hero.png">',
                "harness": "hermes",
                "session_id": "h-sess-1",
                "media_paths": [f"cover={media_file}"],
            },
        )
        is_err, pub_media_payload = _extract_tool_result(pub_media_res)
        assert not is_err
        assert pub_media_payload["version"] == 1
        assert reserved_ids == ["art_res_1"]
        assert published_bodies[1]["reserved_artifact_id"] == "art_res_1"
        assert (
            published_bodies[1]["html"]
            == '<img src="/media/art_res_1/med_0000111122223333"><img src="/media/art_res_1/med_0000111122223333">'
        )

        # Calling publish without session_id when await_input=True raises ToolError
        _, _, tool_error_cls = _import_mcp_server()
        with pytest.raises(tool_error_cls) as bad_exc:
            await server.call_tool(
                "publish_artifact",
                {
                    "title": "Bad",
                    "html": "<p>bad</p>",
                    "harness": "antigravity",
                },
            )
        assert "SESSION_UNAVAILABLE" in str(bad_exc.value)

        # Pydantic ValidationError surfaces as ToolError with INVALID_REQUEST (not UnexpectedToolError)
        with pytest.raises(tool_error_cls) as val_exc:
            await server.call_tool(
                "publish_artifact",
                {
                    "title": "   ",
                    "html": "<p>bad</p>",
                    "harness": "hermes",
                    "session_id": "h-sess-1",
                    "debounce_ms": 1,
                },
            )
        assert "INVALID_REQUEST" in str(val_exc.value)

        with pytest.raises(tool_error_cls) as upd_exc:
            await server.call_tool(
                "update_artifact",
                {"artifact_id": "art_mcp", "debounce_ms": 1},
            )
        assert "INVALID_REQUEST" in str(upd_exc.value)

        # upload_media rejects SVG with ToolError(INVALID_REQUEST)
        with pytest.raises(tool_error_cls) as svg_exc:
            await server.call_tool(
                "upload_media",
                {"artifact_id": "art_mcp", "file_path": str(svg_file)},
            )
        assert "INVALID_REQUEST" in str(svg_exc.value)
        assert "svg" in str(svg_exc.value).lower()

        # Exercise remaining 10 tools (including upload_media, list_media, delete_media)
        is_err, _ = _extract_tool_result(
            await server.call_tool("update_artifact", {"artifact_id": "art_mcp", "expected_version": 1})
        )
        assert not is_err
        is_err, _ = _extract_tool_result(
            await server.call_tool(
                "reply_to_artifact",
                {"artifact_id": "art_mcp", "message": "Hi", "status": "waiting_for_input"},
            )
        )
        assert not is_err
        is_err, got_payload = _extract_tool_result(
            await server.call_tool("get_artifact", {"artifact_id": "art_mcp", "event_id": "evt_9"})
        )
        assert not is_err
        assert got_payload["requested_event"]["event_id"] == "evt_9"
        is_err, _ = _extract_tool_result(await server.call_tool("get_event", {"event_id": "evt_9"}))
        assert not is_err
        is_err, _ = _extract_tool_result(await server.call_tool("list_artifacts", {"limit": 5, "cursor": "c1"}))
        assert not is_err
        is_err, _ = _extract_tool_result(await server.call_tool("ack_event", {"event_id": "evt_9", "status": "idle"}))
        assert not is_err
        is_err, up_payload = _extract_tool_result(
            await server.call_tool(
                "upload_media",
                {
                    "artifact_id": "art_mcp",
                    "file_path": str(media_file),
                    "filename": "my hero.png",
                    "idempotency_key": "idem_mcp_up",
                },
            )
        )
        assert not is_err
        assert up_payload["media_id"] == "med_0000111122223333"
        assert uploaded_headers[-1]["x-media-filename"] == "my%20hero.png"
        assert uploaded_headers[-1]["idempotency-key"] == "idem_mcp_up"

        is_err, lm_payload = _extract_tool_result(await server.call_tool("list_media", {"artifact_id": "art_mcp"}))
        assert not is_err
        assert lm_payload["artifact_id"] == "art_mcp"
        assert len(lm_payload["items"]) == 1

        is_err, dm_payload = _extract_tool_result(
            await server.call_tool(
                "delete_media",
                {
                    "artifact_id": "art_mcp",
                    "media_id": "med_0000111122223333",
                    "idempotency_key": "idem_mcp_del",
                },
            )
        )
        assert not is_err
        assert dm_payload == {"ok": True, "deleted": True}

        is_err, arch_payload = _extract_tool_result(
            await server.call_tool("close_artifact", {"artifact_id": "art_mcp", "delete": False})
        )
        assert not is_err
        assert arch_payload["lifecycle_status"] == "archived"
        is_err, del_payload = _extract_tool_result(
            await server.call_tool("close_artifact", {"artifact_id": "art_mcp", "delete": True})
        )
        assert not is_err
        assert del_payload == {"ok": True, "artifact_id": "art_mcp", "deleted": True}
    finally:
        await client.aclose()


async def test_mcp_server_lifespan_closes_owned_client() -> None:
    server = create_mcp_server(
        config=ClientConfig(server_url="https://artifacts.example.ts.net", agent_token="tok", client_id="ws-life")
    )
    api = server._local_artifacts_client
    assert server._local_artifacts_owns_client is True
    assert not api._client.is_closed
    lowlevel = getattr(server, "_lowlevel_server", None)
    assert lowlevel is not None
    async with lowlevel.lifespan(lowlevel):
        assert not api._client.is_closed
    assert api._client.is_closed


def test_import_mcp_server_missing_dep_message(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = __import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("mcp"):
            raise ImportError("no mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(RuntimeError) as exc_info:
        _import_mcp_server()
    assert "local-artifacts[mcp]" in str(exc_info.value)


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


def _make_cli_client_factory(captured: list[tuple[str, str]], published_bodies: list[dict[str, Any]] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, request.url.path))
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        if request.method == "POST" and path == "/api/v1/artifacts":
            if published_bodies is not None:
                published_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=_sample_summary("art_cli"))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_cli":
            return httpx.Response(200, json=_sample_summary("art_cli", version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_cli/reply":
            return httpx.Response(200, json=_sample_summary("art_cli", version=2))
        if request.method == "GET" and path == "/api/v1/artifacts/art_cli":
            return httpx.Response(200, json={"artifact": _sample_summary("art_cli")})
        if request.method == "GET" and path == "/api/v1/events/evt_cli":
            return httpx.Response(200, json={"event_id": "evt_cli", "artifact_id": "art_cli", "payload": {}})
        if request.method == "GET" and path == "/api/v1/artifacts":
            return httpx.Response(200, json={"items": [_sample_summary("art_cli")], "next_cursor": None})
        if request.method == "POST" and path == "/api/v1/events/evt_cli/ack":
            return httpx.Response(200, json=_sample_summary("art_cli"))
        if request.method == "POST" and path == "/api/v1/artifacts/art_cli/close":
            return httpx.Response(200, json={"artifact_id": "art_cli", "lifecycle_status": "archived"})
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_cli":
            return httpx.Response(200, json={"ok": True, "artifact_id": "art_cli", "deleted": True})
        return httpx.Response(404, json=error_envelope(ErrorCode.ARTIFACT_NOT_FOUND, "missing"))

    return httpx.MockTransport(handler)


def test_cli_agent_commands_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: list[tuple[str, str]] = []
    published_bodies: list[dict[str, Any]] = []
    transport = _make_cli_client_factory(captured, published_bodies)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('server_url = "https://artifacts.example.ts.net"\nagent_token = "tok"\n', encoding="utf-8")

    orig_from_config = SyncArtifactClient.from_config

    def patched_from_config(cfg: ClientConfig | None = None, **kwargs: Any) -> SyncArtifactClient:
        return orig_from_config(cfg, transport=transport, max_retries=0)

    monkeypatch.setattr(SyncArtifactClient, "from_config", classmethod(lambda cls, cfg=None, **kw: patched_from_config(cfg, **kw)))
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-cli-1")

    html_file = tmp_path / "page.html"
    html_file.write_text("<h1>From file</h1>", encoding="utf-8")

    rc = cli.main(["publish", "--title", "CLI Test", "--html-file", str(html_file), "--config", str(cfg_path), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["artifact_id"] == "art_cli"
    assert published_bodies[0]["fallback_target"]["cwd"] == ""

    monkeypatch.setattr(sys, "stdin", io.StringIO("<h1>From stdin</h1>"))
    rc = cli.main(["publish", "--title", "CLI Stdin", "--html", "-", "--config", str(cfg_path), "--json"])
    assert rc == 0
    capsys.readouterr()

    assert cli.main(["update", "art_cli", "--title", "New", "--expected-version", "1", "--config", str(cfg_path), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["reply", "art_cli", "--message", "OK", "--status", "replied", "--config", str(cfg_path), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["get", "art_cli", "--include-html", "--event-id", "evt_cli", "--config", str(cfg_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["requested_event"]["event_id"] == "evt_cli"
    assert cli.main(["event", "evt_cli", "--config", str(cfg_path), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["list", "--limit", "5", "--config", str(cfg_path), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["ack", "evt_cli", "--note", "seen", "--config", str(cfg_path), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["close", "art_cli", "--reason", "done", "--config", str(cfg_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["lifecycle_status"] == "archived"
    assert cli.main(["close", "art_cli", "--delete", "--config", str(cfg_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "artifact_id": "art_cli", "deleted": True}


def test_cli_setup_writes_config_via_stdin_and_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "client" / "config.toml"
    bridge_tok_file = tmp_path / "bridge.tok"
    bridge_tok_file.write_text("bridge-secret-123\n", encoding="utf-8")

    with pytest.raises(SystemExit):
        cli.main(["setup", "--url", "https://artifacts.example.ts.net", "--token", "nope"])

    seen_requests: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append((req.url.path, req.headers.get("Authorization")))
        if req.url.path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        if req.url.path == "/api/v1/artifacts":
            return httpx.Response(200, json={"items": [], "next_cursor": None})
        return httpx.Response(404)

    monkeypatch.setattr(sys, "stdin", io.StringIO("agent-secret-456\n"))
    monkeypatch.setattr(
        cli_ops,
        "SyncArtifactClient",
        lambda url, tok, **kw: SyncArtifactClient(
            url,
            tok,
            max_retries=0,
            transport=httpx.MockTransport(handler),
        ),
    )
    rc = cli.main(
        [
            "setup",
            "--url",
            "https://artifacts.example.ts.net/",
            "--token-stdin",
            "--bridge-token-file",
            str(bridge_tok_file),
            "--bridge-health-port",
            "18196",
            "--config",
            str(cfg_path),
            "--json",
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["auth_probe_ok"] is True
    assert report["bridge_health_port"] == 18196
    assert report["client_id"].startswith("ws-")
    assert cfg_path.is_file()
    assert seen_requests == [
        ("/api/v1/health", None),
        ("/api/v1/artifacts", "Bearer agent-secret-456"),
    ]
    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["server_url"] == "https://artifacts.example.ts.net"
    assert parsed["agent_token"] == "agent-secret-456"
    assert parsed["bridge_token"] == "bridge-secret-123"
    assert parsed["bridge_health_port"] == 18196

    # Re-run setup without --bridge-health-port -> preserves 18196
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    rc2 = cli.main(
        [
            "setup",
            "--url",
            "https://artifacts.example.ts.net",
            "--config",
            str(cfg_path),
            "--skip-health-check",
            "--json",
        ]
    )
    assert rc2 == 0
    capsys.readouterr()
    reparsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert reparsed["bridge_health_port"] == 18196


def test_cli_setup_validates_url_warns_http_and_rejects_bad_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.toml"

    # Reject missing scheme
    rc_bad_url = cli.main(["setup", "--url", "not-a-url", "--config", str(cfg_path), "--json"])
    assert rc_bad_url == 1
    assert "INVALID_REQUEST" in capsys.readouterr().err

    # Warn on non-loopback http:// and fail when authenticated probe returns 401
    def bad_token_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        return httpx.Response(401, json=error_envelope(ErrorCode.UNAUTHORIZED, "invalid agent token"))

    monkeypatch.setattr(sys, "stdin", io.StringIO("bad-token\n"))
    monkeypatch.setattr(
        cli_ops,
        "SyncArtifactClient",
        lambda url, tok, **kw: SyncArtifactClient(
            url,
            tok,
            max_retries=0,
            transport=httpx.MockTransport(bad_token_handler),
        ),
    )
    rc = cli.main(
        [
            "setup",
            "--url",
            "http://artifacts.example.internal:8195",
            "--token-stdin",
            "--config",
            str(cfg_path),
            "--json",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "cleartext HTTP" in captured.err
    report = json.loads(captured.out)
    assert report["ok"] is False
    assert report["auth_probe_ok"] is False
    assert report["auth_probe_error"]["code"] == "UNAUTHORIZED"


def test_cli_install_bridge_delegates_to_deploy_manager(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_install_bridge(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "platform": "test", "actions": ["noop"]}

    fake_mod = SimpleNamespace(install_bridge=fake_install_bridge)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setitem(sys.modules, "local_artifacts.deploy_manager", fake_mod)
    monkeypatch.setattr(local_artifacts, "deploy_manager", fake_mod, raising=False)
    rc = cli.main(["install-bridge", "--dry-run", "--start", "--json"])
    assert rc == 0
    assert calls[0]["dry_run"] is True
    assert calls[0]["start"] is True
    assert calls[0]["uninstall"] is False
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_install_bridge_fails_cleanly_when_extras_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    rc = cli.main(["install-bridge", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "pip install 'local-artifacts[bridge]'" in payload["error"]


def test_cli_install_harness_defaults_to_detected(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[list[str]] = []

    monkeypatch.setattr(cli_ops, "detect_installed_harnesses", lambda: ["codex"])

    def fake_install(selected: list[str], **kwargs: Any) -> dict[str, Any]:
        seen.append(list(selected))
        return {h: {"ok": True, "skipped": False, "actions": [], "warning": None} for h in selected}

    monkeypatch.setattr(cli_ops, "install_harnesses", fake_install)
    assert cli.main(["install-harness", "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert seen == [["codex"]]

    assert cli.main(["install-harness", "--all", "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert seen[1] == ["antigravity", "hermes", "codex"]


def test_cli_doctor_reports_status_and_fails_when_bridge_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        'server_url = "https://artifacts.example.ts.net"\nagent_token = "tok"\nclient_id = "ws-1"\nbridge_health_port = 18196\n',
        encoding="utf-8",
    )
    orig_sync_client = SyncArtifactClient

    def server_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        return httpx.Response(200, json={"items": [], "next_cursor": None})

    monkeypatch.setattr(
        cli_ops,
        "SyncArtifactClient",
        lambda url, tok, **kw: orig_sync_client(
            url,
            tok,
            max_retries=0,
            transport=httpx.MockTransport(server_handler),
        ),
    )

    real_http_client = httpx.Client

    def _fake_http_ok(**kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ok": True, "connected": True})
        )
        return real_http_client(**kwargs)

    monkeypatch.setattr(cli_ops.httpx, "Client", _fake_http_ok)
    rc = cli.main(["doctor", "--config", str(cfg_path), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["server"]["ok"] is True
    assert report["server"]["auth_probe_ok"] is True
    assert report["bridge"]["ok"] is True
    assert set(report["harnesses"].keys()) == {"antigravity", "hermes", "codex"}

    # Bridge down -> doctor returns ok: false and exit 1
    def _fake_http_down(**kwargs: Any) -> httpx.Client:
        def _boom(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=req)

        kwargs["transport"] = httpx.MockTransport(_boom)
        return real_http_client(**kwargs)

    monkeypatch.setattr(cli_ops.httpx, "Client", _fake_http_down)
    rc_down = cli.main(["doctor", "--config", str(cfg_path), "--json"])
    assert rc_down == 1
    report_down = json.loads(capsys.readouterr().out)
    assert report_down["ok"] is False
    assert report_down["bridge"]["ok"] is False


def test_cli_doctor_uses_binary_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    class _FakeDiscovery:
        def __init__(self, overrides: Any = None) -> None:
            seen["overrides"] = overrides

        def discover_all(self) -> dict[Harness, str | None]:
            return {
                Harness.ANTIGRAVITY: "/custom/agy",
                Harness.HERMES: "/custom/hermes",
                Harness.CODEX: None,
            }

    monkeypatch.setattr(disc_mod, "BinaryDiscovery", _FakeDiscovery)
    cfg = ClientConfig(server_url="https://artifacts.example.ts.net", state_dir=tmp_path)
    cfg.binaries.antigravity = "/custom/agy"
    found = cli._discover_harnesses(cfg)
    assert seen["overrides"] == cfg.binaries
    assert found == {"antigravity": "/custom/agy", "hermes": "/custom/hermes", "codex": None}


def test_cli_setup_rejects_dual_stdin_with_clear_guidance(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = cli.main(
        [
            "setup",
            "--url",
            "https://artifacts.example.ts.net",
            "--token-stdin",
            "--bridge-token-stdin",
            "--config",
            str(tmp_path / "config.toml"),
            "--skip-health-check",
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "--token-file" in err
    assert "--bridge-token-file" in err


def test_cli_main_error_classification(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_cmd_list", lambda args: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cli.main(["list", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "INTERNAL_ERROR"

    monkeypatch.setattr(cli, "_cmd_list", lambda args: (_ for _ in ()).throw(OSError("disk full")))
    assert cli.main(["list", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "IO_ERROR"

    monkeypatch.setattr(cli, "_cmd_list", lambda args: (_ for _ in ()).throw(TypeError("bad type")))
    assert cli.main(["list", "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "INVALID_REQUEST"


# ---------------------------------------------------------------------------
# v0.2.0 Media helpers, streaming upload, reserve->publish, and CLI tests
# ---------------------------------------------------------------------------


def test_parse_media_spec_handles_aliases_windows_drives_and_equals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit alias with relative and Windows absolute paths
    assert parse_media_spec("hero=images/chart.png") == ("hero", Path("images/chart.png"))
    assert parse_media_spec("fig_1.a=C:\\dir\\pic.png") == ("fig_1.a", Path("C:\\dir\\pic.png"))
    assert parse_media_spec("clip=a=b.mp4") == ("clip", Path("a=b.mp4"))

    # Windows drive letter path containing '=' must NOT be mis-split
    win_eq = r"D:\demo\foo=bar.png"
    alias_win, path_win = parse_media_spec(win_eq)
    assert path_win == Path(win_eq)
    assert alias_win == Path(win_eq).name
    assert alias_win != "D:\\demo\\foo"

    # POSIX path containing '=' must NOT be mis-split
    posix_eq = "/tmp/charts/a=b.png"
    alias_posix, path_posix = parse_media_spec(posix_eq)
    assert path_posix == Path(posix_eq)
    assert alias_posix == Path(posix_eq).name

    # Existing relative file containing '=' must NOT be mis-split
    local_eq = tmp_path / "a=b.png"
    local_eq.write_bytes(b"png")
    monkeypatch.chdir(tmp_path)
    assert parse_media_spec("a=b.png") == ("a=b.png", Path("a=b.png"))

    # Plain path
    assert parse_media_spec(str(tmp_path / "shot.webp")) == ("shot.webp", tmp_path / "shot.webp")

    # Invalid specs
    with pytest.raises(ValueError, match="empty"):
        parse_media_spec("")
    with pytest.raises(ValueError, match="empty"):
        parse_media_spec("   ")
    with pytest.raises(ValueError, match="empty"):
        parse_media_spec("hero=")


def test_guess_media_mime_and_name_allowlist_and_rejection() -> None:
    assert guess_media_mime_and_name(Path("a.png")) == ("image/png", "a.png")
    assert guess_media_mime_and_name(Path("PHOTO.JPG")) == ("image/jpeg", "PHOTO.JPG")
    assert guess_media_mime_and_name(Path("p.jpeg")) == ("image/jpeg", "p.jpeg")
    assert guess_media_mime_and_name(Path("anim.webp")) == ("image/webp", "anim.webp")
    assert guess_media_mime_and_name(Path("loop.gif")) == ("image/gif", "loop.gif")
    assert guess_media_mime_and_name(Path("clip.mp4")) == ("video/mp4", "clip.mp4")
    assert guess_media_mime_and_name(Path("clip.webm")) == ("video/webm", "clip.webm")
    assert guess_media_mime_and_name(Path("clip.mov")) == ("video/quicktime", "clip.mov")
    assert guess_media_mime_and_name(Path("song.mp3")) == ("audio/mpeg", "song.mp3")
    assert guess_media_mime_and_name(Path("sfx.wav")) == ("audio/wav", "sfx.wav")
    assert guess_media_mime_and_name(Path("voice.ogg")) == ("audio/ogg", "voice.ogg")

    # Safe basename extracted from override
    assert guess_media_mime_and_name(Path("raw.png"), filename="dir/my shot.png") == ("image/png", "my shot.png")

    # Disallowed extensions rejected clearly
    for bad in ("vec.svg", "page.html", "script.js", "noext"):
        with pytest.raises(ValueError, match="Unsupported media"):
            guess_media_mime_and_name(Path(bad))

    # Cannot spoof SVG as PNG or rename PNG to SVG
    with pytest.raises(ValueError, match="Unsupported media"):
        guess_media_mime_and_name(Path("evil.svg"), filename="safe.png")
    with pytest.raises(ValueError, match="Unsupported media"):
        guess_media_mime_and_name(Path("safe.png"), filename="evil.svg")


def test_substitute_media_placeholders_boundaries_and_single_pass() -> None:
    replacements = {
        "img": "/media/art_1/med_1",
        "img2": "/media/art_1/med_2",
        "img.png": "/media/art_1/med_3",
        "a=b.png": "/media/art_1/med_4",
        "chain": "media:img2",
    }
    html = (
        '<img src="media:img" alt="x">'
        "<img src='media:img2'>"
        '<img src="media:img_other">'
        '<img src="media:img.png?v=1">'
        '<div style="background:url(media:img)"></div>'
        '<img src="https://example.test/media:img">'
        '<span>socialmedia:img</span>'
        '<img src="media:a=b.png">'
        '<img src="media:chain">'
        '<script>const u = `media:img`;</script>'
    )
    out = substitute_media_placeholders(html, replacements)
    assert out == (
        '<img src="/media/art_1/med_1" alt="x">'
        "<img src='/media/art_1/med_2'>"
        '<img src="media:img_other">'
        '<img src="/media/art_1/med_3?v=1">'
        '<div style="background:url(/media/art_1/med_1)"></div>'
        '<img src="https://example.test/media:img">'
        '<span>socialmedia:img</span>'
        '<img src="/media/art_1/med_4">'
        '<img src="media:img2">'
        '<script>const u = `/media/art_1/med_1`;</script>'
    )


async def test_async_upload_media_streams_fresh_iterator_on_retry(tmp_path: Path) -> None:
    payload = (b"0123456789abcdef" * ((MEDIA_STREAM_CHUNK_BYTES // 16) * 2)) + b"TAIL-123"
    f = tmp_path / "big.png"
    f.write_bytes(payload)

    attempts: list[tuple[bytes, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        attempts.append((body, dict(request.headers)))
        if len(attempts) == 1:
            return httpx.Response(503, text="temporary failure")
        return httpx.Response(201, json=_sample_media("art_1", filename="café shot.png", size_bytes=len(body)))

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        res = await client.upload_media("art_1", f, filename="café shot.png")

    assert res["media_id"] == "med_0123456789abcdef"
    assert len(attempts) == 2
    assert attempts[0][0] == payload
    assert attempts[1][0] == payload
    key0 = attempts[0][1]["idempotency-key"]
    key1 = attempts[1][1]["idempotency-key"]
    assert key0 == key1 and key0.startswith("idem_")
    assert attempts[1][1]["content-type"] == "image/png"
    assert attempts[1][1]["content-length"] == str(len(payload))
    assert attempts[1][1]["x-media-filename"] == "caf%C3%A9%20shot.png"


def test_sync_upload_media_streams_fresh_iterator_on_retry_and_rejects_bad_files(tmp_path: Path) -> None:
    payload = b"SYNC" * (MEDIA_STREAM_CHUNK_BYTES // 2) + b"END"
    f = tmp_path / "clip.mp4"
    f.write_bytes(payload)
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    svg = tmp_path / "bad.svg"
    svg.write_text("<svg/>", encoding="utf-8")

    attempts: list[tuple[bytes, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        attempts.append((body, request.headers.get("Idempotency-Key"), request.headers.get("Content-Length")))
        if len(attempts) == 1:
            raise httpx.ReadTimeout("dropped", request=request)
        return httpx.Response(201, json=_sample_media("art_s", filename="clip.mp4", mime_type="video/mp4", size_bytes=len(body)))

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(ValueError, match="not found"):
            client.upload_media("art_s", tmp_path / "missing.png")
        with pytest.raises(ValueError, match="empty"):
            client.upload_media("art_s", empty)
        with pytest.raises(ValueError, match="Unsupported media"):
            client.upload_media("art_s", svg)
        assert attempts == []

        res = client.upload_media("art_s", f)
    assert res["mime_type"] == "video/mp4"
    assert len(attempts) == 2
    assert attempts[0][0] == payload
    assert attempts[1][0] == payload
    assert attempts[0][1] == attempts[1][1]
    assert attempts[0][2] == str(len(payload))


async def test_async_publish_with_media_reserve_upload_publish_and_cleanup(tmp_path: Path) -> None:
    img1 = tmp_path / "one.png"
    img1.write_bytes(b"one-bytes")
    img2 = tmp_path / "two.png"
    img2.write_bytes(b"two-bytes")

    events: list[str] = []
    published_payloads: list[dict[str, Any]] = []
    fail_second_upload = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        events.append(f"{request.method} {path}")
        if request.method == "POST" and path == "/api/v1/artifacts/reserve":
            return httpx.Response(201, json={"artifact_id": "art_res_42", "expires_at_ms": 999999})
        if request.method == "DELETE" and path == "/api/v1/artifacts/reserve/art_res_42":
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and path == "/api/v1/artifacts/art_res_42/media":
            fname = request.headers.get("X-Media-Filename", "")
            if fail_second_upload and fname == "two.png":
                return httpx.Response(500, json=error_envelope(ErrorCode.MEDIA_QUOTA_EXCEEDED, "quota full"))
            mid = "med_1111111111111111" if fname == "one.png" else "med_2222222222222222"
            return httpx.Response(201, json=_sample_media("art_res_42", media_id=mid, filename=fname))
        if request.method == "POST" and path == "/api/v1/artifacts":
            published_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=_sample_summary("art_res_42", version=1))
        return httpx.Response(404)

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        # Empty media_specs calls publish directly without reserve
        await client.publish_with_media(
            {"title": "Plain", "html": "<p>plain</p>", "harness": "standalone"},
            [],
        )
        assert events == ["POST /api/v1/artifacts"]
        events.clear()
        published_payloads.clear()

        # Bad local file fails before reserve
        bad_svg = tmp_path / "x.svg"
        bad_svg.write_text("<svg/>", encoding="utf-8")
        with pytest.raises(ValueError, match="Unsupported media"):
            await client.publish_with_media(
                {"title": "Bad", "html": "<p>x</p>", "harness": "standalone"},
                [str(bad_svg)],
            )
        assert events == []

        # Happy path: reserve -> upload 1 -> upload 2 -> publish v1
        res = await client.publish_with_media(
            {
                "title": "Gallery",
                "html": '<img src="media:hero"><img src="media:one.png"><img src="media:two.png">',
                "harness": "standalone",
            },
            [f"hero={img1}", str(img2)],
        )
        assert res["artifact_id"] == "art_res_42"
        assert res["version"] == 1
        assert events == [
            "POST /api/v1/artifacts/reserve",
            "POST /api/v1/artifacts/art_res_42/media",
            "POST /api/v1/artifacts/art_res_42/media",
            "POST /api/v1/artifacts",
        ]
        assert published_payloads[0]["reserved_artifact_id"] == "art_res_42"
        assert published_payloads[0]["html"] == (
            '<img src="/media/art_res_42/med_1111111111111111">'
            '<img src="/media/art_res_42/med_1111111111111111">'
            '<img src="/media/art_res_42/med_2222222222222222">'
        )

        # Failure on 2nd upload cleans up reservation and never publishes
        events.clear()
        fail_second_upload = True
        with pytest.raises(LocalArtifactsError) as exc_info:
            await client.publish_with_media(
                {"title": "Fail", "html": '<img src="media:hero">', "harness": "standalone"},
                [f"hero={img1}", str(img2)],
            )
        assert exc_info.value.code == ErrorCode.MEDIA_QUOTA_EXCEEDED
        assert events == [
            "POST /api/v1/artifacts/reserve",
            "POST /api/v1/artifacts/art_res_42/media",
            "POST /api/v1/artifacts/art_res_42/media",
            "DELETE /api/v1/artifacts/reserve/art_res_42",
        ]


async def test_update_with_media_preserves_old_version_on_failure(tmp_path: Path) -> None:
    img = tmp_path / "chart.png"
    img.write_bytes(b"chart-bytes")
    events: list[str] = []
    patch_bodies: list[dict[str, Any]] = []
    fail_upload = True

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        events.append(f"{request.method} {path}")
        if request.method == "POST" and path == "/api/v1/artifacts/art_u/media":
            if fail_upload:
                return httpx.Response(413, json=error_envelope(ErrorCode.MEDIA_QUOTA_EXCEEDED, "too big"))
            return httpx.Response(201, json=_sample_media("art_u", media_id="med_aaaaaaaaaaaaaaaa", filename="chart.png"))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_u":
            patch_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=_sample_summary("art_u", version=2))
        return httpx.Response(404)

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(LocalArtifactsError):
            await client.update_with_media(
                "art_u",
                {"html": '<img src="media:chart">', "expected_version": 1},
                [f"chart={img}"],
            )
        assert events == ["POST /api/v1/artifacts/art_u/media"]
        assert patch_bodies == []

        events.clear()
        fail_upload = False
        res = await client.update_with_media(
            "art_u",
            {"html": '<img src="media:chart">', "expected_version": 1},
            [f"chart={img}"],
        )
        assert res["version"] == 2
        assert events == [
            "POST /api/v1/artifacts/art_u/media",
            "PATCH /api/v1/artifacts/art_u",
        ]
        assert patch_bodies[0]["html"] == '<img src="/media/art_u/med_aaaaaaaaaaaaaaaa">'


def test_sync_client_media_endpoints_and_publish_cleanup(tmp_path: Path) -> None:
    img = tmp_path / "sync.png"
    img.write_bytes(b"sync-bytes")
    events: list[str] = []
    fail_upload = True

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        events.append(f"{request.method} {path}")
        if request.method == "POST" and path == "/api/v1/artifacts/reserve":
            return httpx.Response(201, json={"artifact_id": "art_sync_res", "expires_at_ms": 999999})
        if request.method == "DELETE" and path == "/api/v1/artifacts/reserve/art_sync_res":
            return httpx.Response(200, json={"ok": True})
        if request.method == "POST" and path == "/api/v1/artifacts/art_sync_res/media":
            if fail_upload:
                return httpx.Response(415, json=error_envelope(ErrorCode.UNSUPPORTED_MEDIA_TYPE, "bad mime"))
            return httpx.Response(201, json=_sample_media("art_sync_res", media_id="med_bbbbbbbbbbbbbbbb", filename="sync.png"))
        if request.method == "GET" and path == "/api/v1/artifacts/art_sync_res/media":
            return httpx.Response(200, json={"artifact_id": "art_sync_res", "total_bytes": 10, "items": []})
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_sync_res/media/med_bbbbbbbbbbbbbbbb":
            return httpx.Response(200, json={"ok": True, "deleted": True})
        if request.method == "POST" and path == "/api/v1/artifacts":
            return httpx.Response(201, json=_sample_summary("art_sync_res", version=1))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_sync_res":
            return httpx.Response(200, json=_sample_summary("art_sync_res", version=2))
        return httpx.Response(404)

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=0,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(LocalArtifactsError):
            client.publish_with_media(
                {"title": "S", "html": '<img src="media:sync.png">', "harness": "standalone"},
                [str(img)],
            )
        assert "DELETE /api/v1/artifacts/reserve/art_sync_res" in events

        fail_upload = False
        assert client.publish_with_media(
            {"title": "S", "html": '<img src="media:sync.png">', "harness": "standalone"},
            [str(img)],
        )["version"] == 1
        assert client.list_media("art_sync_res")["artifact_id"] == "art_sync_res"
        assert client.delete_media("art_sync_res", "med_bbbbbbbbbbbbbbbb")["deleted"] is True
        assert client.update_with_media(
            "art_sync_res",
            {"html": '<img src="media:s">', "expected_version": 1},
            [f"s={img}"],
        )["version"] == 2


def test_cli_media_commands_and_publish_update_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('server_url = "https://artifacts.example.ts.net"\nagent_token = "tok"\n', encoding="utf-8")
    img = tmp_path / "photo.png"
    img.write_bytes(b"photo-bytes")
    svg = tmp_path / "bad.svg"
    svg.write_text("<svg/>", encoding="utf-8")

    published_bodies: list[dict[str, Any]] = []
    updated_bodies: list[dict[str, Any]] = []
    upload_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/artifacts/reserve":
            return httpx.Response(201, json={"artifact_id": "art_res_cli", "expires_at_ms": 999999})
        if request.method == "POST" and path.endswith("/media"):
            aid = path.split("/")[4]
            upload_headers.append(dict(request.headers))
            return httpx.Response(
                201,
                json=_sample_media(aid, media_id="med_cccccccccccccccc", filename="photo.png", size_bytes=11),
            )
        if request.method == "GET" and path == "/api/v1/artifacts/art_cli/media":
            return httpx.Response(
                200,
                json={
                    "artifact_id": "art_cli",
                    "total_bytes": 11,
                    "items": [_sample_media("art_cli", media_id="med_cccccccccccccccc")],
                },
            )
        if request.method == "DELETE" and path == "/api/v1/artifacts/art_cli/media/med_cccccccccccccccc":
            return httpx.Response(200, json={"ok": True, "deleted": True})
        if request.method == "POST" and path == "/api/v1/artifacts":
            published_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json=_sample_summary("art_res_cli", version=1))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_cli":
            updated_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=_sample_summary("art_cli", version=2))
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    orig_from_config = SyncArtifactClient.from_config
    monkeypatch.setattr(
        SyncArtifactClient,
        "from_config",
        classmethod(lambda cls, cfg=None, **kw: orig_from_config(cfg, transport=transport, max_retries=0)),
    )
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-cli-media")

    # upload (JSON and human-readable)
    assert cli.main(
        [
            "upload",
            "art_cli",
            str(img),
            "--filename",
            "renamed shot.png",
            "--idempotency-key",
            "idem_cli_up",
            "--config",
            str(cfg_path),
            "--json",
        ]
    ) == 0
    up_out = json.loads(capsys.readouterr().out)
    assert up_out["media_id"] == "med_cccccccccccccccc"
    assert upload_headers[-1]["x-media-filename"] == "renamed%20shot.png"
    assert upload_headers[-1]["idempotency-key"] == "idem_cli_up"

    assert cli.main(["upload", "art_cli", str(img), "--config", str(cfg_path)]) == 0
    human_out = capsys.readouterr().out
    assert "media_id: med_cccccccccccccccc" in human_out
    assert "src: /media/art_cli/med_cccccccccccccccc" in human_out

    # upload rejects SVG cleanly
    assert cli.main(["upload", "art_cli", str(svg), "--config", str(cfg_path), "--json"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "INVALID_REQUEST"

    # media-list
    assert cli.main(["media-list", "art_cli", "--config", str(cfg_path), "--json"]) == 0
    ml_out = json.loads(capsys.readouterr().out)
    assert ml_out["artifact_id"] == "art_cli"
    assert len(ml_out["items"]) == 1

    # media-delete
    assert cli.main(
        [
            "media-delete",
            "art_cli",
            "med_cccccccccccccccc",
            "--idempotency-key",
            "idem_cli_del",
            "--config",
            str(cfg_path),
            "--json",
        ]
    ) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "deleted": True}

    # publish --media (repeatable alias=path)
    assert cli.main(
        [
            "publish",
            "--title",
            "With Media",
            "--html",
            '<img src="media:hero">',
            "--media",
            f"hero={img}",
            "--config",
            str(cfg_path),
            "--json",
        ]
    ) == 0
    pub_out = json.loads(capsys.readouterr().out)
    assert pub_out["artifact_id"] == "art_res_cli"
    assert published_bodies[0]["reserved_artifact_id"] == "art_res_cli"
    assert published_bodies[0]["html"] == '<img src="/media/art_res_cli/med_cccccccccccccccc">'

    # update --media
    assert cli.main(
        [
            "update",
            "art_cli",
            "--html",
            '<img src="media:photo.png">',
            "--media",
            str(img),
            "--expected-version",
            "1",
            "--config",
            str(cfg_path),
            "--json",
        ]
    ) == 0
    capsys.readouterr()
    assert updated_bodies[0]["html"] == '<img src="/media/art_cli/med_cccccccccccccccc">'


async def test_client_base_options_unknown_kwargs_zero_retry_and_terminal_failure(
    tmp_path: Path,
) -> None:
    with pytest.raises(TypeError, match="bogus"):
        _reject_unknown_kwargs("demo", {"ok": 1, "bogus": 2}, frozenset({"ok"}))

    # Unknown kwargs rejected by public constructors, from_config, and option-dict helpers
    with pytest.raises(TypeError):
        ArtifactClient("https://artifacts.example.ts.net", unknown_opt=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        SyncArtifactClient.from_config(unknown_opt=True)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="bogus"):
        ArtifactClient._spec_get_artifact("art_1", {"bogus": 1})  # type: ignore[typeddict-item]
    with pytest.raises(TypeError, match="bogus"):
        ArtifactClient._spec_list_artifacts({"bogus": 1})  # type: ignore[typeddict-item]
    with pytest.raises(TypeError, match="bogus"):
        ArtifactClient._spec_ack_event("evt_1", {"bogus": 1})  # type: ignore[typeddict-item]

    # Default omission in option-dict spec builders
    get_spec = ArtifactClient._spec_get_artifact("art_1")
    assert get_spec.params == {"include_html": "false", "include_events": "true", "events_limit": 20}
    list_spec = ArtifactClient._spec_list_artifacts()
    assert list_spec.params == {
        "lifecycle_status": None,
        "workflow_status": None,
        "harness": None,
        "session_id": None,
        "limit": 20,
        "cursor": None,
    }

    # Zero-delay retries (0.0 must NOT be treated as falsy stop) + terminal transport failure
    async_attempts = 0

    def always_fail(request: httpx.Request) -> httpx.Response:
        nonlocal async_attempts
        async_attempts += 1
        raise httpx.ConnectError("down", request=request)

    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(always_fail),
    ) as client:
        assert client._next_retry_delay(0) == 0.0
        assert client._next_retry_delay(1, 503) == 0.0
        assert client._next_retry_delay(1, 400) is None
        assert client._next_retry_delay(2) is None
        with pytest.raises(LocalArtifactsError) as exc_async:
            await client.health()
        assert exc_async.value.status_code == 503
        assert async_attempts == 3

    sync_attempts = 0

    def always_fail_sync(request: httpx.Request) -> httpx.Response:
        nonlocal sync_attempts
        sync_attempts += 1
        raise httpx.ConnectError("down", request=request)

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(always_fail_sync),
    ) as sclient:
        with pytest.raises(LocalArtifactsError) as exc_sync:
            sclient.health()
        assert exc_sync.value.status_code == 503
        assert sync_attempts == 3

    # Upload media terminal transport failure & unknown upload options
    img = tmp_path / "shot.png"
    img.write_bytes(b"png-bytes")
    with pytest.raises(TypeError, match="bogus"):
        ArtifactClient("https://artifacts.example.ts.net")._prepare_upload_target(
            "art_1", img, {"bogus": 1}  # type: ignore[typeddict-item]
        )


async def test_client_sync_async_local_ack_and_update_with_media_without_html(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    acked_calls: list[tuple[str, Path | None]] = []
    monkeypatch.setattr(
        client_base,
        "mark_event_acked_local",
        lambda event_id, db_path=None: acked_calls.append((event_id, db_path)),
    )

    img = tmp_path / "pic.png"
    img.write_bytes(b"pic-bytes")
    patch_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/media"):
            return httpx.Response(201, json=_sample_media("art_p", media_id="med_dddddddddddddddd", filename="pic.png"))
        if request.method == "PATCH" and path == "/api/v1/artifacts/art_p":
            patch_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json=_sample_summary("art_p", version=2))
        if request.method == "POST" and path == "/api/v1/artifacts/art_p/reply":
            return httpx.Response(200, json=_sample_summary("art_p", version=2))
        if request.method == "POST" and path.endswith("/ack"):
            return httpx.Response(200, json=_sample_summary("art_p", version=2))
        return httpx.Response(404)

    db_path = tmp_path / "bridge.db"
    async with ArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        bridge_db_path=db_path,
        transport=httpx.MockTransport(handler),
    ) as aclient:
        await aclient.update_with_media("art_p", {"title": "No HTML", "ack_event_id": "evt_u_a"}, [str(img)])
        await aclient.reply("art_p", {"message": "ok", "ack_event_id": "evt_r_a"})
        await aclient.ack_event("evt_k_a", status="idle")

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        bridge_db_path=db_path,
        transport=httpx.MockTransport(handler),
    ) as sclient:
        sclient.update_with_media("art_p", {"title": "No HTML Sync", "ack_event_id": "evt_u_s"}, [str(img)])
        sclient.reply("art_p", {"message": "ok", "ack_event_id": "evt_r_s"})
        sclient.ack_event("evt_k_s", status="idle")

    assert all("html" not in body for body in patch_bodies)
    assert acked_calls == [
        ("evt_u_a", db_path),
        ("evt_r_a", db_path),
        ("evt_k_a", db_path),
        ("evt_u_s", db_path),
        ("evt_r_s", db_path),
        ("evt_k_s", db_path),
    ]
