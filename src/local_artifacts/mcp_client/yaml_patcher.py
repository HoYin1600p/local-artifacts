"""Zero-dependency comment-preserving YAML patcher for Hermes ``config.yaml``."""

from __future__ import annotations

import json
import re

_YAML_KEY_RE = re.compile(r'^["\']?([A-Za-z0-9._-]+)["\']?\s*:')
_ENTRY_HEADER_RE = re.compile(r'^(\s*["\']?[A-Za-z0-9._-]+["\']?\s*:)(.*)$')
_HOOK_ITEM_KEY_RE = re.compile(r'^(\s*-\s+|\s*)(["\']?[A-Za-z0-9._-]+["\']?\s*:)(.*)$')
_MANAGED_HOOK_MARKERS = ("local-artifacts-hook", "local_artifacts.hook_runner")


def _top_level_section_re(name: str) -> re.Pattern[str]:
    return re.compile(rf'^(["\']?)({re.escape(name)})\1\s*:(.*)$')


def _ensure_trailing_newline(lines: list[str], newline: str) -> list[str]:
    result = list(lines)
    if result and not result[-1].endswith(("\n", "\r\n")):
        result[-1] = result[-1] + newline
    return result


def _detect_block_indent(
    lines: list[str],
    start: int,
    end: int,
    *,
    min_indent: int,
    default_indent: int,
) -> str:
    for idx in range(start, end):
        line = lines[idx]
        if not _is_blank_or_comment(line):
            return " " * max(min_indent, _leading_spaces(line))
    return " " * default_indent


def _split_trailing_blanks(lines: list[str]) -> tuple[list[str], list[str]]:
    trimmed = list(lines)
    trailing: list[str] = []
    while trimmed and not trimmed[-1].strip():
        trailing.insert(0, trimmed.pop())
    return trimmed, trailing


def _trim_block_tail(lines: list[str], start: int, end: int, section_end: int) -> int:
    if end < section_end:
        while end > start + 1 and _is_blank_or_comment(lines[end - 1]):
            end -= 1
    return end


def _trim_trailing_blank_index(lines: list[str], min_index: int, end_index: int) -> int:
    insert_at = end_index
    while insert_at > min_index and not lines[insert_at - 1].strip():
        insert_at -= 1
    return insert_at


def _extract_inline_value(line: str) -> str:
    match = _ENTRY_HEADER_RE.match(line.rstrip("\r\n"))
    return match.group(2).split("#", 1)[0].strip() if match else ""


def _find_section_end(lines: list[str], start: int) -> int:
    for idx in range(start, len(lines)):
        line = lines[idx]
        if not _is_blank_or_comment(line) and _leading_spaces(line) == 0:
            return idx
    return len(lines)


def _find_top_level_section(
    lines: list[str],
    name: str,
) -> tuple[int, int, str, str] | None:
    pattern = _top_level_section_re(name)
    for idx, line in enumerate(lines):
        if _leading_spaces(line) != 0:
            continue
        match = pattern.match(line.rstrip("\r\n"))
        if not match:
            continue
        quote_char = match.group(1)
        header_key_raw = f"{quote_char}{match.group(2)}{quote_char}"
        inline_rest = match.group(3).split("#", 1)[0].strip()
        section_end = _find_section_end(lines, idx + 1)
        return idx, section_end, header_key_raw, inline_rest
    return None


def _find_block_end(lines: list[str], start: int, end: int, indent_len: int) -> int:
    for idx in range(start, end):
        sub = lines[idx]
        if not _is_blank_or_comment(sub) and _leading_spaces(sub) <= indent_len:
            return idx
    return end


def _find_block_entry(
    lines: list[str],
    start: int,
    end: int,
    child_indent_len: int,
    entry_name: str,
) -> tuple[int, int] | None:
    for idx in range(start, end):
        line = lines[idx]
        if (
            not _is_blank_or_comment(line)
            and _leading_spaces(line) == child_indent_len
            and _parse_yaml_entry_key(line) == entry_name
        ):
            return idx, _find_block_end(lines, idx + 1, end, child_indent_len)
    return None


def _append_missing_section(
    lines: list[str],
    block_lines: list[str],
    newline: str,
) -> tuple[str, bool]:
    result = _ensure_trailing_newline(lines, newline)
    if result and result[-1].strip():
        result.append(newline)
    result.extend(block_lines)
    return "".join(result), True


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


