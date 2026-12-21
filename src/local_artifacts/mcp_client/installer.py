"""Cross-platform idempotent MCP + Skill installer for Antigravity, Hermes, and Codex."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import tomllib
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

import tomli_w

from local_artifacts import __version__

SUPPORTED_HARNESSES = ("antigravity", "hermes", "codex")
SERVER_ENTRY_NAME = "local-artifacts"
SKILL_DIR_NAME = "local-artifacts"
MANIFEST_FILENAME = ".installed-manifest.json"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if mode is not None and os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _backup_and_write_text(path: Path, content: str, *, dry_run: bool = False) -> Path | None:
    """Write text atomically, saving a ``.bak`` backup first when modifying an existing file."""
    backup_path = path.with_name(f"{path.name}.bak") if path.is_file() else None
    if dry_run:
        return backup_path
    if backup_path is not None:
        _atomic_write_bytes(backup_path, path.read_bytes())
    _atomic_write_bytes(path, content.encode("utf-8"))
    return backup_path


def resolve_mcp_executable(override: str | Path | None = None) -> str:
    """Resolve the absolute path to ``local-artifacts-mcp`` without shell wrappers."""
    if override is not None:
        p = Path(override)
        return str(p)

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


def _load_skill_bundle(harness: str) -> dict[str, bytes]:
    """Load packaged skill files for ``harness`` via ``importlib.resources``."""
    base = resources.files("local_artifacts.resources.skills")
    skill_md = base.joinpath(harness, SKILL_DIR_NAME, "SKILL.md").read_bytes()
    authoring_ref = base.joinpath("common", "authoring-reference.md").read_bytes()
    return {
        "SKILL.md": skill_md,
        "authoring-reference.md": authoring_ref,
    }


def _find_modified_skill_files(skill_dir: Path, bundle: dict[str, bytes]) -> list[str]:
    """Return list of installed files that appear user-modified compared to manifest."""
    if not skill_dir.exists():
        return []
    manifest_path = skill_dir / MANIFEST_FILENAME
    manifest_hashes: dict[str, str] = {}
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
                manifest_hashes = {str(k): str(v) for k, v in raw["files"].items()}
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
    for rel_name in bundle:
        dest = skill_dir / rel_name
        if not dest.is_file():
            continue
        current_hash = _sha256_bytes(dest.read_bytes())
        expected_recorded = manifest_hashes.get(rel_name)
        if expected_recorded is None:
            # File exists on disk without a recorded hash -> treat as user-modified unless identical.
            if current_hash != _sha256_bytes(bundle[rel_name]):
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
) -> tuple[bool, Path | None, str]:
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
            return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' not present in {config_path}"
        servers = dict(servers)
        servers.pop(SERVER_ENTRY_NAME, None)
        data = dict(data)
        data["mcpServers"] = servers
        new_text = json.dumps(data, indent=2) + "\n"
        bak = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
        return True, bak, f"Removed '{SERVER_ENTRY_NAME}' from {config_path}"

    desired = {"command": mcp_command, "args": []}
    if servers.get(SERVER_ENTRY_NAME) == desired:
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' already up to date in {config_path}"

    servers = dict(servers)
    servers[SERVER_ENTRY_NAME] = desired
    data = dict(data)
    data["mcpServers"] = servers
    new_text = json.dumps(data, indent=2) + "\n"
    bak = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
    return True, bak, f"Configured '{SERVER_ENTRY_NAME}' in {config_path}"


def _update_toml_mcp_config(
    config_path: Path,
    mcp_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str]:
    """Update Codex ``config.toml`` preserving all unrelated tables and keys."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    data: dict[str, Any] = tomllib.loads(existing_text) if existing_text.strip() else {}

    servers = data.get("mcp_servers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Expected [mcp_servers] table in {config_path}")

    if uninstall:
        if SERVER_ENTRY_NAME not in servers:
            return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' not present in {config_path}"
        servers = dict(servers)
        servers.pop(SERVER_ENTRY_NAME, None)
        data = dict(data)
        if servers:
            data["mcp_servers"] = servers
        else:
            data.pop("mcp_servers", None)
        new_text = tomli_w.dumps(data) if data else ""
        bak = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
        return True, bak, f"Removed '{SERVER_ENTRY_NAME}' from {config_path}"

    desired = {"command": mcp_command, "args": []}
    if servers.get(SERVER_ENTRY_NAME) == desired:
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' already up to date in {config_path}"

    servers = dict(servers)
    servers[SERVER_ENTRY_NAME] = desired
    data = dict(data)
    data["mcp_servers"] = servers
    new_text = tomli_w.dumps(data)
    bak = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
    return True, bak, f"Configured '{SERVER_ENTRY_NAME}' in {config_path}"


