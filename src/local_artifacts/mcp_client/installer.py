"""Cross-platform idempotent MCP + Skill installer for Antigravity, Hermes, and Codex."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from local_artifacts.mcp_client.installer_configs import (
    ANTIGRAVITY_MCP_ALLOW_RULE,
    SERVER_ENTRY_NAME,
    ConfigOpOptions,
    _backup_and_write_text,
    _join_warnings,
    _patch_hermes_yaml,
    _resolve_antigravity_cli_dir,
    _resolve_write_target,
    _update_antigravity_cli_permissions,
    _update_antigravity_hooks_config,
    _update_codex_hooks_config,
    _update_json_mcp_config,
    _update_toml_mcp_config,
    _update_yaml_hermes_config,
    _yaml_quote,
    resolve_hook_command,
    resolve_mcp_executable,
)
from local_artifacts.mcp_client.installer_skills import (
    MANIFEST_FILENAME,
    SKILL_DIR_NAME,
    SkillOpOptions,
    _find_modified_skill_files,
    install_or_remove_skill,
)

SUPPORTED_HARNESSES = ("antigravity", "hermes", "codex")

__all__ = [
    "ANTIGRAVITY_MCP_ALLOW_RULE",
    "MANIFEST_FILENAME",
    "SERVER_ENTRY_NAME",
    "SKILL_DIR_NAME",
    "SUPPORTED_HARNESSES",
    "_backup_and_write_text",
    "_find_modified_skill_files",
    "_install_or_remove_skill",
    "_patch_hermes_yaml",
    "_resolve_write_target",
    "_yaml_quote",
    "detect_installed_harnesses",
    "install_harnesses",
    "resolve_harness_home",
    "resolve_hook_command",
    "resolve_mcp_executable",
]


def _install_or_remove_skill(
    harness: str,
    skill_dir: Path,
    *,
    uninstall: bool,
    dry_run: bool,
    force: bool,
) -> tuple[bool, list[str], str | None]:
    """Backwards-compatible wrapper around :func:`install_or_remove_skill`."""
    return install_or_remove_skill(
        harness,
        skill_dir,
        SkillOpOptions(uninstall=uninstall, dry_run=dry_run, force=force),
    )


def resolve_harness_home(
    harness: str,
    *,
    overrides: Mapping[str, Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve configuration root directory for a supported harness."""
    name = harness.strip().lower()
    if name not in SUPPORTED_HARNESSES:
        raise ValueError(
            f"Unsupported harness {harness!r}. Expected one of: {', '.join(SUPPORTED_HARNESSES)}."
        )
    if overrides and name in overrides and overrides[name]:
        return Path(overrides[name])

    environ = os.environ if env is None else env
    if name == "antigravity":
        if environ.get("ANTIGRAVITY_HOME"):
            return Path(environ["ANTIGRAVITY_HOME"])
        return Path.home() / ".gemini" / "config"

    if name == "hermes":
        if environ.get("HERMES_HOME"):
            return Path(environ["HERMES_HOME"])
        if sys.platform == "win32":
            local_app_data = environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            win_hermes = Path(local_app_data) / "hermes"
            if (win_hermes / "config.yaml").is_file():
                return win_hermes
        return Path.home() / ".hermes"

    # codex
    if environ.get("CODEX_HOME"):
        return Path(environ["CODEX_HOME"])
    return Path.home() / ".codex"


