"""Config, CLI binary resolution, hooks, JSON/TOML/YAML patch helpers for harness installer."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w

from local_artifacts.mcp_client.fs_utils import atomic_write_bytes
from local_artifacts.mcp_client.yaml_patcher import (
    patch_hermes_hooks_yaml,
    patch_hermes_yaml,
    yaml_quote,
)

SERVER_ENTRY_NAME = "local-artifacts"
ANTIGRAVITY_MCP_ALLOW_RULE = "mcp(local-artifacts/*)"
_HOOK_MARKERS = ("local-artifacts-hook", "local_artifacts.hook_runner")
_CODEX_HOOK_STATUS_MESSAGE = "Checking local-artifacts inbox"
_HOOK_TIMEOUT_SEC = 5

# Backwards-compatible alias for any callers importing _yaml_quote from installer.
_yaml_quote = yaml_quote


@dataclass(frozen=True)
class ConfigOpOptions:
    """Operation flags shared across harness config update helpers."""

    uninstall: bool = False
    dry_run: bool = False


def _join_warnings(*notes: str | None) -> str | None:
    items = [note for note in notes if note]
    return " ".join(items) if items else None


def _resolve_write_target(path: Path) -> tuple[Path, str | None]:
    """Preserve symlink targets when safe; warn when a config path is a symlink."""
    if not path.is_symlink():
        return path, None
    resolved = path.resolve(strict=False)
    if resolved.is_file():
        return resolved, f"Preserved symlink {path} by updating target {resolved}."
    return (
        path,
        f"Warning: {path} is a dangling or non-file symlink ({resolved}); replacing symlink path directly.",
    )


def _backup_and_write_text(
    path: Path,
    content: str,
    *,
    dry_run: bool = False,
) -> tuple[Path | None, str | None]:
    """Write text atomically, saving a ``.bak`` backup first when modifying an existing file."""
    write_path, symlink_note = _resolve_write_target(path)
    backup_path = write_path.with_name(f"{write_path.name}.bak") if write_path.is_file() else None
    if dry_run:
        return backup_path, symlink_note
    if backup_path is not None:
        atomic_write_bytes(backup_path, write_path.read_bytes())
    atomic_write_bytes(write_path, content.encode("utf-8"))
    return backup_path, symlink_note


def _find_cli_binary(exe_stem: str, override: str | Path | None = None) -> str | None:
    """Locate a console-script binary in the active Python env or PATH."""
    if override is not None:
        return str(Path(override))

    exe_name = f"{exe_stem}.exe" if os.name == "nt" else exe_stem
    venv_dir = Path(sys.executable).resolve().parent
    for candidate_name in (exe_name, exe_stem):
        candidate = venv_dir / candidate_name
        if candidate.is_file():
            return str(candidate)

    found = shutil.which(exe_stem)
    if found:
        return str(Path(found).resolve())
    return None


def resolve_mcp_executable(override: str | Path | None = None) -> str:
    """Resolve the absolute path to ``local-artifacts-mcp`` without shell wrappers."""
    found = _find_cli_binary("local-artifacts-mcp", override)
    if found is not None:
        return found
    raise FileNotFoundError(
        "Could not locate the 'local-artifacts-mcp' executable in the current Python "
        "environment or PATH. Install with: pip install 'local-artifacts[mcp]'"
    )


def _quote_cmd_path(raw: str) -> str:
    if any(ch.isspace() for ch in raw) and not (raw.startswith('"') and raw.endswith('"')):
        return f'"{raw}"'
    return raw


def resolve_hook_command(harness: str, override: str | Path | None = None) -> str:
    """Resolve the fast command string invoking ``local-artifacts-hook <harness>``."""
    if override is not None:
        return f"{_quote_cmd_path(str(override))} {harness}"
    found = _find_cli_binary("local-artifacts-hook")
    if found is not None:
        return f"{_quote_cmd_path(found)} {harness}"
    return f"{_quote_cmd_path(str(Path(sys.executable).resolve()))} -m local_artifacts.hook_runner {harness}"


def _load_json_object(path: Path) -> dict[str, Any]:
    existing_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if not existing_text.strip():
        return {}
    parsed = json.loads(existing_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object in {path}")  # noqa: TRY004 - public contract expects ValueError
    return dict(parsed)


def _save_json_object(
    path: Path,
    data: dict[str, Any],
    *,
    dry_run: bool,
) -> tuple[Path | None, str | None]:
    new_text = json.dumps(data, indent=2) + "\n"
    return _backup_and_write_text(path, new_text, dry_run=dry_run)


def _mutate_server_entry(
    servers: dict[str, Any],
    mcp_command: str,
    *,
    uninstall: bool,
) -> tuple[bool, dict[str, Any]]:
    """Add, update, or remove ``SERVER_ENTRY_NAME`` in a server mapping."""
    if uninstall:
        if SERVER_ENTRY_NAME not in servers:
            return False, servers
        updated = dict(servers)
        updated.pop(SERVER_ENTRY_NAME, None)
        return True, updated

    desired = {"command": mcp_command, "args": []}
    if servers.get(SERVER_ENTRY_NAME) == desired:
        return False, servers
    updated = dict(servers)
    updated[SERVER_ENTRY_NAME] = desired
    return True, updated


def _is_managed_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("statusMessage") == _CODEX_HOOK_STATUS_MESSAGE:
        return True
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return False
    return any(marker in cmd for marker in _HOOK_MARKERS)


def _remove_codex_managed_hooks(ups_groups: list[Any]) -> tuple[bool, list[Any]]:
    new_groups: list[Any] = []
    removed_any = False
    for group in ups_groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            kept = [h for h in group["hooks"] if not _is_managed_hook_entry(h)]
            if len(kept) != len(group["hooks"]):
                removed_any = True
            if kept:
                updated_group = dict(group)
                updated_group["hooks"] = kept
                new_groups.append(updated_group)
        else:
            new_groups.append(group)
    return removed_any, new_groups


def _upsert_codex_managed_hook(
    ups_groups: list[Any],
    desired_entry: dict[str, Any],
) -> tuple[bool, list[Any]]:
    for group in ups_groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            for entry in group["hooks"]:
                if _is_managed_hook_entry(entry) and entry == desired_entry:
                    return False, ups_groups

    replaced = False
    new_groups: list[Any] = []
    for group in ups_groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            new_entries: list[Any] = []
            for entry in group["hooks"]:
                if _is_managed_hook_entry(entry) and not replaced:
                    new_entries.append(desired_entry)
                    replaced = True
                elif _is_managed_hook_entry(entry):
                    continue
                else:
                    new_entries.append(entry)
            if new_entries:
                updated_group = dict(group)
                updated_group["hooks"] = new_entries
                new_groups.append(updated_group)
        else:
            new_groups.append(group)
    if not replaced:
        new_groups.append({"hooks": [desired_entry]})
    return True, new_groups


def _update_antigravity_hooks_config(
    hooks_path: Path,
    hook_command: str,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Antigravity ``hooks.json`` preserving all unrelated hooks."""
    data = _load_json_object(hooks_path)

    if opts.uninstall:
        if SERVER_ENTRY_NAME not in data:
            return False, None, f"Hook entry '{SERVER_ENTRY_NAME}' not present in {hooks_path}", None
        data.pop(SERVER_ENTRY_NAME, None)
        bak, note = _save_json_object(hooks_path, data, dry_run=opts.dry_run)
        return True, bak, f"Removed hook '{SERVER_ENTRY_NAME}' from {hooks_path}", note

    desired = {
        "PreInvocation": [
            {
                "type": "command",
                "command": hook_command,
                "timeout": _HOOK_TIMEOUT_SEC,
            }
        ]
    }
    if data.get(SERVER_ENTRY_NAME) == desired:
        return False, None, f"Hook entry '{SERVER_ENTRY_NAME}' already up to date in {hooks_path}", None

    data[SERVER_ENTRY_NAME] = desired
    bak, note = _save_json_object(hooks_path, data, dry_run=opts.dry_run)
    return True, bak, f"Configured PreInvocation hook '{SERVER_ENTRY_NAME}' in {hooks_path}", note