def _yaml_quote(value: str) -> str:
    """Emit a safe YAML double-quoted scalar using JSON string escaping."""
    return json.dumps(value, ensure_ascii=False)


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _parse_yaml_entry_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    m = re.match(r'^["\']?([A-Za-z0-9._-]+)["\']?\s*:', stripped)
    return m.group(1) if m else None


def _patch_hermes_yaml(existing_text: str, mcp_command: str, *, uninstall: bool) -> tuple[str, bool]:
    """Safely add, update, or remove ``mcp_servers.local-artifacts`` in YAML text.

    Preserves all comments, formatting, and unrelated keys/entries without
    requiring an external YAML dependency.
    """
    lines = existing_text.splitlines(keepends=True)
    newline = "\n"
    if lines and lines[0].endswith("\r\n"):
        newline = "\r\n"

    # Find top-level `mcp_servers:` line.
    section_start: int | None = None
    for idx, line in enumerate(lines):
        if _leading_spaces(line) == 0 and re.match(r"^mcp_servers\s*:", line):
            section_start = idx
            break

    def _entry_lines(indent: str) -> list[str]:
        child = indent + "  "
        return [
            f"{indent}{SERVER_ENTRY_NAME}:{newline}",
            f"{child}command: {_yaml_quote(mcp_command)}{newline}",
            f"{child}args: []{newline}",
        ]

    if section_start is None:
        if uninstall:
            return existing_text, False
        result = list(lines)
        if result and not result[-1].endswith(("\n", "\r\n")):
            result[-1] = result[-1] + newline
        if result and result[-1].strip():
            result.append(newline)
        result.append(f"mcp_servers:{newline}")
        result.extend(_entry_lines("  "))
        return "".join(result), True

    # Find end of the top-level `mcp_servers` block (next non-comment line at indent 0).
    section_end = len(lines)
    for idx in range(section_start + 1, len(lines)):
        line = lines[idx]
        if not _is_blank_or_comment(line) and _leading_spaces(line) == 0:
            section_end = idx
            break

    header_line = lines[section_start]
    inline_rest = header_line.split(":", 1)[1].split("#", 1)[0].strip()

    # Handle inline empty mapping (`mcp_servers: {}`, `mcp_servers: null`, `mcp_servers: ~`).
    if inline_rest in {"{}", "null", "~"}:
        if uninstall:
            return existing_text, False
        updated = (
            lines[:section_start]
            + [f"mcp_servers:{newline}"]
            + _entry_lines("  ")
            + lines[section_end:]
        )
        return "".join(updated), True

    if inline_rest:
        raise ValueError(
            "Unsupported inline YAML value for 'mcp_servers'. Convert it to a block mapping first."
        )

    # Determine child indentation used inside `mcp_servers:`.
    child_indent_len = 2
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        if not _is_blank_or_comment(line):
            child_indent_len = max(1, _leading_spaces(line))
            break
    child_indent = " " * child_indent_len

    # Locate existing `local-artifacts:` entry within `mcp_servers:`.
    entry_start: int | None = None
    entry_end: int | None = None
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        if not _is_blank_or_comment(line) and _leading_spaces(line) == child_indent_len:
            if _parse_yaml_entry_key(line) == SERVER_ENTRY_NAME:
                entry_start = idx
                entry_end = section_end
                for j in range(idx + 1, section_end):
                    sub = lines[j]
                    if not _is_blank_or_comment(sub) and _leading_spaces(sub) <= child_indent_len:
                        entry_end = j
                        break
                break

    # Exclude trailing blank/comment lines that precede the next sibling entry.
    if entry_start is not None and entry_end is not None and entry_end < section_end:
        while entry_end > entry_start + 1 and _is_blank_or_comment(lines[entry_end - 1]):
            entry_end -= 1

    if uninstall:
        if entry_start is None or entry_end is None:
            return existing_text, False
        updated = lines[:entry_start] + lines[entry_end:]
        return "".join(updated), True

    new_entry = _entry_lines(child_indent)
    if entry_start is not None and entry_end is not None:
        existing_entry = lines[entry_start:entry_end]
        # Preserve trailing blank lines after the entry if any.
        trailing_blanks: list[str] = []
        trimmed = list(existing_entry)
        while trimmed and not trimmed[-1].strip():
            trailing_blanks.insert(0, trimmed.pop())
        if trimmed == new_entry:
            return existing_text, False
        updated = lines[:entry_start] + new_entry + trailing_blanks + lines[entry_end:]
        return "".join(updated), True

    # Insert before trailing blank lines of the `mcp_servers:` block.
    insert_at = section_end
    while insert_at > section_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    prefix = list(lines[:insert_at])
    if prefix and not prefix[-1].endswith(("\n", "\r\n")):
        prefix[-1] = prefix[-1] + newline
    updated = prefix + new_entry + lines[insert_at:]
    return "".join(updated), True