def detect_installed_harnesses(
    *,
    overrides: Mapping[str, Path | str] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return supported harnesses whose home config directory already exists."""
    return [
        name
        for name in SUPPORTED_HARNESSES
        if resolve_harness_home(name, overrides=overrides, env=env).is_dir()
    ]


def _record_config_step(
    actions: list[str],
    notes: list[str | None],
    result: tuple[bool, Path | None, str | list[str], str | None],
    backup_label: str,
) -> tuple[bool, Path | None]:
    changed, bak_path, msg, note = result
    if isinstance(msg, list):
        actions.extend(msg)
    else:
        actions.append(msg)
    if changed and bak_path is not None:
        actions.append(f"Backup existing {backup_label} to {bak_path}")
    notes.append(note)
    return changed, bak_path


def _configure_antigravity(
    home: Path,
    commands: tuple[str, str],
    opts: ConfigOpOptions,
    explicit_cli_home: Path | str | None,
) -> dict[str, Any]:
    resolved_exe, resolved_hook_cmd = commands
    actions: list[str] = []
    notes: list[str | None] = []
    config_path = home / "mcp_config.json"
    changed, bak_path = _record_config_step(
        actions,
        notes,
        _update_json_mcp_config(config_path, resolved_exe, opts),
        "config",
    )

    hooks_path = home / "hooks.json"
    h_changed, _ = _record_config_step(
        actions,
        notes,
        _update_antigravity_hooks_config(hooks_path, resolved_hook_cmd, opts),
        "hooks",
    )
    changed = changed or h_changed

    perm_path: Path | None = None
    cli_dir = _resolve_antigravity_cli_dir(home, explicit_cli_home=explicit_cli_home)
    if cli_dir is not None:
        perm_path = cli_dir / "settings.json"
        p_changed, _ = _record_config_step(
            actions,
            notes,
            _update_antigravity_cli_permissions(perm_path, opts),
            "CLI settings",
        )
        changed = changed or p_changed

    return {
        "config_path": config_path,
        "hooks_path": hooks_path,
        "perm_path": perm_path,
        "bak_path": bak_path,
        "changed": changed,
        "actions": actions,
        "notes": notes,
    }


def _configure_hermes(
    home: Path,
    commands: tuple[str, str],
    opts: ConfigOpOptions,
) -> dict[str, Any]:
    resolved_exe, resolved_hook_cmd = commands
    actions: list[str] = []
    notes: list[str | None] = []
    config_path = home / "config.yaml"
    changed, bak_path = _record_config_step(
        actions,
        notes,
        _update_yaml_hermes_config(config_path, resolved_exe, resolved_hook_cmd, opts),
        "config",
    )
    if not opts.uninstall:
        actions.append(
            "Note: Hermes shell hooks prompt once for consent on first interactive launch "
            "(inspect with `hermes hooks list`)."
        )
    return {
        "config_path": config_path,
        "hooks_path": config_path,
        "perm_path": None,
        "bak_path": bak_path,
        "changed": changed,
        "actions": actions,
        "notes": notes,
    }


def _configure_codex(
    home: Path,
    commands: tuple[str, str],
    opts: ConfigOpOptions,
) -> dict[str, Any]:
    resolved_exe, resolved_hook_cmd = commands
    actions: list[str] = []
    notes: list[str | None] = []
    config_path = home / "config.toml"
    changed, bak_path = _record_config_step(
        actions,
        notes,
        _update_toml_mcp_config(config_path, resolved_exe, opts),
        "config",
    )

    hooks_path = home / "hooks.json"
    h_changed, _ = _record_config_step(
        actions,
        notes,
        _update_codex_hooks_config(hooks_path, resolved_hook_cmd, opts),
        "hooks",
    )
    return {
        "config_path": config_path,
        "hooks_path": hooks_path,
        "perm_path": None,
        "bak_path": bak_path,
        "changed": changed or h_changed,
        "actions": actions,
        "notes": notes,
    }


def install_harnesses(
    harnesses: Sequence[str] | None = None,
    *,
    dry_run: bool = False,
    uninstall: bool = False,
    force: bool = False,
    harness_homes: Mapping[str, Path | str] | None = None,
    mcp_command: str | Path | None = None,
    hook_command: str | Path | None = None,
    antigravity_cli_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Install, update, or uninstall MCP config, lifecycle hooks, permissions, and skills."""
    selected = [h.strip().lower() for h in (harnesses or SUPPORTED_HARNESSES) if h.strip()]
    for name in selected:
        if name not in SUPPORTED_HARNESSES:
            raise ValueError(
                f"Unsupported harness {name!r}. Expected one of: {', '.join(SUPPORTED_HARNESSES)}."
            )

    resolved_exe = "" if uninstall else resolve_mcp_executable(mcp_command)
    cfg_opts = ConfigOpOptions(uninstall=uninstall, dry_run=dry_run)
    skill_opts = SkillOpOptions(uninstall=uninstall, dry_run=dry_run, force=force)

    results: dict[str, dict[str, Any]] = {}
    for name in selected:
        home = resolve_harness_home(name, overrides=harness_homes, env=env)
        skill_dir = home / "skills" / SKILL_DIR_NAME
        resolved_hook_cmd = "" if uninstall else resolve_hook_command(name, hook_command)
        commands = (resolved_exe, resolved_hook_cmd)

        if name == "antigravity":
            cfg = _configure_antigravity(home, commands, cfg_opts, antigravity_cli_home)
        elif name == "hermes":
            cfg = _configure_hermes(home, commands, cfg_opts)
        else:
            cfg = _configure_codex(home, commands, cfg_opts)

        actions: list[str] = cfg["actions"]
        notes: list[str | None] = cfg["notes"]
        skipped, skill_actions, skill_warning = install_or_remove_skill(name, skill_dir, skill_opts)
        actions.extend(skill_actions)
        notes.append(skill_warning)

        bak_path: Path | None = cfg["bak_path"]
        hooks_path: Path | None = cfg["hooks_path"]
        perm_path: Path | None = cfg["perm_path"]
        changed: bool = cfg["changed"]
        results[name] = {
            "ok": not skipped,
            "dry_run": dry_run,
            "uninstall": uninstall,
            "mcp_command": resolved_exe,
            "hook_command": resolved_hook_cmd,
            "config_path": str(cfg["config_path"]),
            "hooks_config_path": str(hooks_path) if hooks_path is not None else None,
            "permissions_config_path": str(perm_path) if perm_path is not None else None,
            "backup_path": str(bak_path) if (changed and bak_path is not None) else None,
            "skill_dir": str(skill_dir),
            "changed": changed,
            "skipped": skipped,
            "warning": _join_warnings(*notes),
            "actions": actions,
        }

    return results