def _rewrite_entry_body(
    trimmed_body: list[str],
    sub_indent: str,
    mcp_command: str,
    newline: str,
) -> list[str]:
    sub_indent_len = len(sub_indent)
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
        block_end = _find_block_end(trimmed_body, idx + 1, len(trimmed_body), sub_indent_len)
        if key == "command":
            seen_command = True
            new_body.append(f"{sub_indent}command: {yaml_quote(mcp_command)}{newline}")
        else:
            if key == "args":
                seen_args = True
            new_body.extend(trimmed_body[idx:block_end])
        idx = block_end

    insert_missing: list[str] = []
    if not seen_command:
        insert_missing.append(f"{sub_indent}command: {yaml_quote(mcp_command)}{newline}")
    if not seen_args:
        insert_missing.append(f"{sub_indent}args: []{newline}")
    return insert_missing + new_body if insert_missing else new_body


def _update_existing_entry_lines(
    existing_entry: list[str],
    mcp_command: str,
    child_indent: str,
    newline: str,
) -> list[str]:
    """Update ``command`` inside an existing entry while preserving unknown subkeys (e.g. ``env``, ``timeout``)."""
    header = existing_entry[0]
    trimmed_body, _ = _split_trailing_blanks(existing_entry[1:])

    # Handle inline mapping on the entry header itself (e.g. `local-artifacts: {}`).
    inline_val = _extract_inline_value(header)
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

    sub_indent = _detect_block_indent(
        trimmed_body,
        0,
        len(trimmed_body),
        min_indent=len(child_indent) + 1,
        default_indent=len(child_indent) + 2,
    )
    return [header, *_rewrite_entry_body(trimmed_body, sub_indent, mcp_command, newline)]


def _patch_inline_mcp_section(
    lines: list[str],
    existing_text: str,
    section_start: int,
    section_end: int,
    header_key_raw: str,
    inline_rest: str,
    server_entry_name: str,
    mcp_command: str,
    newline: str,
    *,
    uninstall: bool,
) -> tuple[str, bool]:
    if inline_rest not in {"{}", "null", "~"}:
        raise ValueError(
            "Unsupported inline YAML value for 'mcp_servers'. Convert it to a block mapping first."
        )
    if uninstall:
        return existing_text, False
    updated = (
        lines[:section_start]
        + [f"{header_key_raw}:{newline}"]
        + _build_entry_lines(server_entry_name, mcp_command, "  ", newline)
        + lines[section_end:]
    )
    return "".join(updated), True


def _uninstall_mcp_entry(
    lines: list[str],
    existing_text: str,
    section_start: int,
    section_end: int,
    header_key_raw: str,
    entry: tuple[int, int] | None,
    newline: str,
) -> tuple[str, bool]:
    if entry is None:
        return existing_text, False
    entry_start, entry_end = entry
    remaining_block = lines[section_start + 1 : entry_start] + lines[entry_end:section_end]
    if not any(not _is_blank_or_comment(ln) for ln in remaining_block):
        trailing_lines = [ln for ln in remaining_block if _is_blank_or_comment(ln)]
        updated = (
            lines[:section_start]
            + [f"{header_key_raw}: {{}}{newline}"]
            + trailing_lines
            + lines[section_end:]
        )
        return "".join(updated), True
    return "".join(lines[:entry_start] + lines[entry_end:]), True


