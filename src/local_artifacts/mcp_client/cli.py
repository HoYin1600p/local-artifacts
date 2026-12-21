"""Unified ``local-artifacts`` CLI for agents and operators."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

import httpx
import tomli_w

from local_artifacts.core.config import (
    ClientConfig,
    default_client_config_path,
)
from local_artifacts.core.constants import (
    DEFAULT_BRIDGE_HEALTH_PORT,
    DEFAULT_DEBOUNCE_MS,
    Harness,
    PushMode,
    WorkflowStatus,
)
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    FallbackTarget,
    PublishArtifactRequest,
    ReplyArtifactRequest,
    UpdateArtifactRequest,
)
from local_artifacts.mcp_client.client import SyncArtifactClient
from local_artifacts.mcp_client.installer import SUPPORTED_HARNESSES, install_harnesses
from local_artifacts.mcp_client.session_detect import resolve_session_context


def _read_html_input(html_arg: str | None, html_file: str | None) -> str | None:
    if html_file:
        if html_file == "-":
            return sys.stdin.read()
        return Path(html_file).read_text(encoding="utf-8")
    if html_arg is not None:
        if html_arg == "-":
            return sys.stdin.read()
        return html_arg
    return None


def _parse_json_obj(raw: str | None, flag_name: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON for {flag_name}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected a JSON object for {flag_name}")
    return parsed


def _read_secret_input(
    *,
    label: str,
    use_stdin: bool,
    file_path: str | None,
    allow_prompt: bool,
) -> str:
    if use_stdin and file_path:
        raise ValueError(f"Specify only one of stdin or file for {label}.")
    if use_stdin:
        return sys.stdin.read().strip()
    if file_path:
        return Path(file_path).read_text(encoding="utf-8").strip()
    if allow_prompt and sys.stdin.isatty():
        return getpass.getpass(f"{label}: ").strip()
    return ""


def _atomic_write_toml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = tomli_w.dumps(data).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _print_result(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if isinstance(data, dict):
        if "url" in data and "artifact_id" in data:
            print(f"artifact_id: {data['artifact_id']}")
            print(f"url: {data['url']}")
            if "version" in data:
                print(f"version: {data['version']}")
            if "display_badge" in data:
                print(f"status: {data['display_badge']}")
            return
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(data)


def _load_client(config_path: str | None) -> tuple[ClientConfig, SyncArtifactClient]:
    cfg = ClientConfig.load(Path(config_path) if config_path else None)
    return cfg, SyncArtifactClient.from_config(cfg)


def _cmd_publish(args: argparse.Namespace) -> int:
    html = _read_html_input(args.html, args.html_file)
    if not html:
        raise ValueError("Provide HTML via --html-file <path>, --html <html>, or --html - (stdin).")
    initial_state = _parse_json_obj(args.initial_state, "--initial-state") or {}
    cfg, client = _load_client(args.config)
    await_input = not args.no_await_input
    ctx = resolve_session_context(
        harness=args.harness,
        session_id=args.session_id,
        project_id=args.project_id,
        profile=args.profile,
        cwd=args.cwd,
        origin_client_id=args.origin_client_id,
        await_input=await_input,
        default_client_id=cfg.client_id,
    )
    effective_await = False if ctx.harness == Harness.STANDALONE and not ctx.session_id else await_input
    req = PublishArtifactRequest(
        title=args.title,
        description=args.description or "",
        html=html,
        libraries=args.library or [],
        initial_state=initial_state,
        state_schema_version=args.state_schema_version,
        push_mode=PushMode(args.push_mode),
        debounce_ms=args.debounce_ms,
        await_input=effective_await,
        harness=ctx.harness,
        session_id=ctx.session_id,
        origin_client_id=ctx.origin_client_id,
        fallback_target=FallbackTarget(
            project_id=ctx.project_id,
            cwd=ctx.cwd,
            profile=ctx.profile,
            on_closed=args.on_closed,
        ),
    )
    with client:
        res = client.publish(req, idempotency_key=args.idempotency_key)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    html = _read_html_input(args.html, args.html_file)
    state_patch = _parse_json_obj(args.state_patch, "--state-patch")
    req = UpdateArtifactRequest(
        html=html,
        title=args.title,
        description=args.description,
        libraries=args.library if args.library else None,
        state_patch=state_patch,
        state_schema_version=args.state_schema_version,
        expected_version=args.expected_version,
        change_summary=args.change_summary or "",
        reply_message=args.reply_message,
        push_mode=PushMode(args.push_mode) if args.push_mode else None,
        debounce_ms=args.debounce_ms,
        await_input=args.await_input,
        ack_event_id=args.ack_event_id,
    )
    _, client = _load_client(args.config)
    with client:
        res = client.update(args.artifact_id, req, idempotency_key=args.idempotency_key)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_reply(args: argparse.Namespace) -> int:
    host_data = _parse_json_obj(args.host_data, "--host-data")
    req = ReplyArtifactRequest(
        message=args.message,
        status=WorkflowStatus(args.status),
        ack_event_id=args.ack_event_id,
        host_data=host_data,
    )
    _, client = _load_client(args.config)
    with client:
        res = client.reply(args.artifact_id, req, idempotency_key=args.idempotency_key)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_get(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.get_artifact(
            args.artifact_id,
            include_html=args.include_html,
            version=args.version,
            include_events=not args.no_events,
            events_limit=args.events_limit,
            event_id=args.event_id,
        )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_event(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.get_event(args.event_id)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.list_artifacts(
            lifecycle_status=args.lifecycle_status,
            workflow_status=args.workflow_status,
            harness=args.harness,
            session_id=args.session_id,
            limit=args.limit,
            cursor=args.cursor,
        )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.ack_event(
            args.event_id,
            note=args.note or "",
            status=args.status,
            artifact_id=args.artifact_id,
            idempotency_key=args.idempotency_key,
        )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_close(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        if args.delete:
            res = client.delete_artifact(args.artifact_id, idempotency_key=args.idempotency_key)
        else:
            res = client.close_artifact(
                args.artifact_id,
                reason=args.reason or "",
                idempotency_key=args.idempotency_key,
            )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else default_client_config_path()
    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        with cfg_path.open("rb") as fh:
            existing = tomllib.load(fh)

    if args.token_stdin and args.bridge_token_stdin:
        raise ValueError(
            "Cannot read both agent token and bridge token from stdin simultaneously. "
            "Use --token-file / --bridge-token-file, or omit both flags for interactive hidden prompts."
        )

    agent_token = _read_secret_input(
        label="Agent token",
        use_stdin=args.token_stdin,
        file_path=args.token_file,
        allow_prompt=True,
    )
    if not agent_token and existing.get("agent_token"):
        agent_token = str(existing["agent_token"])

    bridge_token = _read_secret_input(
        label="Bridge token (optional, Enter to skip)",
        use_stdin=args.bridge_token_stdin,
        file_path=args.bridge_token_file,
        allow_prompt=(not args.token_stdin and not args.token_file and sys.stdin.isatty()),
    )
    if not bridge_token and existing.get("bridge_token"):
        bridge_token = str(existing["bridge_token"])

    client_id = args.client_id or str(existing.get("client_id") or "") or f"ws-{secrets.token_hex(4)}"
    data = dict(existing)
    data["server_url"] = args.url.rstrip("/")
    data["client_id"] = client_id
    data["bridge_health_port"] = args.bridge_health_port
    if agent_token:
        data["agent_token"] = agent_token
    if bridge_token:
        data["bridge_token"] = bridge_token

    _atomic_write_toml(cfg_path, data)

    health_ok: bool | None = None
    health_detail: Any = None
    if not args.skip_health_check:
        try:
            with SyncArtifactClient(data["server_url"], agent_token, max_retries=1) as client:
                health_detail = client.health()
                health_ok = True
        except LocalArtifactsError as exc:
            health_ok = False
            health_detail = {"code": exc.code.value, "message": exc.message}

    report = {
        "ok": True if health_ok is None else health_ok,
        "config_path": str(cfg_path),
        "server_url": data["server_url"],
        "client_id": client_id,
        "agent_token_set": bool(agent_token),
        "bridge_token_set": bool(bridge_token),
        "health_ok": health_ok,
        "health": health_detail,
    }
    _print_result(report, as_json=args.json)
    return 0 if report["ok"] else 1


def _cmd_install_harness(args: argparse.Namespace) -> int:
    selected = [h.strip() for h in args.harness.split(",") if h.strip()] if args.harness else list(SUPPORTED_HARNESSES)
    results = install_harnesses(
        selected,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        force=args.force,
    )
    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for name, info in results.items():
            status = "SKIPPED" if info["skipped"] else ("DRY-RUN" if args.dry_run else "OK")
            print(f"[{name}] {status}")
            for action in info["actions"]:
                print(f"  - {action}")
            if info["warning"]:
                print(f"  ! {info['warning']}")
    return 0 if all(item["ok"] for item in results.values()) else 1


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    try:
        from local_artifacts import deploy_manager
    except ImportError:
        msg = (
            "Bridge service manager (local_artifacts.deploy_manager) is not available in this "
            "installation yet. Reinstall the full package or run scripts/install-bridge.py directly."
        )
        if args.json:
            print(json.dumps({"ok": False, "error": msg}, indent=2))
        else:
            print(msg, file=sys.stderr)
        return 1

    cfg_path = Path(args.config) if args.config else None
    result = deploy_manager.install_bridge(
        start=args.start,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        client_config_path=cfg_path,
    )
    _print_result(result, as_json=args.json)
    return 0 if result.get("ok", False) else 1


def _discover_harnesses(config: ClientConfig | None = None) -> dict[str, str | None]:
    try:
        from local_artifacts.bridge.discovery import BinaryDiscovery

        overrides = config.binaries if config is not None else None
        found = BinaryDiscovery(overrides).discover_all()
        return {h.value: path for h, path in found.items()}
    except ImportError:
        pass

    return {
        "antigravity": shutil.which("agy") or shutil.which("antigravity"),
        "hermes": shutil.which("hermes"),
        "codex": shutil.which("codex"),
    }


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else default_client_config_path()
    cfg = ClientConfig.load(cfg_path)

    server_check: dict[str, Any] = {"ok": False, "url": f"{cfg.server_url.rstrip('/')}/api/v1/health"}
    try:
        with SyncArtifactClient(cfg.server_url, cfg.agent_token, timeout_sec=5.0, max_retries=0) as client:
            resp = client.health()
            server_check.update({"ok": True, "response": resp})
    except LocalArtifactsError as exc:
        server_check["error"] = f"{exc.code.value}: {exc.message}"

    bridge_url = f"http://127.0.0.1:{cfg.bridge_health_port}/health"
    bridge_check: dict[str, Any] = {"ok": False, "url": bridge_url}
    try:
        with httpx.Client(timeout=3.0) as http:
            r = http.get(bridge_url)
            if r.status_code < 400:
                try:
                    body = r.json()
                except ValueError:
                    body = r.text.strip()[:200]
                bridge_check.update({"ok": True, "status_code": r.status_code, "response": body})
            else:
                bridge_check.update({"status_code": r.status_code, "error": f"HTTP {r.status_code}"})
    except httpx.HTTPError as exc:
        bridge_check["error"] = str(exc)

    harnesses = _discover_harnesses(cfg)
    report = {
        "config": {
            "exists": cfg_path.is_file(),
            "path": str(cfg_path),
            "server_url": cfg.server_url,
            "client_id": cfg.client_id,
            "agent_token_set": bool(cfg.agent_token),
            "bridge_token_set": bool(cfg.bridge_token),
        },
        "server": server_check,
        "bridge": bridge_check,
        "harnesses": harnesses,
        "ok": cfg_path.is_file() and server_check["ok"],
    }
    _print_result(report, as_json=args.json)
    return 0 if report["ok"] else 1


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", help="Path to client config.toml override.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-artifacts",
        description="Unified agent and operator CLI for local-artifacts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # publish
    p_pub = sub.add_parser("publish", help="Publish a new HTML artifact.")
    p_pub.add_argument("--title", required=True)
    p_pub.add_argument("--description", default="")
    p_pub.add_argument("--html", help="HTML string, or '-' to read from stdin.")
    p_pub.add_argument("--html-file", help="Path to HTML file, or '-' for stdin.")
    p_pub.add_argument("--library", action="append", help="Vendored library alias (repeatable).")
    p_pub.add_argument("--initial-state", help="Initial state as JSON object string.")
    p_pub.add_argument("--state-schema-version", type=int, default=1)
    p_pub.add_argument("--push-mode", choices=["explicit_submit", "debounced_live"], default="explicit_submit")
    p_pub.add_argument("--debounce-ms", type=int, default=DEFAULT_DEBOUNCE_MS)
    p_pub.add_argument("--no-await-input", action="store_true")
    p_pub.add_argument("--harness", choices=[h.value for h in Harness])
    p_pub.add_argument("--session-id")
    p_pub.add_argument("--project-id")
    p_pub.add_argument("--profile")
    p_pub.add_argument("--cwd")
    p_pub.add_argument(
        "--on-closed",
        choices=["notify_only", "project_fallback", "new_session_fallback", "exec_fallback"],
        default="notify_only",
    )
    p_pub.add_argument("--origin-client-id")
    p_pub.add_argument("--idempotency-key")
    _add_common_flags(p_pub)
    p_pub.set_defaults(func=_cmd_publish)

    # update
    p_upd = sub.add_parser("update", help="Update an existing artifact.")
    p_upd.add_argument("artifact_id")
    p_upd.add_argument("--html", help="Updated HTML string, or '-' for stdin.")
    p_upd.add_argument("--html-file", help="Path to updated HTML file, or '-' for stdin.")
    p_upd.add_argument("--title")
    p_upd.add_argument("--description")
    p_upd.add_argument("--library", action="append")
    p_upd.add_argument("--state-patch", help="RFC 7396 JSON merge patch object.")
    p_upd.add_argument("--state-schema-version", type=int)
    p_upd.add_argument("--expected-version", type=int)
    p_upd.add_argument("--change-summary", default="")
    p_upd.add_argument("--reply-message")
    p_upd.add_argument("--push-mode", choices=["explicit_submit", "debounced_live"])
    p_upd.add_argument("--debounce-ms", type=int)
    await_group = p_upd.add_mutually_exclusive_group()
    await_group.add_argument("--await-input", dest="await_input", action="store_true", default=None)
    await_group.add_argument("--no-await-input", dest="await_input", action="store_false")
    p_upd.add_argument("--ack-event-id")
    p_upd.add_argument("--idempotency-key")
    _add_common_flags(p_upd)
    p_upd.set_defaults(func=_cmd_update)

    # reply
    p_rep = sub.add_parser("reply", help="Send a live reply message to an artifact.")
    p_rep.add_argument("artifact_id")
    p_rep.add_argument("--message", required=True)
    p_rep.add_argument("--status", choices=["replied", "waiting_for_input", "idle"], default="replied")
    p_rep.add_argument("--ack-event-id")
    p_rep.add_argument("--host-data", help="Optional JSON object attached to the host message.")
    p_rep.add_argument("--idempotency-key")
    _add_common_flags(p_rep)
    p_rep.set_defaults(func=_cmd_reply)

    # get
    p_get = sub.add_parser("get", help="Get artifact details, state, and optional HTML/events.")
    p_get.add_argument("artifact_id")
    p_get.add_argument("--include-html", action="store_true")
    p_get.add_argument("--version", type=int)
    p_get.add_argument("--no-events", action="store_true")
    p_get.add_argument("--events-limit", type=int, default=20)
    p_get.add_argument("--event-id", help="Also fetch exact untruncated event payload by event_id.")
    _add_common_flags(p_get)
    p_get.set_defaults(func=_cmd_get)

    # event
    p_ev = sub.add_parser("event", help="Get exact untruncated payload for an event_id.")
    p_ev.add_argument("event_id")
    _add_common_flags(p_ev)
    p_ev.set_defaults(func=_cmd_event)

    # list
    p_list = sub.add_parser("list", help="List artifacts with filtering and pagination.")
    p_list.add_argument("--lifecycle-status", choices=["active", "archived"])
    p_list.add_argument(
        "--workflow-status",
        choices=["idle", "waiting_for_input", "pending_agent", "replied"],
    )
    p_list.add_argument("--harness", choices=[h.value for h in Harness])
    p_list.add_argument("--session-id")
    p_list.add_argument("--limit", type=int, default=20)
    p_list.add_argument("--cursor")
    _add_common_flags(p_list)
    p_list.set_defaults(func=_cmd_list)

    # ack
    p_ack = sub.add_parser("ack", help="Acknowledge an event without sending a full reply.")
    p_ack.add_argument("event_id")
    p_ack.add_argument("--note", default="")
    p_ack.add_argument("--status", choices=["replied", "waiting_for_input", "idle"], default="replied")
    p_ack.add_argument("--artifact-id")
    p_ack.add_argument("--idempotency-key")
    _add_common_flags(p_ack)
    p_ack.set_defaults(func=_cmd_ack)

    # close
    p_cls = sub.add_parser("close", help="Archive (or delete with --delete) an artifact.")
    p_cls.add_argument("artifact_id")
    p_cls.add_argument("--reason", default="")
    p_cls.add_argument("--delete", action="store_true")
    p_cls.add_argument("--idempotency-key")
    _add_common_flags(p_cls)
    p_cls.set_defaults(func=_cmd_close)

    # setup
    p_setup = sub.add_parser("setup", help="Configure local client credentials and verify server health.")
    p_setup.add_argument("--url", required=True, help="Server base URL (e.g. https://your-server.your-tailnet.ts.net).")
    p_setup.add_argument("--client-id", help="Stable bridge client ID (auto-generated as ws-<hex> if omitted).")
    tok_group = p_setup.add_mutually_exclusive_group()
    tok_group.add_argument("--token-stdin", action="store_true", help="Read agent token from stdin.")
    tok_group.add_argument("--token-file", help="Read agent token from file.")
    btok_group = p_setup.add_mutually_exclusive_group()
    btok_group.add_argument("--bridge-token-stdin", action="store_true", help="Read bridge token from stdin.")
    btok_group.add_argument("--bridge-token-file", help="Read bridge token from file.")
    p_setup.add_argument("--bridge-health-port", type=int, default=DEFAULT_BRIDGE_HEALTH_PORT)
    p_setup.add_argument("--skip-health-check", action="store_true")
    _add_common_flags(p_setup)
    p_setup.set_defaults(func=_cmd_setup)

    # install-harness
    p_ih = sub.add_parser("install-harness", help="Install MCP server config and skills for local harnesses.")
    p_ih.add_argument(
        "--harness",
        help="Comma-separated harnesses to configure (antigravity,hermes,codex). Defaults to all.",
    )
    p_ih.add_argument("--dry-run", action="store_true")
    p_ih.add_argument("--uninstall", action="store_true")
    p_ih.add_argument("--force", action="store_true")
    p_ih.add_argument("--json", action="store_true")
    p_ih.set_defaults(func=_cmd_install_harness)

    # install-bridge
    p_ib = sub.add_parser("install-bridge", help="Install or remove the background bridge service.")
    p_ib.add_argument("--start", action="store_true")
    p_ib.add_argument("--uninstall", action="store_true")
    p_ib.add_argument("--dry-run", action="store_true")
    _add_common_flags(p_ib)
    p_ib.set_defaults(func=_cmd_install_bridge)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check config, server health, bridge health, and harness binaries.")
    _add_common_flags(p_doc)
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except LocalArtifactsError as exc:
        if getattr(args, "json", False):
            print(json.dumps(exc.to_envelope(), indent=2), file=sys.stderr)
        else:
            print(f"Error [{exc.code.value}]: {exc.message}", file=sys.stderr)
        return 1
    except Exception as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": {"code": "INVALID_REQUEST", "message": str(exc)}}, indent=2), file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
