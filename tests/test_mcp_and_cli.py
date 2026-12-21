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
from local_artifacts.core.constants import ErrorCode, Harness
from local_artifacts.core.errors import LocalArtifactsError, error_envelope
from local_artifacts.mcp_client import cli, cli_ops
from local_artifacts.mcp_client.client import ArtifactClient, SyncArtifactClient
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


async def test_mcp_server_tools_and_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_PROJECT_ID", "HERMES_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(var, raising=False)

    published_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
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
        }
        assert set(by_name.keys()) == expected

        for ro_name in ("get_artifact", "get_event", "list_artifacts"):
            ann = by_name[ro_name].annotations
            assert ann is not None
            dumped = ann.model_dump(by_alias=True)
            assert dumped["readOnlyHint"] is True
            assert dumped["destructiveHint"] is False

        close_ann = by_name["close_artifact"].annotations.model_dump(by_alias=True)
        assert close_ann["destructiveHint"] is True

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

        # Exercise remaining 7 tools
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