def _upsert_existing_mcp_entry(
    lines: list[str],
    existing_text: str,
    entry: tuple[int, int],
    mcp_command: str,
    child_indent: str,
    newline: str,
) -> tuple[str, bool]:
    entry_start, entry_end = entry
    trimmed, trailing_blanks = _split_trailing_blanks(lines[entry_start:entry_end])
    new_entry = _update_existing_entry_lines(trimmed, mcp_command, child_indent, newline)
    if trimmed == new_entry:
        return existing_text, False
    updated = lines[:entry_start] + new_entry + trailing_blanks + lines[entry_end:]
    return "".join(updated), True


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
    section = _find_top_level_section(lines, "mcp_servers")

    if section is None:
        if uninstall:
            return existing_text, False
        block = [
            f"mcp_servers:{newline}",
            *_build_entry_lines(server_entry_name, mcp_command, "  ", newline),
        ]
        return _append_missing_section(lines, block, newline)

    section_start, section_end, header_key_raw, inline_rest = section
    if inline_rest:
        return _patch_inline_mcp_section(
            lines,
            existing_text,
            section_start,
            section_end,
            header_key_raw,
            inline_rest,
            server_entry_name,
            mcp_command,
            newline,
            uninstall=uninstall,
        )

    child_indent = _detect_block_indent(
        lines, section_start + 1, section_end, min_indent=1, default_indent=2
    )
    entry = _find_block_entry(
        lines, section_start + 1, section_end, len(child_indent), server_entry_name
    )
    if entry is not None:
        entry = (entry[0], _trim_block_tail(lines, entry[0], entry[1], section_end))

    if uninstall:
        return _uninstall_mcp_entry(
            lines, existing_text, section_start, section_end, header_key_raw, entry, newline
        )

    if entry is not None:
        return _upsert_existing_mcp_entry(
            lines, existing_text, entry, mcp_command, child_indent, newline
        )

    insert_at = _trim_trailing_blank_index(lines, section_start + 1, section_end)
    prefix = _ensure_trailing_newline(lines[:insert_at], newline)
    updated = (
        prefix
        + _build_entry_lines(server_entry_name, mcp_command, child_indent, newline)
        + lines[insert_at:]
    )
    return "".join(updated), True


def _is_managed_hook_command(block_lines: list[str]) -> bool:
    for line in block_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if any(marker in stripped for marker in _MANAGED_HOOK_MARKERS):
            return True
    return False


def _build_hook_item_lines(
    item_indent: str,
    hook_command: str,
    timeout: int,
    newline: str,
) -> list[str]:
    prop_indent = item_indent + "  "
    return [
        f"{item_indent}- command: {yaml_quote(hook_command)}{newline}",
        f"{prop_indent}timeout: {int(timeout)}{newline}",
    ]


def _match_hook_item_prop(
    line: str,
    prop_indent_len: int,
    *,
    is_first: bool,
) -> tuple[str, str, str] | None:
    match = _HOOK_ITEM_KEY_RE.match(line.rstrip("\r\n"))
    if not match:
        return None
    prefix, key_part, rest = match.group(1), match.group(2), match.group(3)
    has_dash = "-" in prefix
    if not ((is_first and has_dash) or (not has_dash and len(prefix) == prop_indent_len)):
        return None
    key = key_part.rstrip(":").strip().strip("\"'")
    return prefix, key, rest


def _update_hook_item_lines(
    item_lines: list[str],
    item_indent: str,
    hook_command: str,
    timeout: int,
    newline: str,
) -> list[str]:
    prop_indent = item_indent + "  "
    prop_indent_len = len(prop_indent)
    updated: list[str] = []
    seen_command = False
    seen_timeout = False
    for idx, line in enumerate(item_lines):
        prop = _match_hook_item_prop(line, prop_indent_len, is_first=idx == 0)
        if prop is not None:
            prefix, key, rest = prop
            if key == "command":
                if rest.split("#", 1)[0].strip().startswith(("|", ">")):
                    raise ValueError(
                        "Unsupported block-scalar YAML value for managed hook 'command'. "
                        "Convert it to a quoted single-line string first."
                    )
                seen_command = True
                updated.append(f"{prefix}command: {yaml_quote(hook_command)}{newline}")
                continue
            if key == "timeout":
                seen_timeout = True
                updated.append(f"{prefix}timeout: {int(timeout)}{newline}")
                continue
        updated.append(line)
    if not seen_command:
        updated.append(f"{prop_indent}command: {yaml_quote(hook_command)}{newline}")
    if not seen_timeout:
        updated.append(f"{prop_indent}timeout: {int(timeout)}{newline}")
    return updated


def _find_event_block_end(lines: list[str], start: int, end: int, child_indent_len: int) -> int:
    for idx in range(start, end):
        sub = lines[idx]
        if _is_blank_or_comment(sub):
            continue
        leading = _leading_spaces(sub)
        if leading < child_indent_len:
            return idx
        if leading == child_indent_len and not sub.lstrip().startswith("-"):
            return idx
    return end


