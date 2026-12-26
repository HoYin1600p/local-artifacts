"""Unified ``local-artifacts`` CLI for agents and operators."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from local_artifacts.core.config import ClientConfig
from local_artifacts.core.constants import (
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
from local_artifacts.inbox_sync import (
    claim_pending_inbox_events,
    format_inbox_injection,
    resolve_default_bridge_db_path,
)
from local_artifacts.mcp_client.cli_media import (
    cmd_optimize_media,
    register_media_subparser,
)
from local_artifacts.mcp_client.cli_ops import (
    cmd_doctor,
    cmd_install_bridge,
    cmd_install_harness,
    cmd_setup,
    discover_harnesses,
)
from local_artifacts.mcp_client.cli_templates import (
    cmd_template,
    register_template_subparser,
    resolve_html_from_template_args,
)
from local_artifacts.mcp_client.client import SyncArtifactClient
from local_artifacts.mcp_client.session_detect import resolve_session_context

_discover_harnesses = discover_harnesses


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
        raise TypeError(f"Expected a JSON object for {flag_name}")
    return parsed


def _print_result(data: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    if isinstance(data, dict):
        if "media_id" in data and "src" in data:
            print(f"media_id: {data['media_id']}")
            if "artifact_id" in data:
                print(f"artifact_id: {data['artifact_id']}")
            print(f"src: {data['src']}")
            if "url" in data:
                print(f"url: {data['url']}")
            if "filename" in data:
                print(f"filename: {data['filename']}")
            if "mime_type" in data:
                print(f"mime_type: {data['mime_type']}")
            if "size_bytes" in data:
                print(f"size_bytes: {data['size_bytes']}")
            return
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
    html = resolve_html_from_template_args(
        args.template,
        args.template_data,
        template_sample=args.template_sample,
        allow_sample=True,
        html_arg=args.html,
        html_file=args.html_file,
        media_specs=args.media,
    )
    if html is None:
        html = _read_html_input(args.html, args.html_file)
    if not html:
        raise ValueError(
            "Provide HTML via --html-file <path>, --html <html>, --html - (stdin), "
            "or --template <name> (--template-data <path|-> | --template-sample)."
        )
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
    effective_cwd = "" if args.on_closed == "notify_only" else ctx.cwd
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
            cwd=effective_cwd,
            profile=ctx.profile,
            on_closed=args.on_closed,
        ),
    )
    with client:
        res = client.publish_with_media(req, args.media, idempotency_key=args.idempotency_key)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    html = resolve_html_from_template_args(
        args.template,
        args.template_data,
        template_sample=False,
        allow_sample=False,
        html_arg=args.html,
        html_file=args.html_file,
        media_specs=args.media,
    )
    if html is None:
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
        res = client.update_with_media(
            args.artifact_id,
            req,
            args.media,
            idempotency_key=args.idempotency_key,
        )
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


def _cmd_upload(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.upload_media(
            args.artifact_id,
            args.file,
            filename=args.filename,
            idempotency_key=args.idempotency_key,
        )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_media_list(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.list_media(args.artifact_id)
    _print_result(res, as_json=args.json)
    return 0


def _cmd_media_delete(args: argparse.Namespace) -> int:
    _, client = _load_client(args.config)
    with client:
        res = client.delete_media(
            args.artifact_id,
            args.media_id,
            idempotency_key=args.idempotency_key,
        )
    _print_result(res, as_json=args.json)
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    return cmd_setup(args, _print_result)


def _cmd_install_harness(args: argparse.Namespace) -> int:
    return cmd_install_harness(args)


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    return cmd_install_bridge(args, _print_result)


def _cmd_doctor(args: argparse.Namespace) -> int:
    return cmd_doctor(args, _print_result)


def _cmd_template(args: argparse.Namespace) -> int:
    return cmd_template(args, _print_result)


def _cmd_optimize_media(args: argparse.Namespace) -> int:
    return cmd_optimize_media(args, _print_result)


def _cmd_wait(args: argparse.Namespace) -> int:
    db_path = Path(args.db) if args.db else resolve_default_bridge_db_path(
        Path(args.config) if args.config else None
    )
    artifact_id = (args.artifact or "").strip() or None

    harness_val = ""
    session_val = ""
    if args.harness or args.session_id or not artifact_id:
        ctx = resolve_session_context(
            harness=args.harness,
            session_id=args.session_id,
            await_input=not bool(artifact_id),
        )
        harness_val = ctx.harness.value if ctx.harness != Harness.STANDALONE else ""
        session_val = ctx.session_id
        if artifact_id and not session_val:
            harness_val = ""

    interval = max(0.05, float(args.interval))
    timeout = max(0.0, float(args.timeout))
    deadline = (time.monotonic() + timeout) if timeout > 0 else None

    try:
        while True:
            events, remaining = claim_pending_inbox_events(
                harness_val,
                session_val,
                db_path=db_path,
                artifact_id=artifact_id,
                limit=args.limit,
                require_session_id=not bool(artifact_id),
            )
            if events:
                if args.json:
                    _print_result(
                        {"ok": True, "events": events, "remaining": remaining},
                        as_json=True,
                    )
                else:
                    print(format_inbox_injection(events, remaining))
                return 0
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    if args.json:
                        _print_result(
                            {"ok": False, "timeout": True, "events": [], "remaining": 0},
                            as_json=True,
                        )
                    else:
                        print("Timed out waiting for artifact event.", file=sys.stderr)
                    return 124
                time.sleep(min(interval, left))
            else:
                time.sleep(interval)
    except KeyboardInterrupt:
        return 130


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
    p_pub.add_argument("--template", help="Built-in template name (e.g. review-gallery).")
    p_pub.add_argument("--template-data", help="JSON spec file (or '-' for stdin) for --template.")
    p_pub.add_argument("--template-sample", action="store_true", help="Publish built-in sample spec for --template.")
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
    p_pub.add_argument(
        "--media",
        action="append",
        help="Attach a local media file as <[alias=]file_path> (repeatable; replaces media:<alias_or_basename>).",
    )
    p_pub.add_argument("--idempotency-key")
    _add_common_flags(p_pub)
    p_pub.set_defaults(func=_cmd_publish)

    # update
    p_upd = sub.add_parser("update", help="Update an existing artifact.")
    p_upd.add_argument("artifact_id")
    p_upd.add_argument("--html", help="Updated HTML string, or '-' for stdin.")
    p_upd.add_argument("--html-file", help="Path to updated HTML file, or '-' for stdin.")
    p_upd.add_argument("--template", help="Built-in template name (e.g. review-gallery).")
    p_upd.add_argument("--template-data", help="JSON spec file (or '-' for stdin) required with --template.")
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
    p_upd.add_argument(
        "--media",
        action="append",
        help="Attach a local media file as <[alias=]file_path> (repeatable; uploads before updating HTML).",
    )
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

    # upload
    p_upl = sub.add_parser("upload", help="Stream a local media file to an artifact.")
    p_upl.add_argument("artifact_id")
    p_upl.add_argument("file")
    p_upl.add_argument("--filename", help="Optional display filename override.")
    p_upl.add_argument("--idempotency-key")
    _add_common_flags(p_upl)
    p_upl.set_defaults(func=_cmd_upload)

    # media-list
    p_ml = sub.add_parser("media-list", help="List media attachments for an artifact.")
    p_ml.add_argument("artifact_id")
    _add_common_flags(p_ml)
    p_ml.set_defaults(func=_cmd_media_list)

    # media-delete
    p_md = sub.add_parser("media-delete", help="Delete a media attachment from an artifact.")
    p_md.add_argument("artifact_id")
    p_md.add_argument("media_id")
    p_md.add_argument("--idempotency-key")
    _add_common_flags(p_md)
    p_md.set_defaults(func=_cmd_media_delete)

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
    p_setup.add_argument(
        "--bridge-health-port",
        type=int,
        default=None,
        help="Bridge local health port (preserves existing value on re-run; defaults to 8196 on new config).",
    )
    p_setup.add_argument("--skip-health-check", action="store_true")
    _add_common_flags(p_setup)
    p_setup.set_defaults(func=_cmd_setup)

    # install-harness
    p_ih = sub.add_parser("install-harness", help="Install MCP server config and skills for local harnesses.")
    ih_group = p_ih.add_mutually_exclusive_group()
    ih_group.add_argument(
        "--harness",
        help="Comma-separated harnesses to configure (antigravity,hermes,codex). Defaults to detected harnesses.",
    )
    ih_group.add_argument(
        "--all",
        action="store_true",
        help="Configure all supported harnesses even if their home directory does not yet exist.",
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

    # wait
    p_wait = sub.add_parser(
        "wait",
        help="Wait with zero tokens/polling for a local session_inbox event to arrive.",
    )
    p_wait.add_argument("--artifact", help="Filter to a specific artifact_id.")
    p_wait.add_argument("--harness", choices=[h.value for h in Harness])
    p_wait.add_argument("--session-id", help="Session/conversation ID to watch.")
    p_wait.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="Timeout in seconds (0 waits indefinitely; exits 124 on timeout).",
    )
    p_wait.add_argument(
        "--interval",
        type=float,
        default=0.35,
        help="Local read-only SQLite check interval in seconds (default: 0.35).",
    )
    p_wait.add_argument("--limit", type=int, default=5, help="Max events to claim at once.")
    p_wait.add_argument("--db", help="Optional bridge_state.db path override.")
    _add_common_flags(p_wait)
    p_wait.set_defaults(func=_cmd_wait)

    # template
    register_template_subparser(sub, _cmd_template)

    # optimize-media
    register_media_subparser(sub, _cmd_optimize_media)

    return parser


def _emit_error(args: argparse.Namespace, code: str, message: str, *, label: str | None = None) -> int:
    if getattr(args, "json", False):
        print(json.dumps({"error": {"code": code, "message": message}}, indent=2), file=sys.stderr)
    else:
        prefix = f"{label}: " if label else f"Error [{code}]: "
        print(f"{prefix}{message}", file=sys.stderr)
    return 1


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
    except (ValueError, TypeError, ValidationError) as exc:
        return _emit_error(args, "INVALID_REQUEST", str(exc))
    except OSError as exc:
        return _emit_error(args, "IO_ERROR", str(exc), label="I/O Error")
    except Exception as exc:  # noqa: BLE001
        return _emit_error(args, "INTERNAL_ERROR", str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
