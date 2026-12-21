"""Unit tests for session detection, ArtifactClient, MCP server, and unified CLI."""

from __future__ import annotations

import io
import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import ErrorCode, Harness
from local_artifacts.core.errors import LocalArtifactsError, error_envelope
from local_artifacts.mcp_client import cli
from local_artifacts.mcp_client.client import ArtifactClient, SyncArtifactClient
from local_artifacts.mcp_client.mcp_server import _import_mcp_server, create_mcp_server
from local_artifacts.mcp_client.session_detect import resolve_session_context

# ---------------------------------------------------------------------------
# session_detect tests
# ---------------------------------------------------------------------------


def test_session_detect_antigravity() -> None:
    ctx = resolve_session_context(
        env={
            "ANTIGRAVITY_CONVERSATION_ID": "conv-abc-123",
            "ANTIGRAVITY_PROJECT_ID": "proj-xyz",
            "PWD": "/workspace/demo",
        }
    )
    assert ctx.harness == Harness.ANTIGRAVITY
    assert ctx.session_id == "conv-abc-123"
    assert ctx.project_id == "proj-xyz"
    assert ctx.cwd == "/workspace/demo"
    assert ctx.source == "env:antigravity"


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

    # Also rejects when neither harness nor env is set and await_input=True (MCP server case).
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
    requests_log: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append((request.method, request.url.path, dict(request.url.params)))
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True})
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
            return httpx.Response(204)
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
        assert deleted["ok"] is True


def test_sync_client_retries_504() -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(504, text="gateway timeout")
        return httpx.Response(200, json={"ok": True})

    with SyncArtifactClient(
        "https://artifacts.example.ts.net",
        "tok",
        max_retries=2,
        retry_backoff_sec=0.0,
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.health() == {"ok": True}
    assert count == 2


# ---------------------------------------------------------------------------
# MCP Server tests
# ---------------------------------------------------------------------------


async def test_mcp_server_tools_and_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_PROJECT_ID", "HERMES_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(var, raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/artifacts":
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
            return httpx.Response(200, json={"ok": True, "deleted": True})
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

        # Close tool can delete -> destructiveHint=True
        close_ann = by_name["close_artifact"].annotations.model_dump(by_alias=True)
        assert close_ann["destructiveHint"] is True

        # Invoke publish_artifact through MCP dispatch
        pub_res = await server.call_tool(
            "publish_artifact",
            {
                "title": "MCP Demo",
                "html": "<p>hello</p>",
                "harness": "hermes",
                "session_id": "h-sess-1",
            },
        )
        assert not pub_res.is_error
        pub_payload = json.loads(pub_res.content[0].text)
        assert pub_payload["version"] == 1
        assert pub_payload["current_version"] == 1

        # Calling publish without session_id when await_input=True raises ToolError
        # (which mcp surfaces to clients as CallToolResult(isError=True)).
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

        # Exercise remaining 7 tools
        upd = await server.call_tool("update_artifact", {"artifact_id": "art_mcp", "expected_version": 1})
        assert not upd.is_error
        rep = await server.call_tool(
            "reply_to_artifact",
            {"artifact_id": "art_mcp", "message": "Hi", "status": "waiting_for_input"},
        )
        assert not rep.is_error
        got = await server.call_tool("get_artifact", {"artifact_id": "art_mcp", "event_id": "evt_9"})
        assert not got.is_error
        assert json.loads(got.content[0].text)["requested_event"]["event_id"] == "evt_9"
        ev = await server.call_tool("get_event", {"event_id": "evt_9"})
        assert not ev.is_error
        lst = await server.call_tool("list_artifacts", {"limit": 5, "cursor": "c1"})
        assert not lst.is_error
        ack = await server.call_tool("ack_event", {"event_id": "evt_9", "status": "idle"})
        assert not ack.is_error
        cls_arch = await server.call_tool("close_artifact", {"artifact_id": "art_mcp", "delete": False})
        assert not cls_arch.is_error
        assert json.loads(cls_arch.content[0].text)["lifecycle_status"] == "archived"
        cls_del = await server.call_tool("close_artifact", {"artifact_id": "art_mcp", "delete": True})
        assert not cls_del.is_error
        assert json.loads(cls_del.content[0].text)["deleted"] is True
    finally:
        await client.aclose()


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


def _make_cli_client_factory(captured: list[tuple[str, str]]):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, request.url.path))
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "version": "0.1.0"})
        if request.method == "POST" and path == "/api/v1/artifacts":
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
            return httpx.Response(200, json={"ok": True, "deleted": True})
        return httpx.Response(404, json=error_envelope(ErrorCode.ARTIFACT_NOT_FOUND, "missing"))

    return httpx.MockTransport(handler)


