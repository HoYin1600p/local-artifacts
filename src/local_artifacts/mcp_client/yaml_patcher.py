"""Zero-dependency comment-preserving YAML patcher for Hermes ``config.yaml``."""

from __future__ import annotations

import json
import re

_TOP_LEVEL_MCP_SERVERS_RE = re.compile(r'^(["\']?)(mcp_servers)\1\s*:(.*)$')
_YAML_KEY_RE = re.compile(r'^["\']?([A-Za-z0-9._-]+)["\']?\s*:')


def yaml_quote(value: str) -> str:
    """Emit a safe YAML double-quoted scalar using ASCII-escaped JSON string rules.

    ``ensure_ascii=True`` ensures YAML 1.1 line breaks (U+0085, U+2028, U+2029)
    and non-ASCII control characters are safely escaped.
    """
    return json.dumps(value, ensure_ascii=True)


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank_or_comment(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _parse_yaml_entry_key(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    match = _YAML_KEY_RE.match(stripped)
    return match.group(1) if match else None


def _detect_newline(lines: list[str]) -> str:
    if lines and lines[0].endswith("\r\n"):
        return "\r\n"
    return "\n"


def _build_entry_lines(entry_name: str, mcp_command: str, indent: str, newline: str) -> list[str]:
    child = indent + "  "
    return [
        f"{indent}{entry_name}:{newline}",
        f"{child}command: {yaml_quote(mcp_command)}{newline}",
        f"{child}args: []{newline}",
    ]


def _update_existing_entry_lines(
    existing_entry: list[str],
    mcp_command: str,
    child_indent: str,
    newline: str,
) -> list[str]:
    """Update ``command`` inside an existing entry while preserving unknown subkeys (e.g. ``env``, ``timeout``)."""
    header = existing_entry[0]
    body = existing_entry[1:]

    # Trim trailing blank lines (preserved by caller).
    trimmed_body = list(body)
    while trimmed_body and not trimmed_body[-1].strip():
        trimmed_body.pop()

    # Handle inline mapping on the entry header itself (e.g. `local-artifacts: {}`).
    header_match = re.match(r'^(\s*["\']?[A-Za-z0-9._-]+["\']?\s*:)(.*)$', header.rstrip("\r\n"))
    if header_match:
        inline_val = header_match.group(2).split("#", 1)[0].strip()
        if inline_val:
            if inline_val in {"{}", "null", "~"}:
                return _build_entry_lines(
                    _parse_yaml_entry_key(header) or "local-artifacts",
                    mcp_command,
                    child_indent,
                    newline,
                )
            raise ValueError(
                "Unsupported inline YAML value for existing MCP server entry. "
                "Convert it to a block mapping first."
            )

    child_indent_len = len(child_indent)
    sub_indent_len = child_indent_len + 2
    for line in trimmed_body:
        if not _is_blank_or_comment(line):
            sub_indent_len = max(child_indent_len + 1, _leading_spaces(line))
            break
    sub_indent = " " * sub_indent_len

    # Reconstruct body while preserving comments and unknown child blocks verbatim.
    new_body: list[str] = []
    seen_command = False
    seen_args = False
    idx = 0
    while idx < len(trimmed_body):
        line = trimmed_body[idx]
        if _is_blank_or_comment(line) or _leading_spaces(line) != sub_indent_len:
            new_body.append(line)
            idx += 1
            continue

        key = _parse_yaml_entry_key(line)
        block_end = idx + 1
        while block_end < len(trimmed_body):
            sub = trimmed_body[block_end]
            if not _is_blank_or_comment(sub) and _leading_spaces(sub) <= sub_indent_len:
                break
            block_end += 1

        if key == "command":
            seen_command = True
            new_body.append(f"{sub_indent}command: {yaml_quote(mcp_command)}{newline}")
        elif key == "args":
            seen_args = True
            new_body.extend(trimmed_body[idx:block_end])
        else:
            new_body.extend(trimmed_body[idx:block_end])
        idx = block_end

    # Ensure required keys exist.
    insert_missing: list[str] = []
    if not seen_command:
        insert_missing.append(f"{sub_indent}command: {yaml_quote(mcp_command)}{newline}")
    if not seen_args:
        insert_missing.append(f"{sub_indent}args: []{newline}")
    if insert_missing:
        new_body = insert_missing + new_body

    return [header, *new_body]


def patch_hermes_yaml(
    existing_text: str,
    mcp_command: str,
    *,
    server_entry_name: str = "local-artifacts",
    uninstall: bool,
) -> tuple[str, bool]:
    """Safely add, update, or remove ``mcp_servers.<entry>`` in YAML text.

    Preserves comments, formatting, quoted ``"mcp_servers":`` keys, unknown
    subkeys under the managed entry (``env:``, ``timeout:``, etc.), and emits
    ``mcp_servers: {}`` when uninstalling the sole remaining entry.
    """
    lines = existing_text.splitlines(keepends=True)
    newline = _detect_newline(lines)

    section_start: int | None = None
    header_key_raw = "mcp_servers"
    inline_rest = ""
    for idx, line in enumerate(lines):
        if _leading_spaces(line) != 0:
            continue
        match = _TOP_LEVEL_MCP_SERVERS_RE.match(line.rstrip("\r\n"))
        if match:
            section_start = idx
            quote_char = match.group(1)
            header_key_raw = f"{quote_char}{match.group(2)}{quote_char}"
            inline_rest = match.group(3).split("#", 1)[0].strip()
            break

    if section_start is None:
        if uninstall:
            return existing_text, False
        result = list(lines)
        if result and not result[-1].endswith(("\n", "\r\n")):
            result[-1] = result[-1] + newline
        if result and result[-1].strip():
            result.append(newline)
        result.append(f"mcp_servers:{newline}")
        result.extend(_build_entry_lines(server_entry_name, mcp_command, "  ", newline))
        return "".join(result), True

    # Find end of the top-level `mcp_servers` block (next non-comment line at indent 0).
    section_end = len(lines)
    for idx in range(section_start + 1, len(lines)):
        line = lines[idx]
        if not _is_blank_or_comment(line) and _leading_spaces(line) == 0:
            section_end = idx
            break

    # Handle inline empty mapping (`mcp_servers: {}`, `mcp_servers: null`, `mcp_servers: ~`).
    if inline_rest in {"{}", "null", "~"}:
        if uninstall:
            return existing_text, False
        updated = (
            lines[:section_start]
            + [f"{header_key_raw}:{newline}"]
            + _build_entry_lines(server_entry_name, mcp_command, "  ", newline)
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

    # Locate existing managed entry within `mcp_servers:`.
    entry_start: int | None = None
    entry_end: int | None = None
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        if (
            not _is_blank_or_comment(line)
            and _leading_spaces(line) == child_indent_len
            and _parse_yaml_entry_key(line) == server_entry_name
        ):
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
        remaining_block = lines[section_start + 1 : entry_start] + lines[entry_end:section_end]
        has_sibling = any(not _is_blank_or_comment(ln) for ln in remaining_block)
        if not has_sibling:
            trailing_lines = [ln for ln in remaining_block if _is_blank_or_comment(ln)]
            updated = (
                lines[:section_start]
                + [f"{header_key_raw}: {{}}{newline}"]
                + trailing_lines
                + lines[section_end:]
            )
            return "".join(updated), True
        updated = lines[:entry_start] + lines[entry_end:]
        return "".join(updated), True

    if entry_start is not None and entry_end is not None:
        existing_entry = lines[entry_start:entry_end]
        trailing_blanks: list[str] = []
        trimmed = list(existing_entry)
        while trimmed and not trimmed[-1].strip():
            trailing_blanks.insert(0, trimmed.pop())
        new_entry = _update_existing_entry_lines(trimmed, mcp_command, child_indent, newline)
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
    updated = (
        prefix
        + _build_entry_lines(server_entry_name, mcp_command, child_indent, newline)
        + lines[insert_at:]
    )
    return "".join(updated), True