def _update_antigravity_cli_permissions(
    settings_path: Path,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, str, str | None]:
    """Ensure ``mcp(local-artifacts/*)`` is allowed in Antigravity CLI ``settings.json``."""
    data = _load_json_object(settings_path)

    perms_raw = data.get("permissions")
    if perms_raw is None:
        perms: dict[str, Any] = {}
    elif isinstance(perms_raw, dict):
        perms = dict(perms_raw)
    else:
        raise ValueError(f"Expected 'permissions' object in {settings_path}")

    allow_raw = perms.get("allow")
    if allow_raw is None:
        allow_list: list[Any] = []
    elif isinstance(allow_raw, list):
        allow_list = list(allow_raw)
    else:
        raise ValueError(f"Expected 'permissions.allow' array in {settings_path}")

    if opts.uninstall:
        if ANTIGRAVITY_MCP_ALLOW_RULE not in allow_list:
            return False, None, f"Permission '{ANTIGRAVITY_MCP_ALLOW_RULE}' not present in {settings_path}", None
        perms["allow"] = [rule for rule in allow_list if rule != ANTIGRAVITY_MCP_ALLOW_RULE]
        data["permissions"] = perms
        bak, note = _save_json_object(settings_path, data, dry_run=opts.dry_run)
        return True, bak, f"Removed '{ANTIGRAVITY_MCP_ALLOW_RULE}' from {settings_path}", note

    if ANTIGRAVITY_MCP_ALLOW_RULE in allow_list:
        return False, None, f"Permission '{ANTIGRAVITY_MCP_ALLOW_RULE}' already present in {settings_path}", None

    allow_list.append(ANTIGRAVITY_MCP_ALLOW_RULE)
    perms["allow"] = allow_list
    data["permissions"] = perms
    bak, note = _save_json_object(settings_path, data, dry_run=opts.dry_run)
    return True, bak, f"Added '{ANTIGRAVITY_MCP_ALLOW_RULE}' to {settings_path}", note