def _detect_hook_item_indent(
    lines: list[str],
    start: int,
    end: int,
    child_indent_len: int,
) -> str:
    for idx in range(start, end):
        line = lines[idx]
        if _is_blank_or_comment(line):
            continue
        leading = _leading_spaces(line)
        min_indent = child_indent_len if line.lstrip().startswith("-") else child_indent_len + 1
        return " " * max(min_indent, leading)
    return " " * (child_indent_len + 2)


def _find_yaml_event_block(
    lines: list[str],
    section_start: int,
    section_end: int,
    child_indent_len: int,
    event_name: str,
) -> tuple[int, int, str] | None:
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        if (
            not _is_blank_or_comment(line)
            and _leading_spaces(line) == child_indent_len
            and _parse_yaml_entry_key(line) == event_name
        ):
            ev_end = _find_event_block_end(lines, idx + 1, section_end, child_indent_len)
            return idx, ev_end, _extract_inline_value(line)
    return None


def _is_list_item_start(line: str, indent_len: int, *, exact: bool) -> bool:
    if _is_blank_or_comment(line) or not line.lstrip().startswith("-"):
        return False
    leading = _leading_spaces(line)
    return leading == indent_len if exact else leading <= indent_len


def _find_hook_item_end(lines: list[str], start: int, body_end: int, item_indent_len: int) -> int:
    for idx in range(start, body_end):
        if _is_list_item_start(lines[idx], item_indent_len, exact=False):
            return idx
    return body_end


def _find_managed_hook_item(
    lines: list[str],
    ev_start: int,
    body_end: int,
    item_indent_len: int,
) -> tuple[int, int] | None:
    idx = ev_start + 1
    while idx < body_end:
        if not _is_list_item_start(lines[idx], item_indent_len, exact=True):
            idx += 1
            continue
        item_end = _find_hook_item_end(lines, idx + 1, body_end, item_indent_len)
        if _is_managed_hook_command(lines[idx:item_end]):
            return idx, item_end
        idx = item_end
    return None


def _patch_inline_hooks_section(
    lines: list[str],
    existing_text: str,
    section_start: int,
    section_end: int,
    header_key_raw: str,
    inline_rest: str,
    event_name: str,
    hook_command: str,
    timeout: int,
    newline: str,
    *,
    uninstall: bool,
) -> tuple[str, bool]:
    if inline_rest not in {"{}", "null", "~"}:
        raise ValueError(
            "Unsupported inline YAML value for 'hooks'. Convert it to a block mapping first."
        )
    if uninstall:
        return existing_text, False
    updated = (
        lines[:section_start]
        + [f"{header_key_raw}:{newline}", f"  {event_name}:{newline}"]
        + _build_hook_item_lines("    ", hook_command, timeout, newline)
        + lines[section_end:]
    )
    return "".join(updated), True


def _patch_inline_hook_event(
    lines: list[str],
    existing_text: str,
    ev_start: int,
    ev_end: int,
    ev_inline: str,
    child_indent: str,
    event_name: str,
    hook_command: str,
    timeout: int,
    newline: str,
    *,
    uninstall: bool,
) -> tuple[str, bool]:
    if ev_inline not in {"[]", "null", "~"}:
        raise ValueError(
            f"Unsupported inline YAML value for 'hooks.{event_name}'. Convert it to a block list first."
        )
    if uninstall:
        return existing_text, False
    updated = (
        lines[:ev_start]
        + [f"{child_indent}{event_name}:{newline}"]
        + _build_hook_item_lines(child_indent + "  ", hook_command, timeout, newline)
        + lines[ev_end:]
    )
    return "".join(updated), True


def _uninstall_hook_item(
    lines: list[str],
    existing_text: str,
    section_start: int,
    section_end: int,
    header_key_raw: str,
    ev_start: int,
    body_end: int,
    managed_item: tuple[int, int] | None,
    newline: str,
) -> tuple[str, bool]:
    if managed_item is None:
        return existing_text, False
    managed_start, managed_end = managed_item
    remaining_event_items = lines[ev_start + 1 : managed_start] + lines[managed_end:body_end]
    if any(not _is_blank_or_comment(ln) for ln in remaining_event_items):
        return "".join(lines[:managed_start] + lines[managed_end:]), True
    remaining_hooks = lines[section_start + 1 : ev_start] + lines[body_end:section_end]
    if any(not _is_blank_or_comment(ln) for ln in remaining_hooks):
        return "".join(lines[:ev_start] + lines[body_end:]), True
    trailing_lines = [ln for ln in remaining_hooks if _is_blank_or_comment(ln)]
    updated = (
        lines[:section_start]
        + [f"{header_key_raw}: {{}}{newline}"]
        + trailing_lines
        + lines[section_end:]
    )
    return "".join(updated), True


