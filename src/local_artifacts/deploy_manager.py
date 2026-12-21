"""Cross-platform service manager for the local-artifacts push bridge daemon."""

from __future__ import annotations

import getpass
import importlib.resources
import json
import os
import posixpath
import shutil
import subprocess  # nosec B404
import sys
import time
from pathlib import Path
from typing import Any

from local_artifacts.core.config import (
    default_client_config_path,
    default_client_state_dir,
)

WINDOWS_TASK_NAME = "LocalArtifactsBridge"
LINUX_UNIT_NAME = "local-artifacts-bridge.service"
MACOS_LABEL = "io.local-artifacts.bridge"


def _validate_single_line(name: str, value: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"Template value for {name!r} must not contain newlines or NUL bytes")
    return value


def load_deploy_template(rel_path: str) -> str:
    """Load a deployment template from package resources (wheel-safe)."""
    parts = [part for part in rel_path.replace("\\", "/").split("/") if part]
    resource = importlib.resources.files("local_artifacts.resources.deploy")
    for part in parts:
        resource = resource.joinpath(part)
    return resource.read_text(encoding="utf-8")


def _xml_escape(value: str) -> str:
    """Escape XML special characters for safe interpolation into plist text nodes."""
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _render_placeholders(template: str, mapping: dict[str, str], *, xml_escape_values: bool = False) -> str:
    rendered = template
    for key, raw_value in mapping.items():
        value = _validate_single_line(key, raw_value)
        if xml_escape_values:
            value = _xml_escape(value)
        rendered = rendered.replace(f"@{key}@", value)
    return rendered


