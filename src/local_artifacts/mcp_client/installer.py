"""Cross-platform idempotent MCP + Skill installer for Antigravity, Hermes, and Codex."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tomllib
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

import tomli_w

from local_artifacts import __version__
from local_artifacts.mcp_client.fs_utils import atomic_write_bytes
from local_artifacts.mcp_client.yaml_patcher import (
    patch_hermes_hooks_yaml,
    patch_hermes_yaml,
    yaml_quote,
)

SUPPORTED_HARNESSES = ("antigravity", "hermes", "codex")
SERVER_ENTRY_NAME = "local-artifacts"
SKILL_DIR_NAME = "local-artifacts"
MANIFEST_FILENAME = ".installed-manifest.json"
ANTIGRAVITY_MCP_ALLOW_RULE = "mcp(local-artifacts/*)"
_HOOK_MARKERS = ("local-artifacts-hook", "local_artifacts.hook_runner")
_CODEX_HOOK_STATUS_MESSAGE = "Checking local-artifacts inbox"
_HOOK_TIMEOUT_SEC = 5

# Backwards-compatible alias for any callers importing _yaml_quote from installer.
_yaml_quote = yaml_quote


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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


def _join_warnings(*notes: str | None) -> str | None:
    items = [note for note in notes if note]
    return " ".join(items) if items else None


def resolve_mcp_executable(override: str | Path | None = None) -> str:
    """Resolve the absolute path to ``local-artifacts-mcp`` without shell wrappers."""
    if override is not None:
        return str(Path(override))

    exe_name = "local-artifacts-mcp.exe" if os.name == "nt" else "local-artifacts-mcp"
    venv_candidate = Path(sys.executable).resolve().parent / exe_name
    if venv_candidate.is_file():
        return str(venv_candidate)

    # Also check non-.exe sibling in case of cross-env venv shims.
    alt_candidate = Path(sys.executable).resolve().parent / "local-artifacts-mcp"
    if alt_candidate.is_file():
        return str(alt_candidate)

    found = shutil.which("local-artifacts-mcp")
    if found:
        return str(Path(found).resolve())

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

    exe_name = "local-artifacts-hook.exe" if os.name == "nt" else "local-artifacts-hook"
    venv_candidate = Path(sys.executable).resolve().parent / exe_name
    if venv_candidate.is_file():
        return f"{_quote_cmd_path(str(venv_candidate))} {harness}"

    alt_candidate = Path(sys.executable).resolve().parent / "local-artifacts-hook"
    if alt_candidate.is_file():
        return f"{_quote_cmd_path(str(alt_candidate))} {harness}"

    found = shutil.which("local-artifacts-hook")
    if found:
        return f"{_quote_cmd_path(str(Path(found).resolve()))} {harness}"

    return f"{_quote_cmd_path(str(Path(sys.executable).resolve()))} -m local_artifacts.hook_runner {harness}"


def _is_managed_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("statusMessage") == _CODEX_HOOK_STATUS_MESSAGE:
        return True
    cmd = entry.get("command")
    if not isinstance(cmd, str):
        return False
    return any(marker in cmd for marker in _HOOK_MARKERS)


def _update_antigravity_hooks_config(
    hooks_path: Path,
    hook_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Antigravity ``hooks.json`` preserving all unrelated hooks."""
    existing_text = hooks_path.read_text(encoding="utf-8") if hooks_path.is_file() else ""
    data: dict[str, Any] = {}
    if existing_text.strip():
        parsed = json.loads(existing_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object in {hooks_path}")
        data = parsed

    if uninstall:
        if SERVER_ENTRY_NAME not in data:
            return False, None, f"Hook entry '{SERVER_ENTRY_NAME}' not present in {hooks_path}", None
        data = dict(data)
        data.pop(SERVER_ENTRY_NAME, None)
        new_text = json.dumps(data, indent=2) + "\n"
        bak, note = _backup_and_write_text(hooks_path, new_text, dry_run=dry_run)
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

    data = dict(data)
    data[SERVER_ENTRY_NAME] = desired
    new_text = json.dumps(data, indent=2) + "\n"
    bak, note = _backup_and_write_text(hooks_path, new_text, dry_run=dry_run)
    return True, bak, f"Configured PreInvocation hook '{SERVER_ENTRY_NAME}' in {hooks_path}", note


def _update_antigravity_cli_permissions(
    settings_path: Path,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str, str | None]:
    """Ensure ``mcp(local-artifacts/*)`` is allowed in Antigravity CLI ``settings.json``."""
    existing_text = settings_path.read_text(encoding="utf-8") if settings_path.is_file() else ""
    data: dict[str, Any] = {}
    if existing_text.strip():
        parsed = json.loads(existing_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object in {settings_path}")
        data = parsed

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

    if uninstall:
        if ANTIGRAVITY_MCP_ALLOW_RULE not in allow_list:
            return False, None, f"Permission '{ANTIGRAVITY_MCP_ALLOW_RULE}' not present in {settings_path}", None
        allow_list = [rule for rule in allow_list if rule != ANTIGRAVITY_MCP_ALLOW_RULE]
        perms["allow"] = allow_list
        data = dict(data)
        data["permissions"] = perms
        new_text = json.dumps(data, indent=2) + "\n"
        bak, note = _backup_and_write_text(settings_path, new_text, dry_run=dry_run)
        return True, bak, f"Removed '{ANTIGRAVITY_MCP_ALLOW_RULE}' from {settings_path}", note

    if ANTIGRAVITY_MCP_ALLOW_RULE in allow_list:
        return False, None, f"Permission '{ANTIGRAVITY_MCP_ALLOW_RULE}' already present in {settings_path}", None

    allow_list.append(ANTIGRAVITY_MCP_ALLOW_RULE)
    perms["allow"] = allow_list
    data = dict(data)
    data["permissions"] = perms
    new_text = json.dumps(data, indent=2) + "\n"
    bak, note = _backup_and_write_text(settings_path, new_text, dry_run=dry_run)
    return True, bak, f"Added '{ANTIGRAVITY_MCP_ALLOW_RULE}' to {settings_path}", note


def _update_codex_hooks_config(
    hooks_path: Path,
    hook_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Codex ``hooks.json`` with a ``UserPromptSubmit`` hook preserving unrelated hooks."""
    existing_text = hooks_path.read_text(encoding="utf-8") if hooks_path.is_file() else ""
    data: dict[str, Any] = {}
    if existing_text.strip():
        parsed = json.loads(existing_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object in {hooks_path}")
        data = parsed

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

    desired_entry = {
        "type": "command",
        "command": hook_command,
        "timeout": _HOOK_TIMEOUT_SEC,
        "statusMessage": _CODEX_HOOK_STATUS_MESSAGE,
    }

    if uninstall:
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
        if not removed_any:
            return False, None, f"Hook entry '{SERVER_ENTRY_NAME}' not present in {hooks_path}", None
        if new_groups:
            hooks_map["UserPromptSubmit"] = new_groups
        else:
            hooks_map.pop("UserPromptSubmit", None)
        data = dict(data)
        data["hooks"] = hooks_map
        new_text = json.dumps(data, indent=2) + "\n"
        bak, note = _backup_and_write_text(hooks_path, new_text, dry_run=dry_run)
        return True, bak, f"Removed UserPromptSubmit hook from {hooks_path}", note

    # Check if already present and identical
    for group in ups_groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            for entry in group["hooks"]:
                if _is_managed_hook_entry(entry) and entry == desired_entry:
                    return (
                        False,
                        None,
                        f"UserPromptSubmit hook '{SERVER_ENTRY_NAME}' already up to date in {hooks_path}",
                        None,
                    )

    # Replace in place if a managed entry exists, otherwise append a new group.
    replaced = False
    new_groups = []
    for group in ups_groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            new_entries = []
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

    hooks_map["UserPromptSubmit"] = new_groups
    data = dict(data)
    data["hooks"] = hooks_map
    new_text = json.dumps(data, indent=2) + "\n"
    bak, note = _backup_and_write_text(hooks_path, new_text, dry_run=dry_run)
    return True, bak, f"Configured UserPromptSubmit hook '{SERVER_ENTRY_NAME}' in {hooks_path}", note


def _update_yaml_hermes_config(
    config_path: Path,
    mcp_command: str,
    hook_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, list[str], str | None]:
    """Update both ``mcp_servers`` and ``hooks.pre_llm_call`` in Hermes ``config.yaml`` atomically.

    Saves a single ``.bak`` of the original file before applying both patches so the backup
    is never overwritten by an intermediate write.
    """
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    after_mcp, mcp_changed = _patch_hermes_yaml(existing_text, mcp_command, uninstall=uninstall)
    final_text, hook_changed = patch_hermes_hooks_yaml(
        after_mcp,
        hook_command,
        event_name="pre_llm_call",
        timeout=_HOOK_TIMEOUT_SEC,
        uninstall=uninstall,
    )
    verb = "not present in" if uninstall else "already up to date in"
    action = "Removed" if uninstall else "Configured"
    msgs = [
        f"{action} '{SERVER_ENTRY_NAME}' in {config_path}"
        if mcp_changed
        else f"MCP entry '{SERVER_ENTRY_NAME}' {verb} {config_path}",
        f"{action} hook 'pre_llm_call' ({SERVER_ENTRY_NAME}) in {config_path}"
        if hook_changed
        else f"Hook 'pre_llm_call' ({SERVER_ENTRY_NAME}) {verb} {config_path}",
    ]
    any_changed = mcp_changed or hook_changed
    if not any_changed:
        return False, None, msgs, None
    bak, note = _backup_and_write_text(config_path, final_text, dry_run=dry_run)
    return True, bak, msgs, note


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


def _load_skill_bundle(harness: str) -> dict[str, bytes]:
    """Load packaged skill files for ``harness`` via ``importlib.resources``."""
    base = resources.files("local_artifacts.resources.skills")
    skill_md = base.joinpath(harness, SKILL_DIR_NAME, "SKILL.md").read_bytes()
    authoring_ref = base.joinpath("common", "authoring-reference.md").read_bytes()
    return {
        "SKILL.md": skill_md,
        "authoring-reference.md": authoring_ref,
    }


def _read_manifest_files(skill_dir: Path) -> dict[str, str] | None:
    manifest_path = skill_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
        return {str(k): str(v) for k, v in raw["files"].items()}
    return None


def _is_safe_manifest_filename(rel_name: str) -> bool:
    """Allow only plain basenames inside ``skill_dir`` (no traversal or separators)."""
    if not rel_name or rel_name in {".", ".."}:
        return False
    p = Path(rel_name)
    return not p.is_absolute() and len(p.parts) == 1 and "/" not in rel_name and "\\" not in rel_name


def _find_modified_skill_files(skill_dir: Path, bundle: dict[str, bytes]) -> list[str]:
    """Return list of installed files that appear user-modified compared to manifest."""
    if not skill_dir.exists():
        return []
    manifest_path = skill_dir / MANIFEST_FILENAME
    manifest_hashes: dict[str, str] = {}
    if manifest_path.is_file():
        try:
            loaded = _read_manifest_files(skill_dir)
            if loaded is None:
                return sorted(bundle.keys())
            manifest_hashes = loaded
        except (ValueError, OSError):
            return sorted(bundle.keys())
    else:
        # Existing skill files with no manifest may be user-authored; only flag if content differs.
        modified: list[str] = []
        for rel_name, expected_bytes in bundle.items():
            dest = skill_dir / rel_name
            if dest.is_file() and dest.read_bytes() != expected_bytes:
                modified.append(rel_name)
        return modified

    modified = []
    for rel_name, expected_bytes in bundle.items():
        dest = skill_dir / rel_name
        if not dest.is_file():
            continue
        current_hash = _sha256_bytes(dest.read_bytes())
        expected_recorded = manifest_hashes.get(rel_name)
        if expected_recorded is None:
            # File exists on disk without a recorded hash -> treat as user-modified unless identical.
            if current_hash != _sha256_bytes(expected_bytes):
                modified.append(rel_name)
        elif current_hash != expected_recorded:
            modified.append(rel_name)
    return modified


def _update_json_mcp_config(
    config_path: Path,
    mcp_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Antigravity ``mcp_config.json`` preserving all unrelated entries."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    data: dict[str, Any] = {}
    if existing_text.strip():
        parsed = json.loads(existing_text)
        if not isinstance(parsed, dict):
            raise ValueError(f"Expected JSON object in {config_path}")
        data = parsed

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Expected 'mcpServers' object in {config_path}")

    if uninstall:
        if SERVER_ENTRY_NAME not in servers:
            return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' not present in {config_path}", None
        servers = dict(servers)
        servers.pop(SERVER_ENTRY_NAME, None)
        data = dict(data)
        data["mcpServers"] = servers
        new_text = json.dumps(data, indent=2) + "\n"
        bak, note = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
        return True, bak, f"Removed '{SERVER_ENTRY_NAME}' from {config_path}", note

    desired = {"command": mcp_command, "args": []}
    if servers.get(SERVER_ENTRY_NAME) == desired:
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' already up to date in {config_path}", None

    servers = dict(servers)
    servers[SERVER_ENTRY_NAME] = desired
    data = dict(data)
    data["mcpServers"] = servers
    new_text = json.dumps(data, indent=2) + "\n"
    bak, note = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
    return True, bak, f"Configured '{SERVER_ENTRY_NAME}' in {config_path}", note


def _update_toml_mcp_config(
    config_path: Path,
    mcp_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str, str | None]:
    """Update Codex ``config.toml`` preserving all unrelated tables and keys."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    data: dict[str, Any] = tomllib.loads(existing_text) if existing_text.strip() else {}

    servers = data.get("mcp_servers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Expected [mcp_servers] table in {config_path}")

    comment_note = (
        "Note: TOML comments in config.toml are stripped by tomli_w (original saved to .bak)."
        if "#" in existing_text
        else None
    )

    if uninstall:
        if SERVER_ENTRY_NAME not in servers:
            return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' not present in {config_path}", None
        servers = dict(servers)
        servers.pop(SERVER_ENTRY_NAME, None)
        data = dict(data)
        if servers:
            data["mcp_servers"] = servers
        else:
            data.pop("mcp_servers", None)
        new_text = tomli_w.dumps(data) if data else ""
        bak, symlink_note = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
        return (
            True,
            bak,
            f"Removed '{SERVER_ENTRY_NAME}' from {config_path}",
            _join_warnings(symlink_note, comment_note),
        )

    desired = {"command": mcp_command, "args": []}
    if servers.get(SERVER_ENTRY_NAME) == desired:
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' already up to date in {config_path}", None

    servers = dict(servers)
    servers[SERVER_ENTRY_NAME] = desired
    data = dict(data)
    data["mcp_servers"] = servers
    new_text = tomli_w.dumps(data)
    bak, symlink_note = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
    return (
        True,
        bak,
        f"Configured '{SERVER_ENTRY_NAME}' in {config_path}",
        _join_warnings(symlink_note, comment_note),
    )


def _patch_hermes_yaml(existing_text: str, mcp_command: str, *, uninstall: bool) -> tuple[str, bool]:
    """Backwards-compatible wrapper around :func:`patch_hermes_yaml`."""
    return patch_hermes_yaml(
        existing_text,
        mcp_command,
        server_entry_name=SERVER_ENTRY_NAME,
        uninstall=uninstall,
    )


def _install_or_remove_skill(
    harness: str,
    skill_dir: Path,
    *,
    uninstall: bool,
    dry_run: bool,
    force: bool,
) -> tuple[bool, list[str], str | None]:
    """Install or uninstall packaged skills, guarding against clobbering user edits.

    On uninstall, removes only manifest-tracked files (never blindly calling
    ``shutil.rmtree`` on untracked user files) and removes ``skill_dir`` only if empty.
    Returns ``(skipped, actions, warning)``.
    """
    actions: list[str] = []
    if uninstall:
        if not skill_dir.exists():
            actions.append(f"Skill directory not present: {skill_dir}")
            return False, actions, None
        bundle = _load_skill_bundle(harness)
        if not force:
            modified = _find_modified_skill_files(skill_dir, bundle)
            if modified:
                msg = (
                    f"Refusing to delete user-modified skill file(s) in {skill_dir}: "
                    f"{', '.join(modified)}. Re-run with --force to remove."
                )
                return True, actions, msg

        tracked_names: set[str] = set(bundle.keys())
        try:
            manifest_files = _read_manifest_files(skill_dir)
            if manifest_files is not None:
                tracked_names = {n for n in manifest_files if _is_safe_manifest_filename(n)}
        except (ValueError, OSError):
            pass
        tracked_names.add(MANIFEST_FILENAME)

        for rel_name in sorted(tracked_names):
            dest = skill_dir / rel_name
            if dest.is_file() or dest.is_symlink():
                actions.append(f"Remove tracked skill file: {dest}")
                if not dry_run:
                    dest.unlink(missing_ok=True)

        remaining: list[str] = []
        if skill_dir.is_dir():
            for child in skill_dir.iterdir():
                if dry_run and child.name in tracked_names:
                    continue
                remaining.append(child.name)

        warning: str | None = None
        if not remaining:
            actions.append(f"Remove empty skill directory: {skill_dir}")
            if not dry_run:
                try:
                    skill_dir.rmdir()
                except OSError:
                    warning = f"Could not remove skill directory {skill_dir}; it is not empty."
        else:
            remaining_list = ", ".join(sorted(remaining))
            actions.append(f"Kept non-empty skill directory {skill_dir} (untracked: {remaining_list})")
            warning = f"Preserved untracked file(s) in {skill_dir}: {remaining_list}."
        return False, actions, warning

    bundle = _load_skill_bundle(harness)
    if not force:
        modified = _find_modified_skill_files(skill_dir, bundle)
        if modified:
            msg = (
                f"Refusing to overwrite user-modified skill file(s) in {skill_dir}: "
                f"{', '.join(modified)}. Re-run with --force to overwrite."
            )
            return True, actions, msg

    manifest_data = {
        "version": __version__,
        "harness": harness,
        "files": {name: _sha256_bytes(content) for name, content in sorted(bundle.items())},
    }
    manifest_bytes = (json.dumps(manifest_data, indent=2) + "\n").encode("utf-8")

    needs_write = False
    for name, content in bundle.items():
        dest = skill_dir / name
        if not dest.is_file() or dest.read_bytes() != content:
            needs_write = True
            actions.append(f"Write skill file: {dest}")
    manifest_path = skill_dir / MANIFEST_FILENAME
    if not manifest_path.is_file() or manifest_path.read_bytes() != manifest_bytes:
        needs_write = True
        actions.append(f"Write manifest: {manifest_path}")

    if not needs_write:
        actions.append(f"Skill files already up to date in {skill_dir}")
        return False, actions, None

    if not dry_run:
        skill_dir.mkdir(parents=True, exist_ok=True)
        for name, content in bundle.items():
            atomic_write_bytes(skill_dir / name, content)
        atomic_write_bytes(manifest_path, manifest_bytes)
    return False, actions, None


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

    resolved_exe = ""
    if not uninstall:
        resolved_exe = resolve_mcp_executable(mcp_command)

    results: dict[str, dict[str, Any]] = {}
    for name in selected:
        home = resolve_harness_home(name, overrides=harness_homes, env=env)
        skill_dir = home / "skills" / SKILL_DIR_NAME
        actions: list[str] = []
        notes: list[str | None] = []
        resolved_hook_cmd = resolve_hook_command(name, hook_command) if not uninstall else ""
        hooks_path: Path | None = None
        perm_path: Path | None = None

        if name == "antigravity":
            config_path = home / "mcp_config.json"
            changed, bak_path, msg, cfg_note = _update_json_mcp_config(
                config_path, resolved_exe, uninstall=uninstall, dry_run=dry_run
            )
            actions.append(msg)
            if changed and bak_path is not None:
                actions.append(f"Backup existing config to {bak_path}")
            notes.append(cfg_note)

            hooks_path = home / "hooks.json"
            h_changed, h_bak, h_msg, h_note = _update_antigravity_hooks_config(
                hooks_path, resolved_hook_cmd, uninstall=uninstall, dry_run=dry_run
            )
            actions.append(h_msg)
            if h_changed and h_bak is not None:
                actions.append(f"Backup existing hooks to {h_bak}")
            notes.append(h_note)
            changed = changed or h_changed

            cli_dir = _resolve_antigravity_cli_dir(home, explicit_cli_home=antigravity_cli_home)
            if cli_dir is not None:
                perm_path = cli_dir / "settings.json"
                p_changed, p_bak, p_msg, p_note = _update_antigravity_cli_permissions(
                    perm_path, uninstall=uninstall, dry_run=dry_run
                )
                actions.append(p_msg)
                if p_changed and p_bak is not None:
                    actions.append(f"Backup existing CLI settings to {p_bak}")
                notes.append(p_note)
                changed = changed or p_changed
        elif name == "hermes":
            config_path = home / "config.yaml"
            hooks_path = config_path
            changed, bak_path, msgs, cfg_note = _update_yaml_hermes_config(
                config_path,
                resolved_exe,
                resolved_hook_cmd,
                uninstall=uninstall,
                dry_run=dry_run,
            )
            actions.extend(msgs)
            if changed and bak_path is not None:
                actions.append(f"Backup existing config to {bak_path}")
            notes.append(cfg_note)
            if not uninstall:
                actions.append(
                    "Note: Hermes shell hooks prompt once for consent on first interactive launch "
                    "(inspect with `hermes hooks list`)."
                )
        else:
            config_path = home / "config.toml"
            changed, bak_path, msg, cfg_note = _update_toml_mcp_config(
                config_path, resolved_exe, uninstall=uninstall, dry_run=dry_run
            )
            actions.append(msg)
            if changed and bak_path is not None:
                actions.append(f"Backup existing config to {bak_path}")
            notes.append(cfg_note)

            hooks_path = home / "hooks.json"
            h_changed, h_bak, h_msg, h_note = _update_codex_hooks_config(
                hooks_path, resolved_hook_cmd, uninstall=uninstall, dry_run=dry_run
            )
            actions.append(h_msg)
            if h_changed and h_bak is not None:
                actions.append(f"Backup existing hooks to {h_bak}")
            notes.append(h_note)
            changed = changed or h_changed

        skipped, skill_actions, skill_warning = _install_or_remove_skill(
            name,
            skill_dir,
            uninstall=uninstall,
            dry_run=dry_run,
            force=force,
        )
        actions.extend(skill_actions)
        notes.append(skill_warning)

        results[name] = {
            "ok": not skipped,
            "dry_run": dry_run,
            "uninstall": uninstall,
            "mcp_command": resolved_exe,
            "hook_command": resolved_hook_cmd,
            "config_path": str(config_path),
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