def _upsert_existing_hook_item(
    lines: list[str],
    existing_text: str,
    managed_item: tuple[int, int],
    item_indent: str,
    hook_command: str,
    timeout: int,
    newline: str,
) -> tuple[str, bool]:
    managed_start, managed_end = managed_item
    trimmed, trailing_blanks = _split_trailing_blanks(lines[managed_start:managed_end])
    new_item = _update_hook_item_lines(trimmed, item_indent, hook_command, timeout, newline)
    if trimmed == new_item:
        return existing_text, False
    updated = lines[:managed_start] + new_item + trailing_blanks + lines[managed_end:]
    return "".join(updated), True


def patch_hermes_hooks_yaml(
    existing_text: str,
    hook_command: str,
    *,
    event_name: str = "pre_llm_call",
    timeout: int = 5,
    uninstall: bool = False,
) -> tuple[str, bool]:
    """Safely add, update, or remove a managed ``hooks.<event_name>`` entry in Hermes YAML.

    Preserves unrelated comments, top-level keys, other hook events, and sibling
    handlers under the same event. Identifies managed items by
    ``local-artifacts-hook`` / ``local_artifacts.hook_runner`` markers.
    """
    lines = existing_text.splitlines(keepends=True)
    newline = _detect_newline(lines)
    section = _find_top_level_section(lines, "hooks")

    if section is None:
        if uninstall:
            return existing_text, False
        block = [
            f"hooks:{newline}",
            f"  {event_name}:{newline}",
            *_build_hook_item_lines("    ", hook_command, timeout, newline),
        ]
        return _append_missing_section(lines, block, newline)

    section_start, section_end, header_key_raw, inline_rest = section
    if inline_rest:
        return _patch_inline_hooks_section(
            lines,
            existing_text,
            section_start,
            section_end,
            header_key_raw,
            inline_rest,
            event_name,
            hook_command,
            timeout,
            newline,
            uninstall=uninstall,
        )

    child_indent = _detect_block_indent(
        lines, section_start + 1, section_end, min_indent=1, default_indent=2
    )
    event = _find_yaml_event_block(lines, section_start, section_end, len(child_indent), event_name)
    if event is None:
        if uninstall:
            return existing_text, False
        insert_at = _trim_trailing_blank_index(lines, section_start + 1, section_end)
        prefix = _ensure_trailing_newline(lines[:insert_at], newline)
        updated = (
            prefix
            + [f"{child_indent}{event_name}:{newline}"]
            + _build_hook_item_lines(child_indent + "  ", hook_command, timeout, newline)
            + lines[insert_at:]
        )
        return "".join(updated), True

    ev_start, ev_end, ev_inline = event
    if ev_inline:
        return _patch_inline_hook_event(
            lines,
            existing_text,
            ev_start,
            ev_end,
            ev_inline,
            child_indent,
            event_name,
            hook_command,
            timeout,
            newline,
            uninstall=uninstall,
        )

    item_indent = _detect_hook_item_indent(lines, ev_start + 1, ev_end, len(child_indent))
    body_end = _trim_block_tail(lines, ev_start, ev_end, section_end)
    managed_item = _find_managed_hook_item(lines, ev_start, body_end, len(item_indent))

    if uninstall:
        return _uninstall_hook_item(
            lines,
            existing_text,
            section_start,
            section_end,
            header_key_raw,
            ev_start,
            body_end,
            managed_item,
            newline,
        )

    if managed_item is not None:
        return _upsert_existing_hook_item(
            lines, existing_text, managed_item, item_indent, hook_command, timeout, newline
        )

    prefix = _ensure_trailing_newline(lines[:body_end], newline)
    updated = (
        prefix
        + _build_hook_item_lines(item_indent, hook_command, timeout, newline)
        + lines[body_end:]
    )
    return "".join(updated), True