def test_cli_agent_commands_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: list[tuple[str, str]] = []
    transport = _make_cli_client_factory(captured)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('server_url = "https://artifacts.example.ts.net"\nagent_token = "tok"\n', encoding="utf-8")

    orig_from_config = SyncArtifactClient.from_config

    def patched_from_config(cfg: ClientConfig | None = None, **kwargs: Any) -> SyncArtifactClient:
        return orig_from_config(cfg, transport=transport, max_retries=0)

    monkeypatch.setattr(SyncArtifactClient, "from_config", classmethod(lambda cls, cfg=None, **kw: patched_from_config(cfg, **kw)))
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-cli-1")

    html_file = tmp_path / "page.html"
    html_file.write_text("<h1>From file</h1>", encoding="utf-8")

    # publish from --html-file
    rc = cli.main(["publish", "--title", "CLI Test", "--html-file", str(html_file), "--config", str(cfg_path), "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["artifact_id"] == "art_cli"

    # publish from stdin (--html -)
    monkeypatch.setattr(sys, "stdin", io.StringIO("<h1>From stdin</h1>"))
    rc = cli.main(["publish", "--title", "CLI Stdin", "--html", "-", "--config", str(cfg_path), "--json"])
    assert rc == 0
    capsys.readouterr()

    # update, reply, get, event, list, ack, close (archive & delete)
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
    assert json.loads(capsys.readouterr().out)["deleted"] is True


def test_cli_setup_writes_config_via_stdin_and_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = tmp_path / "client" / "config.toml"
    bridge_tok_file = tmp_path / "bridge.tok"
    bridge_tok_file.write_text("bridge-secret-123\n", encoding="utf-8")

    # Reject raw --token flag
    with pytest.raises(SystemExit):
        cli.main(["setup", "--url", "https://artifacts.example.ts.net", "--token", "nope"])

    monkeypatch.setattr(sys, "stdin", io.StringIO("agent-secret-456\n"))
    monkeypatch.setattr(
        cli,
        "SyncArtifactClient",
        lambda url, tok, **kw: SyncArtifactClient(
            url,
            tok,
            max_retries=0,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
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
            "--config",
            str(cfg_path),
            "--json",
        ]
    )
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["client_id"].startswith("ws-")
    assert cfg_path.is_file()
    parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["server_url"] == "https://artifacts.example.ts.net"
    assert parsed["agent_token"] == "agent-secret-456"
    assert parsed["bridge_token"] == "bridge-secret-123"
    assert parsed["client_id"] == report["client_id"]


def test_cli_install_bridge_delegates_to_deploy_manager(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_install_bridge(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"ok": True, "platform": "test", "actions": ["noop"]}

    import local_artifacts

    fake_mod = SimpleNamespace(install_bridge=fake_install_bridge)
    monkeypatch.setitem(sys.modules, "local_artifacts.deploy_manager", fake_mod)
    monkeypatch.setattr(local_artifacts, "deploy_manager", fake_mod, raising=False)
    rc = cli.main(["install-bridge", "--dry-run", "--start", "--json"])
    assert rc == 0
    assert calls[0]["dry_run"] is True
    assert calls[0]["start"] is True
    assert calls[0]["uninstall"] is False
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_doctor_reports_status(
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
    monkeypatch.setattr(
        cli,
        "SyncArtifactClient",
        lambda url, tok, **kw: orig_sync_client(
            url,
            tok,
            max_retries=0,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True})),
        ),
    )

    real_http_client = httpx.Client

    def _fake_http_client(**kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(
            lambda req: httpx.Response(200, json={"ok": True, "connected": True})
        )
        return real_http_client(**kwargs)

    monkeypatch.setattr(cli.httpx, "Client", _fake_http_client)
    rc = cli.main(["doctor", "--config", str(cfg_path), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["server"]["ok"] is True
    assert report["bridge"]["ok"] is True
    assert set(report["harnesses"].keys()) == {"antigravity", "hermes", "codex"}


def test_cli_doctor_uses_binary_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from local_artifacts.bridge import discovery as disc_mod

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