def _escape_systemd_quoted(value: str) -> str:
    """Escape backslashes, double quotes, and % specifiers for double-quoted systemd values."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _escape_systemd_specifier(value: str) -> str:
    """Escape % specifiers for unquoted systemd unit values."""
    return value.replace("%", "%%")


def build_user_path(existing_path: str | None = None, *, home: Path | None = None) -> str:
    """Build a sanitized POSIX PATH preserving current PATH plus common CLI tool directories."""
    raw = os.environ.get("PATH", "") if existing_path is None else existing_path
    split_sep = os.pathsep if existing_path is None else ":"
    base_home = home if home is not None else Path.home()
    home_str = base_home.as_posix().rstrip("/")
    candidates = [
        *raw.split(split_sep),
        f"{home_str}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        f"{home_str}/.npm-global/bin",
        f"{home_str}/.cargo/bin",
    ]
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in candidates:
        entry = item.strip()
        if not entry:
            continue
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entry):
            continue
        if entry not in seen:
            seen.add(entry)
            cleaned.append(entry)
    return ":".join(cleaned)


def protect_home_directives(venv_dir: str) -> str:
    """Return hardened ProtectHome directives for the server systemd unit.

    Renders ``ProtectHome=true`` by default. Only when the normalized virtualenv path
    lives under ``/home/`` does it render ``ProtectHome=tmpfs`` with a read-only
    bind mount for the virtualenv.
    """
    clean = _validate_single_line("VENV_DIR", venv_dir.rstrip("/"))
    normalized = posixpath.normpath(clean) if clean.startswith("/") else clean
    if normalized == "/home" or normalized.startswith("/home/"):
        return f"ProtectHome=tmpfs\nBindReadOnlyPaths={_escape_systemd_specifier(clean)}"
    return "ProtectHome=true"


def render_systemd_server_unit(
    *,
    service_user: str,
    venv_dir: str,
    env_file: str = "/etc/local-artifacts/server.env",
    work_dir: str = "/var/lib/local-artifacts",
    service_group: str | None = None,
) -> str:
    """Render the server systemd unit template."""
    template = load_deploy_template("systemd/local-artifacts-server.service.in")
    group = service_group if service_group is not None else service_user
    protect_directives = protect_home_directives(venv_dir)
    rendered = _render_placeholders(
        template,
        {
            "SERVICE_USER": _escape_systemd_specifier(service_user),
            "SERVICE_GROUP": _escape_systemd_specifier(group),
            "VENV_DIR": _escape_systemd_quoted(venv_dir.rstrip("/")),
            "ENV_FILE": _escape_systemd_specifier(env_file),
            "WORK_DIR": _escape_systemd_specifier(work_dir),
        },
    )
    return rendered.replace("@PROTECT_HOME_DIRECTIVES@", protect_directives)


def render_systemd_bridge_unit(
    *,
    python_exec: str,
    config_path: str,
    work_dir: str,
    user_path: str | None = None,
) -> str:
    """Render the user-level bridge systemd unit template."""
    template = load_deploy_template("systemd/local-artifacts-bridge.service.in")
    effective_path = build_user_path() if user_path is None else user_path
    return _render_placeholders(
        template,
        {
            "PYTHON_EXEC": _escape_systemd_quoted(python_exec),
            "CONFIG_PATH": _escape_systemd_quoted(config_path),
            "WORK_DIR": _escape_systemd_specifier(work_dir),
            "USER_PATH": _escape_systemd_quoted(effective_path),
        },
    )


def render_launchd_bridge_plist(
    *,
    python_exec: str,
    config_path: str,
    stdout_log: str,
    stderr_log: str,
    work_dir: str,
    label: str = MACOS_LABEL,
    user_path: str | None = None,
) -> str:
    """Render the macOS LaunchAgent plist template with strict XML escaping."""
    template = load_deploy_template("launchd/io.local-artifacts.bridge.plist.in")
    effective_path = build_user_path() if user_path is None else user_path
    return _render_placeholders(
        template,
        {
            "LABEL": label,
            "PYTHON_EXEC": python_exec,
            "CONFIG_PATH": config_path,
            "STDOUT_LOG": stdout_log,
            "STDERR_LOG": stderr_log,
            "WORK_DIR": work_dir,
            "USER_PATH": effective_path,
        },
        xml_escape_values=True,
    )


def resolve_windowless_python(python_exec: str | None = None, *, platform_name: str | None = None) -> str:
    """Return pythonw.exe on Windows when available so the bridge runs windowless."""
    exe = python_exec or sys.executable
    plat = (platform_name or sys.platform).lower()
    if plat == "win32":
        exe_path = Path(exe)
        if exe_path.name.lower() == "pythonw.exe":
            return str(exe_path)
        sibling = exe_path.with_name("pythonw.exe")
        if sibling.is_file():
            return str(sibling)
        found = shutil.which("pythonw.exe")
        if found:
            return found
    return exe


def _run_cmd(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
    # shell=False with explicit argv list (no shell interpolation).
    return subprocess.run(  # nosec B603
        cmd,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
        shell=False,
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _install_windows(
    *,
    start: bool,
    dry_run: bool,
    uninstall: bool,
    config_path: Path,
) -> dict[str, Any]:
    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
    python_exe = resolve_windowless_python(platform_name="win32")
    state_dir = default_client_state_dir()
    service_desc = f"Task Scheduler: {WINDOWS_TASK_NAME}"
    actions: list[str] = []

    resource = importlib.resources.files("local_artifacts.resources.deploy").joinpath(
        "windows", "register-bridge-task.ps1"
    )
    with importlib.resources.as_file(resource) as script_path:
        cmd = [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-TaskName",
            WINDOWS_TASK_NAME,
        ]
        if uninstall:
            cmd.append("-Uninstall")
        else:
            cmd.extend(["-PythonExe", python_exe, "-WorkingDirectory", str(state_dir)])
            if config_path != default_client_config_path():
                cmd.extend(["-ConfigPath", str(config_path)])
            if start:
                cmd.append("-Start")
        if dry_run:
            cmd.append("-DryRun")

        if dry_run:
            if uninstall:
                actions.append(f"Unregister Scheduled Task '{WINDOWS_TASK_NAME}'")
            else:
                actions.append(f"Ensure directory {state_dir}")
                actions.append(
                    f"Register Scheduled Task '{WINDOWS_TASK_NAME}' launching {python_exe} "
                    "-m local_artifacts.bridge.main (AtLogOn, RestartCount=999, PT1M, PT0S)"
                )
                if start:
                    actions.append(f"Start Scheduled Task '{WINDOWS_TASK_NAME}'")
            return {
                "ok": True,
                "platform": "windows",
                "service_path": service_desc,
                "actions": actions,
                "started": False,
                "dry_run": True,
                "uninstalled": uninstall,
            }

        if not uninstall:
            actions.append(f"Ensure directory {state_dir}")
            state_dir.mkdir(parents=True, exist_ok=True)

        proc = _run_cmd(cmd, check=False)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            return {
                "ok": False,
                "platform": "windows",
                "service_path": service_desc,
                "actions": actions,
                "started": False,
                "dry_run": False,
                "uninstalled": uninstall,
                "error": detail or f"PowerShell exited with code {proc.returncode}",
            }

        started = False
        if proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                if isinstance(parsed.get("actions"), list):
                    actions.extend(str(item) for item in parsed["actions"])
                started = bool(parsed.get("started", False))
            except json.JSONDecodeError:
                actions.append(proc.stdout.strip())
        return {
            "ok": True,
            "platform": "windows",
            "service_path": service_desc,
            "actions": actions,
            "started": started,
            "dry_run": False,
            "uninstalled": uninstall,
        }


def _install_macos(
    *,
    start: bool,
    dry_run: bool,
    uninstall: bool,
    config_path: Path,
) -> dict[str, Any]:
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
    state_dir = default_client_state_dir()
    log_dir = state_dir / "logs"
    stdout_log = log_dir / "bridge.launchd.out.log"
    stderr_log = log_dir / "bridge.launchd.err.log"
    actions: list[str] = []
    started = False
    uid = str(os.getuid()) if hasattr(os, "getuid") else "0"
    domain_target = f"gui/{uid}"
    service_target = f"{domain_target}/{MACOS_LABEL}"

    if uninstall:
        actions.append(f"launchctl bootout {service_target}")
        actions.append(f"Remove {plist_path}")
        if not dry_run:
            _run_cmd(["launchctl", "bootout", service_target], check=False)
            if plist_path.exists():
                plist_path.unlink()
        return {
            "ok": True,
            "platform": "macos",
            "service_path": str(plist_path),
            "actions": actions,
            "started": False,
            "dry_run": dry_run,
            "uninstalled": True,
        }

    content = render_launchd_bridge_plist(
        python_exec=sys.executable,
        config_path=str(config_path),
        stdout_log=str(stdout_log),
        stderr_log=str(stderr_log),
        work_dir=str(state_dir),
        label=MACOS_LABEL,
        user_path=build_user_path(),
    )
    warnings: list[str] = []
    actions.append(f"Ensure directory {log_dir}")
    actions.append(f"Write LaunchAgent plist to {plist_path}")
    if start:
        actions.append(f"launchctl bootout {service_target} (ignore if absent)")
        actions.append(f"launchctl bootstrap {domain_target} {plist_path}")
        actions.append(f"launchctl enable {service_target}")

    if not dry_run:
        log_dir.mkdir(parents=True, exist_ok=True)
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(content, encoding="utf-8")
        if start:
            _run_cmd(["launchctl", "bootout", service_target], check=False)
            for _ in range(20):
                probe = _run_cmd(["launchctl", "print", service_target], check=False)
                if probe.returncode != 0:
                    break
                time.sleep(0.1)
            proc = _run_cmd(["launchctl", "bootstrap", domain_target, str(plist_path)], check=False)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                base_err = detail or f"launchctl bootstrap failed with code {proc.returncode}"
                gui_hint = (
                    f" Note: over SSH or without an active GUI login session, "
                    f"'launchctl bootstrap {domain_target}' may fail; run from the logged-in desktop session."
                )
                return {
                    "ok": False,
                    "platform": "macos",
                    "service_path": str(plist_path),
                    "actions": actions,
                    "started": False,
                    "dry_run": False,
                    "uninstalled": False,
                    "error": base_err + gui_hint,
                }
            enable_proc = _run_cmd(["launchctl", "enable", service_target], check=False)
            if enable_proc.returncode != 0:
                detail = (enable_proc.stderr or enable_proc.stdout).strip()
                warnings.append(detail or f"launchctl enable returned code {enable_proc.returncode}")
            started = True

    result: dict[str, Any] = {
        "ok": True,
        "platform": "macos",
        "service_path": str(plist_path),
        "actions": actions,
        "started": started,
        "dry_run": dry_run,
        "uninstalled": False,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _install_linux(
    *,
    start: bool,
    dry_run: bool,
    uninstall: bool,
    config_path: Path,
) -> dict[str, Any]:
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    config_root = Path(xdg_config) if xdg_config else Path.home() / ".config"
    unit_path = config_root / "systemd" / "user" / LINUX_UNIT_NAME
    state_dir = default_client_state_dir()
    actions: list[str] = []
    started = False

    if uninstall:
        actions.append(f"systemctl --user disable --now {LINUX_UNIT_NAME}")
        actions.append(f"Remove {unit_path}")
        actions.append("systemctl --user daemon-reload")
        if not dry_run:
            _run_cmd(["systemctl", "--user", "disable", "--now", LINUX_UNIT_NAME], check=False)
            if unit_path.exists():
                unit_path.unlink()
            _run_cmd(["systemctl", "--user", "daemon-reload"], check=False)
        return {
            "ok": True,
            "platform": "linux",
            "service_path": str(unit_path),
            "actions": actions,
            "started": False,
            "dry_run": dry_run,
            "uninstalled": True,
        }

    content = render_systemd_bridge_unit(
        python_exec=sys.executable,
        config_path=str(config_path),
        work_dir=str(state_dir),
        user_path=build_user_path(),
    )
    warnings: list[str] = []
    actions.append(f"Write systemd user unit to {unit_path}")
    actions.append("systemctl --user daemon-reload")
    actions.append(f"systemctl --user enable {LINUX_UNIT_NAME}")
    if start:
        actions.append(f"systemctl --user restart {LINUX_UNIT_NAME}")

    if not dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(content, encoding="utf-8")
        reload_proc = _run_cmd(["systemctl", "--user", "daemon-reload"], check=False)
        if reload_proc.returncode != 0:
            detail = (reload_proc.stderr or reload_proc.stdout).strip()
            return {
                "ok": False,
                "platform": "linux",
                "service_path": str(unit_path),
                "actions": actions,
                "started": False,
                "dry_run": False,
                "uninstalled": False,
                "error": detail or f"systemctl --user daemon-reload failed with code {reload_proc.returncode}",
            }
        enable_proc = _run_cmd(["systemctl", "--user", "enable", LINUX_UNIT_NAME], check=False)
        if enable_proc.returncode != 0:
            detail = (enable_proc.stderr or enable_proc.stdout).strip()
            return {
                "ok": False,
                "platform": "linux",
                "service_path": str(unit_path),
                "actions": actions,
                "started": False,
                "dry_run": False,
                "uninstalled": False,
                "error": detail or f"systemctl --user enable failed with code {enable_proc.returncode}",
            }
        if start:
            restart_proc = _run_cmd(["systemctl", "--user", "restart", LINUX_UNIT_NAME], check=False)
            if restart_proc.returncode != 0:
                detail = (restart_proc.stderr or restart_proc.stdout).strip()
                return {
                    "ok": False,
                    "platform": "linux",
                    "service_path": str(unit_path),
                    "actions": actions,
                    "started": False,
                    "dry_run": False,
                    "uninstalled": False,
                    "error": detail or f"systemctl --user restart failed with code {restart_proc.returncode}",
                }
            started = True
        user_name = os.environ.get("USER") or getpass.getuser()
        linger_proc = _run_cmd(["loginctl", "show-user", user_name, "-p", "Linger"], check=False)
        if linger_proc.returncode == 0 and "Linger=no" in linger_proc.stdout:
            warnings.append(
                f"User lingering is disabled for {user_name!r}; the bridge may stop on logout. "
                f"Enable with: loginctl enable-linger {user_name}"
            )

    result: dict[str, Any] = {
        "ok": True,
        "platform": "linux",
        "service_path": str(unit_path),
        "actions": actions,
        "started": started,
        "dry_run": dry_run,
        "uninstalled": False,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def install_bridge(
    *,
    start: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    client_config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Install, start, or uninstall the OS-native push bridge background service."""
    config_path = Path(client_config_path) if client_config_path else default_client_config_path()
    plat = sys.platform.lower()
    if plat == "win32":
        return _install_windows(start=start, dry_run=dry_run, uninstall=uninstall, config_path=config_path)
    if plat == "darwin":
        return _install_macos(start=start, dry_run=dry_run, uninstall=uninstall, config_path=config_path)
    if plat.startswith("linux"):
        return _install_linux(start=start, dry_run=dry_run, uninstall=uninstall, config_path=config_path)
    return {
        "ok": False,
        "platform": plat,
        "service_path": "",
        "actions": [],
        "started": False,
        "dry_run": dry_run,
        "uninstalled": uninstall,
        "error": f"Unsupported platform for bridge service installation: {sys.platform}",
    }