def _update_codex_hooks_config(
    hooks_path: Path,
    hook_command: str,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Codex ``hooks.json`` with a ``UserPromptSubmit`` hook preserving unrelated hooks."""
    data = _load_json_object(hooks_path)

    hooks_raw = data.get("hooks")
    if hooks_raw is None:
        hooks_map: dict[str, Any] = {}
    elif isinstance(hooks_raw, dict):
        hooks_map = dict(hooks_raw)
    else:
        raise ValueError(f"Expected 'hooks' object in {hooks_path}")

    ups_raw = hooks_map.get("UserPromptSubmit")
    if ups_raw is None:
        ups_groups: list[Any] = []
    elif isinstance(ups_raw, list):
        ups_groups = list(ups_raw)
    else:
        raise ValueError(f"Expected 'hooks.UserPromptSubmit' array in {hooks_path}")

    if opts.uninstall:
        removed_any, new_groups = _remove_codex_managed_hooks(ups_groups)
        if not removed_any:
            return False, None, f"Hook entry '{SERVER_ENTRY_NAME}' not present in {hooks_path}", None
        if new_groups:
            hooks_map["UserPromptSubmit"] = new_groups
        else:
            hooks_map.pop("UserPromptSubmit", None)
        data["hooks"] = hooks_map
        bak, note = _save_json_object(hooks_path, data, dry_run=opts.dry_run)
        return True, bak, f"Removed UserPromptSubmit hook from {hooks_path}", note

    desired_entry = {
        "type": "command",
        "command": hook_command,
        "timeout": _HOOK_TIMEOUT_SEC,
        "statusMessage": _CODEX_HOOK_STATUS_MESSAGE,
    }
    changed, new_groups = _upsert_codex_managed_hook(ups_groups, desired_entry)
    if not changed:
        return (
            False,
            None,
            f"UserPromptSubmit hook '{SERVER_ENTRY_NAME}' already up to date in {hooks_path}",
            None,
        )

    hooks_map["UserPromptSubmit"] = new_groups
    data["hooks"] = hooks_map
    bak, note = _save_json_object(hooks_path, data, dry_run=opts.dry_run)
    return True, bak, f"Configured UserPromptSubmit hook '{SERVER_ENTRY_NAME}' in {hooks_path}", note


def _patch_hermes_yaml(existing_text: str, mcp_command: str, *, uninstall: bool) -> tuple[str, bool]:
    """Backwards-compatible wrapper around :func:`patch_hermes_yaml`."""
    return patch_hermes_yaml(
        existing_text,
        mcp_command,
        server_entry_name=SERVER_ENTRY_NAME,
        uninstall=uninstall,
    )


def _update_yaml_hermes_config(
    config_path: Path,
    mcp_command: str,
    hook_command: str,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, list[str], str | None]:
    """Update both ``mcp_servers`` and ``hooks.pre_llm_call`` in Hermes ``config.yaml`` atomically."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    after_mcp, mcp_changed = _patch_hermes_yaml(existing_text, mcp_command, uninstall=opts.uninstall)
    final_text, hook_changed = patch_hermes_hooks_yaml(
        after_mcp,
        hook_command,
        event_name="pre_llm_call",
        timeout=_HOOK_TIMEOUT_SEC,
        uninstall=opts.uninstall,
    )
    verb = "not present in" if opts.uninstall else "already up to date in"
    action = "Removed" if opts.uninstall else "Configured"
    msgs = [
        f"{action} '{SERVER_ENTRY_NAME}' in {config_path}"
        if mcp_changed
        else f"MCP entry '{SERVER_ENTRY_NAME}' {verb} {config_path}",
        f"{action} hook 'pre_llm_call' ({SERVER_ENTRY_NAME}) in {config_path}"
        if hook_changed
        else f"Hook 'pre_llm_call' ({SERVER_ENTRY_NAME}) {verb} {config_path}",
    ]
    if not (mcp_changed or hook_changed):
        return False, None, msgs, None
    bak, note = _backup_and_write_text(config_path, final_text, dry_run=opts.dry_run)
    return True, bak, msgs, note


def _update_json_mcp_config(
    config_path: Path,
    mcp_command: str,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Antigravity ``mcp_config.json`` preserving all unrelated entries."""
    data = _load_json_object(config_path)
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' object in {config_path}")

    changed, updated_servers = _mutate_server_entry(servers, mcp_command, uninstall=opts.uninstall)
    if not changed:
        verb = "not present in" if opts.uninstall else "already up to date in"
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' {verb} {config_path}", None

    data["mcpServers"] = updated_servers
    bak, note = _save_json_object(config_path, data, dry_run=opts.dry_run)
    action_msg = (
        f"Removed '{SERVER_ENTRY_NAME}' from {config_path}"
        if opts.uninstall
        else f"Configured '{SERVER_ENTRY_NAME}' in {config_path}"
    )
    return True, bak, action_msg, note


def _update_toml_mcp_config(
    config_path: Path,
    mcp_command: str,
    opts: ConfigOpOptions,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Codex ``config.toml`` preserving all unrelated tables and keys."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    data: dict[str, Any] = tomllib.loads(existing_text) if existing_text.strip() else {}

    servers = data.get("mcp_servers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Expected [mcp_servers] table in {config_path}")

    changed, updated_servers = _mutate_server_entry(servers, mcp_command, uninstall=opts.uninstall)
    if not changed:
        verb = "not present in" if opts.uninstall else "already up to date in"
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' {verb} {config_path}", None

    comment_note = (
        "Note: TOML comments in config.toml are stripped by tomli_w (original saved to .bak)."
        if "#" in existing_text
        else None
    )
    data = dict(data)
    if opts.uninstall and not updated_servers:
        data.pop("mcp_servers", None)
    else:
        data["mcp_servers"] = updated_servers
    new_text = tomli_w.dumps(data) if data else ""
    bak, symlink_note = _backup_and_write_text(config_path, new_text, dry_run=opts.dry_run)
    action_msg = (
        f"Removed '{SERVER_ENTRY_NAME}' from {config_path}"
        if opts.uninstall
        else f"Configured '{SERVER_ENTRY_NAME}' in {config_path}"
    )
    return (
        True,
        bak,
        action_msg,
        _join_warnings(symlink_note, comment_note),
    )


def _resolve_antigravity_cli_dir(
    antigravity_home: Path,
    *,
    explicit_cli_home: Path | str | None = None,
) -> Path | None:
    if explicit_cli_home:
        candidate = Path(explicit_cli_home)
        return candidate if candidate.is_dir() else None
    if antigravity_home.name == "config" and antigravity_home.parent.name == ".gemini":
        sibling = antigravity_home.parent / "antigravity-cli"
        return sibling if sibling.is_dir() else None
    return None
