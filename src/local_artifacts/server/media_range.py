"""Pure RFC 9110 single byte-range and conditional-request helpers for media serving."""

from __future__ import annotations


def _split_etag_list(header_val: str) -> list[str]:
    """Split a comma-separated ETag header value while respecting quoted strings."""
    items: list[str] = []
    current: list[str] = []
    in_quotes = False
    escaped = False
    for ch in header_val:
        if escaped:
            current.append(ch)
            escaped = False
            continue
        if in_quotes and ch == "\\":
            current.append(ch)
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
            continue
        if ch == "," and not in_quotes:
            token = "".join(current).strip()
            if token:
                items.append(token)
            current = []
            continue
        current.append(ch)
    tail = "".join(current).strip()
    if tail:
        items.append(tail)
    return items


def _opaque_tag(etag: str) -> str | None:
    """Return the quoted opaque-tag portion for weak comparison (RFC 9110 §8.8.3.2)."""
    tag = etag.strip()
    if tag.startswith("W/"):
        tag = tag[2:]
    if len(tag) >= 2 and tag[0] == '"' and tag[-1] == '"':
        return tag
    return None


def etag_matches_if_none_match(header_val: str | None, strong_etag: str) -> bool:
    """Return True if ``If-None-Match`` matches ``strong_etag`` using weak comparison (RFC 9110 §13.1.2)."""
    if not header_val or not strong_etag:
        return False
    target_opaque = _opaque_tag(strong_etag)
    if target_opaque is None:
        return False
    for candidate in _split_etag_list(header_val):
        if candidate == "*":
            return True
        if _opaque_tag(candidate) == target_opaque:
            return True
    return False


def if_range_allows_range(header_val: str | None, strong_etag: str) -> bool:
    """Return True if ``If-Range`` allows serving a partial response (RFC 9110 §13.1.5).

    Only exact strong entity-tag matches allow Range; weak ETags, mismatches, and
    HTTP-dates (without a ``Last-Modified`` validator) return False so the caller
    ignores ``Range`` and returns ``200 OK``.
    """
    if header_val is None or not header_val.strip():
        return True
    candidate = header_val.strip()
    target = strong_etag.strip()
    if not target or target.startswith("W/") or candidate.startswith("W/"):
        return False
    if len(candidate) < 2 or candidate[0] != '"' or candidate[-1] != '"':
        return False
    if len(target) < 2 or target[0] != '"' or target[-1] != '"':
        return False
    return candidate == target


def _is_ascii_digits(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit()


def parse_single_byte_range(header_val: str | None, file_size: int) -> tuple[str, int, int]:
    """Parse a single RFC 9110 ``bytes=...`` Range header.

    Returns:
      - ``("none", 0, file_size - 1)`` when absent, unknown unit, multiple comma ranges, or malformed.
      - ``("range", start, end)`` for a satisfiable inclusive byte range (``end`` clamped to ``file_size - 1``).
      - ``("unsatisfiable", 0, 0)`` for zero-length suffix ``bytes=-0``, ``start >= file_size``,
        or any syntactically valid byte range against a zero-byte file.
    """
    if file_size < 0:
        raise ValueError(f"file_size must be >= 0, got {file_size}")
    if not header_val or not header_val.strip():
        return ("none", 0, file_size - 1)

    unit, sep, range_set = header_val.strip().partition("=")
    if not sep or unit.lower() != "bytes":
        return ("none", 0, file_size - 1)

    spec = range_set.strip()
    if not spec or "," in spec:
        return ("none", 0, file_size - 1)

    start_s, dash, end_s = spec.partition("-")
    if not dash or "-" in end_s:
        return ("none", 0, file_size - 1)

    # Suffix range: bytes=-N
    if start_s == "":
        if not _is_ascii_digits(end_s):
            return ("none", 0, file_size - 1)
        suffix = int(end_s)
        if suffix == 0 or file_size == 0:
            return ("unsatisfiable", 0, 0)
        if suffix >= file_size:
            return ("range", 0, file_size - 1)
        return ("range", file_size - suffix, file_size - 1)

    # Open-ended range: bytes=start-
    if end_s == "":
        if not _is_ascii_digits(start_s):
            return ("none", 0, file_size - 1)
        start = int(start_s)
        if file_size == 0 or start >= file_size:
            return ("unsatisfiable", 0, 0)
        return ("range", start, file_size - 1)

    # Explicit range: bytes=start-end
    if not (_is_ascii_digits(start_s) and _is_ascii_digits(end_s)):
        return ("none", 0, file_size - 1)
    start = int(start_s)
    end = int(end_s)
    if start > end:
        return ("none", 0, file_size - 1)
    if file_size == 0 or start >= file_size:
        return ("unsatisfiable", 0, 0)
    return ("range", start, min(end, file_size - 1))