def _update_yaml_mcp_config(
    config_path: Path,
    mcp_command: str,
    *,
    uninstall: bool,
    dry_run: bool,
) -> tuple[bool, Path | None, str]:
    """Update Hermes ``config.yaml`` preserving unrelated YAML entries."""
    existing_text = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    new_text, changed = _patch_hermes_yaml(existing_text, mcp_command, uninstall=uninstall)
    if not changed:
        verb = "not present in" if uninstall else "already up to date in"
        return False, None, f"MCP entry '{SERVER_ENTRY_NAME}' {verb} {config_path}"
    bak = _backup_and_write_text(config_path, new_text, dry_run=dry_run)
    action = "Removed" if uninstall else "Configured"
    return True, bak, f"{action} '{SERVER_ENTRY_NAME}' in {config_path}"


def _install_or_remove_skill(
    harness: str,
    skill_dir: Path,
    *,
    uninstall: bool,
    dry_run: bool,
    force: bool,
) -> tuple[bool, list[str], str | None]:
    """Install or uninstall packaged skills, guarding against clobbering user edits.

    Returns ``(skipped, actions, warning)``.
    """
    actions: list[str] = []
    if uninstall:
        if not skill_dir.exists():
            actions.append(f"Skill directory not present: {skill_dir}")
            return False, actions, None
        if not force:
            bundle = _load_skill_bundle(harness)
            modified = _find_modified_skill_files(skill_dir, bundle)
            if modified:
                msg = (
                    f"Refusing to delete user-modified skill file(s) in {skill_dir}: "
                    f"{', '.join(modified)}. Re-run with --force to remove."
                )
                return True, actions, msg
        actions.append(f"Remove skill directory: {skill_dir}")
        if not dry_run:
            shutil.rmtree(skill_dir)
        return False, actions, None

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

    # Determine whether anything actually needs writing.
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
            _atomic_write_bytes(skill_dir / name, content)
        _atomic_write_bytes(manifest_path, manifest_bytes)
    return False, actions, None


def install_harnesses(
    harnesses: Sequence[str] | None = None,
    *,
    dry_run: bool = False,
    uninstall: bool = False,
    force: bool = False,
    harness_homes: Mapping[str, Path | str] | None = None,
    mcp_command: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Install, update, or uninstall MCP config and skills for selected harnesses."""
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

        if name == "antigravity":
            config_path = home / "mcp_config.json"
            changed, bak_path, msg = _update_json_mcp_config(
                config_path, resolved_exe, uninstall=uninstall, dry_run=dry_run
            )
        elif name == "hermes":
            config_path = home / "config.yaml"
            changed, bak_path, msg = _update_yaml_mcp_config(
                config_path, resolved_exe, uninstall=uninstall, dry_run=dry_run
            )
        else:
            config_path = home / "config.toml"
            changed, bak_path, msg = _update_toml_mcp_config(
                config_path, resolved_exe, uninstall=uninstall, dry_run=dry_run
            )

        actions.append(msg)
        if changed and bak_path is not None:
            actions.append(f"Backup existing config to {bak_path}")

        skipped, skill_actions, warning = _install_or_remove_skill(
            name,
            skill_dir,
            uninstall=uninstall,
            dry_run=dry_run,
            force=force,
        )
        actions.extend(skill_actions)

        results[name] = {
            "ok": not skipped,
            "dry_run": dry_run,
            "uninstall": uninstall,
            "mcp_command": resolved_exe,
            "config_path": str(config_path),
            "backup_path": str(bak_path) if (changed and bak_path is not None) else None,
            "skill_dir": str(skill_dir),
            "changed": changed,
            "skipped": skipped,
            "warning": warning,
            "actions": actions,
        }

    return results
