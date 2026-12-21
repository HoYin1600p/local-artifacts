"""Operator subcommand handlers (setup, install-harness, install-bridge, doctor)."""

from __future__ import annotations

import argparse
import getpass
import importlib.util
import json
import secrets
import shutil
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import tomli_w

from local_artifacts.core.config import ClientConfig, default_client_config_path
from local_artifacts.core.constants import DEFAULT_BRIDGE_HEALTH_PORT
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.mcp_client.client import SyncArtifactClient
from local_artifacts.mcp_client.fs_utils import atomic_write_bytes
from local_artifacts.mcp_client.installer import (
    SUPPORTED_HARNESSES,
    detect_installed_harnesses,
    install_harnesses,
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_BRIDGE_REQUIRED_MODULES = ("websockets", "aiosqlite")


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
    atomic_write_bytes(path, tomli_w.dumps(data).encode("utf-8"), mode=0o600)


def validate_server_url(raw_url: str) -> tuple[str, list[str]]:
    """Validate ``--url`` scheme/host and warn on non-loopback cleartext ``http://``."""
    url = raw_url.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(
            f"Invalid --url {raw_url!r}. Must start with 'http://' or 'https://' and include a hostname."
        )
    warnings: list[str] = []
    if parsed.scheme == "http" and parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        warnings.append(
            f"WARNING: Server URL {url!r} uses cleartext HTTP to a non-loopback host "
            f"({parsed.hostname!r}). Bearer tokens and artifact data will traverse the "
            "network unencrypted. Prefer HTTPS (e.g. via Tailscale Serve)."
        )
    return url, warnings


def cmd_setup(args: argparse.Namespace, print_result: Callable[..., None]) -> int:
    server_url, warnings = validate_server_url(args.url)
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
    data["server_url"] = server_url
    data["client_id"] = client_id
    if args.bridge_health_port is not None:
        data["bridge_health_port"] = args.bridge_health_port
    elif "bridge_health_port" not in existing:
        data["bridge_health_port"] = DEFAULT_BRIDGE_HEALTH_PORT
    if agent_token:
        data["agent_token"] = agent_token
    if bridge_token:
        data["bridge_token"] = bridge_token

    _atomic_write_toml(cfg_path, data)

    for warning in warnings:
        print(warning, file=sys.stderr)

    health_ok: bool | None = None
    health_detail: Any = None
    auth_probe_ok: bool | None = None
    auth_probe_detail: Any = None
    if not args.skip_health_check:
        try:
            with SyncArtifactClient(data["server_url"], agent_token, max_retries=1) as client:
                health_detail = client.health()
                health_ok = True
                if agent_token:
                    try:
                        client.list_artifacts(limit=1)
                        auth_probe_ok = True
                    except LocalArtifactsError as exc:
                        auth_probe_ok = False
                        auth_probe_detail = {"code": exc.code.value, "message": exc.message}
                        health_ok = False
        except LocalArtifactsError as exc:
            health_ok = False
            health_detail = {"code": exc.code.value, "message": exc.message}

    report: dict[str, Any] = {
        "ok": True if health_ok is None else health_ok,
        "config_path": str(cfg_path),
        "server_url": data["server_url"],
        "client_id": client_id,
        "bridge_health_port": data["bridge_health_port"],
        "agent_token_set": bool(agent_token),
        "bridge_token_set": bool(bridge_token),
        "health_ok": health_ok,
        "health": health_detail,
        "auth_probe_ok": auth_probe_ok,
    }
    if auth_probe_detail is not None:
        report["auth_probe_error"] = auth_probe_detail
    if warnings:
        report["warnings"] = warnings
    print_result(report, as_json=args.json)
    return 0 if report["ok"] else 1


def cmd_install_harness(args: argparse.Namespace) -> int:
    if args.harness:
        selected = [h.strip() for h in args.harness.split(",") if h.strip()]
    elif getattr(args, "all", False):
        selected = list(SUPPORTED_HARNESSES)
    else:
        selected = detect_installed_harnesses()
        if not selected:
            msg = (
                "No installed harness directories detected "
                f"({', '.join(SUPPORTED_HARNESSES)}). Pass --harness <name> or --all to configure explicitly."
            )
            if args.json:
                print(json.dumps({"ok": True, "detected": [], "message": msg}, indent=2))
            else:
                print(msg)
            return 0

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


def _missing_bridge_extras() -> list[str]:
    missing: list[str] = []
    for mod_name in _BRIDGE_REQUIRED_MODULES:
        if importlib.util.find_spec(mod_name) is None:
            missing.append(mod_name)
    return missing


def cmd_install_bridge(args: argparse.Namespace, print_result: Callable[..., None]) -> int:
    if not args.uninstall:
        missing = _missing_bridge_extras()
        if missing:
            msg = (
                f"Missing required bridge dependencies: {', '.join(missing)}. "
                "Install them with: pip install 'local-artifacts[bridge]'"
            )
            if args.json:
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(msg, file=sys.stderr)
            return 1

    try:
        from local_artifacts import deploy_manager  # noqa: PLC0415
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
    print_result(result, as_json=args.json)
    return 0 if result.get("ok", False) else 1


def discover_harnesses(config: ClientConfig | None = None) -> dict[str, str | None]:
    """Discover local harness CLI binaries, delegating to ``BinaryDiscovery`` when available."""
    try:
        from local_artifacts.bridge.discovery import BinaryDiscovery  # noqa: PLC0415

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


def cmd_doctor(args: argparse.Namespace, print_result: Callable[..., None]) -> int:
    cfg_path = Path(args.config) if args.config else default_client_config_path()
    cfg = ClientConfig.load(cfg_path)

    server_check: dict[str, Any] = {
        "ok": False,
        "url": f"{cfg.server_url.rstrip('/')}/api/v1/health",
        "auth_probe_ok": None,
    }
    try:
        with SyncArtifactClient(cfg.server_url, cfg.agent_token, timeout_sec=5.0, max_retries=0) as client:
            resp = client.health()
            server_check.update({"ok": True, "response": resp})
            if cfg.agent_token:
                try:
                    client.list_artifacts(limit=1)
                    server_check["auth_probe_ok"] = True
                except LocalArtifactsError as exc:
                    server_check["auth_probe_ok"] = False
                    server_check["auth_probe_error"] = f"{exc.code.value}: {exc.message}"
                    server_check["ok"] = False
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

    harnesses = discover_harnesses(cfg)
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
        "ok": cfg_path.is_file() and server_check["ok"] and bridge_check["ok"],
    }
    print_result(report, as_json=args.json)
    return 0 if report["ok"] else 1
