"""Structural HTML sandbox assembler and CSP helpers.

All HTML assembly uses Python's standard-library :mod:`html.parser` with
hardened HTML5-aligned raw-text/foreign-content tracking and comment filtering —
no regex rewriting of HTML tags or global string replacement across author markup.

Nonce placeholders (``__LA_FRAME_NONCE__`` and ``__LA_HOST_NONCE__``) exist
only inside the generated bootstrap ``<script>`` segment and are substituted by
joining structured parts, never by calling ``str.replace`` over author HTML.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, TypedDict, Unpack
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from local_artifacts.core.config import origin_of
from local_artifacts.core.constants import SDK_VERSION
from local_artifacts.core.security import escape_script_json, validate_safe_identifier
from local_artifacts.server.vendor_manifest import (
    VendorAsset,
    VendorManifest,
    load_vendor_manifest,
)

__all__ = [
    "FRAME_NONCE_PLACEHOLDER",
    "HOST_NONCE_PLACEHOLDER",
    "SrcdocOptions",
    "SrcdocTemplate",
    "VendorAsset",
    "VendorManifest",
    "assemble_srcdoc",
    "build_srcdoc_template",
    "clear_caches",
    "load_vendor_manifest",
    "parent_csp_header",
    "rewrite_media_url",
    "rewrite_srcset",
    "sandbox_csp_meta_content",
    "strict_host_csp_header",
]


class SrcdocOptions(TypedDict, total=False):
    """Optional keyword arguments accepted by ``build_srcdoc_template`` and ``assemble_srcdoc``."""

    title: str
    libraries: list[str] | None
    initial_state: dict[str, Any] | None
    initial_media: list[dict[str, Any]] | None
    state_revision: int
    push_mode: str
    debounce_ms: int
    state_schema_version: int
    theme: str
    vendor_dir: str | None
    media_token: str | None
    media_token_expires_at: int | None

FRAME_NONCE_PLACEHOLDER = "__LA_FRAME_NONCE__"
HOST_NONCE_PLACEHOLDER = "__LA_HOST_NONCE__"

_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_HEAD_ALLOWED_TAGS = frozenset({"title", "style", "link", "meta", "noscript"})
_RAW_TEXT_TAGS = frozenset(
    {"script", "style", "textarea", "title", "noscript", "xmp", "iframe", "noembed", "noframes"}
)
_FOREIGN_ROOT_TAGS = frozenset({"svg", "math"})
_HTML_INTEGRATION_TAGS = frozenset({"foreignobject", "annotation-xml"})
_VENDOR_URL_ATTRS = frozenset({"src", "href"})
_MEDIA_URL_ATTRS_BY_TAG: dict[str, frozenset[str]] = {
    "img": frozenset({"src"}),
    "video": frozenset({"src", "poster"}),
    "audio": frozenset({"src"}),
    "source": frozenset({"src"}),
}
_MEDIA_SRCSET_TAGS = frozenset({"img", "source"})
_MEDIA_TARGET_RE = re.compile(
    r"^med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mov|mp3|wav|ogg))?$",
    re.IGNORECASE,
)
_ASCII_WS = frozenset(" \t\n\f\r")
_STRIPPED_META_HTTP_EQUIV = frozenset(
    {"content-security-policy", "refresh", "x-dns-prefetch-control"}
)
_FORBIDDEN_LINK_RELS = frozenset(
    {"dns-prefetch", "preconnect", "preload", "prefetch", "modulepreload", "prerender"}
)
_HTML_ALLOWED_ATTRS = frozenset({"lang", "dir", "class"})
_SAFE_DATA_ATTR_RE = re.compile(r"^data-[a-z0-9][a-z0-9_.-]*$")

_SERVER_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _SERVER_DIR / "static"
_SDK_DIR = _STATIC_DIR / "sdk"


def clear_caches() -> None:
    """Reset cached vendor manifest and SDK assets (useful in tests)."""
    load_vendor_manifest.cache_clear()
    _read_sdk_file.cache_clear()


@lru_cache(maxsize=8)
def _read_sdk_file(filename: str) -> str:
    return (_SDK_DIR / filename).read_text(encoding="utf-8")


def _validated_artifact_id(artifact_id: str | None) -> str | None:
    if artifact_id is None:
        return None
    return validate_safe_identifier(artifact_id, field_name="artifact_id", allow_empty=False)


def _build_artifact_csp(
    public_origin: str,
    artifact_id: str | None = None,
    *,
    parent_doc: bool,
) -> str:
    """Build exact CSP string for either the sandboxed iframe meta tag or parent viewer header."""
    origin = origin_of(public_origin)
    vendor = f"{origin}/vendor/"
    safe_aid = _validated_artifact_id(artifact_id)
    media_scope = f" {origin}/media/{safe_aid}/" if safe_aid else ""
    self_tok = "'self' " if parent_doc else ""
    self_val = "'self'" if parent_doc else "'none'"
    ancestors = "frame-ancestors 'none'; " if parent_doc else ""
    return (
        f"default-src {self_val}; "
        f"script-src {self_tok}'unsafe-inline' {vendor}; "
        f"style-src {self_tok}'unsafe-inline' {vendor}; "
        f"img-src {self_tok}data: blob: {vendor}{media_scope}; "
        f"font-src {self_tok}data: {vendor}; "
        f"media-src {self_tok}data: blob:{media_scope}; "
        f"connect-src {self_val}; "
        f"frame-src {self_val}; "
        "object-src 'none'; "
        f"{ancestors}"
        f"base-uri {self_val}; "
        f"form-action {self_val};"
    )


def sandbox_csp_meta_content(public_origin: str, artifact_id: str | None = None) -> str:
    """Return the exact strict CSP injected as the first child of iframe ``<head>``."""
    return _build_artifact_csp(public_origin, artifact_id, parent_doc=False)


def strict_host_csp_header(public_origin: str) -> str:
    """Build strict host CSP WITHOUT ``'unsafe-inline'`` for ``/login`` and ``/``."""
    _ = origin_of(public_origin)
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "img-src 'self' data:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )


def parent_csp_header(public_origin: str, artifact_id: str | None = None) -> str:
    """Build parent document ``Content-Security-Policy`` compatible with ``srcdoc``.

    IMPORTANT: Browsers enforce the intersection of the parent document's CSP and
    an ``<iframe srcdoc>`` child document's CSP (child ``srcdoc`` inherits parent
    CSP). Therefore, the viewer page (``/a/{id}``) intentionally allows
    ``'unsafe-inline'`` for scripts and styles so inline scripts/styles inside
    sandboxed ``srcdoc`` artifacts continue to execute, while keeping the parent
    shell tightly locked down on ``connect-src 'self'``, ``frame-ancestors 'none'``,
    ``base-uri 'self'``, ``form-action 'self'``, and ``object-src 'none'``.
    Pages without an artifact iframe (``/login``, ``/``) use
    :func:`strict_host_csp_header` without ``'unsafe-inline'``.
    """
    return _build_artifact_csp(public_origin, artifact_id, parent_doc=True)


def _format_attr(name: str, value: str | None) -> str:
    if value is None:
        return f" {name}"
    return f' {name}="{html.escape(value, quote=True)}"'


def _serialize_start_tag(tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool = False) -> str:
    attr_str = "".join(_format_attr(k, v) for k, v in attrs)
    if self_closing:
        return f"<{tag}{attr_str} />"
    return f"<{tag}{attr_str}>"


def _sanitize_html_attrs(attrs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    """Allowlist ``<html>`` attributes to ``lang``, ``dir``, ``class``, and safe ``data-*``."""
    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for name, value in attrs:
        low_name = name.strip().lower()
        if low_name not in _HTML_ALLOWED_ATTRS and not _SAFE_DATA_ATTR_RE.match(low_name):
            continue
        if low_name in seen:
            continue
        seen.add(low_name)
        out.append((low_name, value))
    return out


def _strip_id_attr(attrs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    return [(name, value) for name, value in attrs if name.strip().lower() != "id"]


def rewrite_media_url(
    raw_url: str,
    public_origin: str,
    artifact_id: str | None = None,
    media_token: str | None = None,
) -> str:
    """Rewrite matching same-artifact media URLs to absolute origin URLs with optional ``mt``."""
    safe_aid = _validated_artifact_id(artifact_id)
    if not safe_aid or not raw_url:
        return raw_url
    stripped = raw_url.strip()
    if not stripped or "\\" in stripped:
        return raw_url
    parsed = urlsplit(stripped)
    origin = origin_of(public_origin)
    if parsed.scheme or parsed.netloc:
        if not (parsed.scheme and parsed.netloc):
            return raw_url
        if f"{parsed.scheme.lower()}://{parsed.netloc.lower()}" != origin:
            return raw_url
    path = parsed.path
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != "" or parts[1] != "media" or parts[2] != safe_aid:
        return raw_url
    target = parts[3]
    if not _MEDIA_TARGET_RE.fullmatch(target):
        return raw_url

    query = parsed.query
    if media_token:
        params = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != "mt"]
        params.append(("mt", media_token))
        query = urlencode(params)
    parsed_origin = urlsplit(origin)
    return urlunsplit((parsed_origin.scheme, parsed_origin.netloc, path, query, parsed.fragment))


def _consume_srcset_separator(value: str, pos: int) -> int:
    """Advance past ASCII whitespace and commas between ``srcset`` candidates."""
    n = len(value)
    while pos < n and (value[pos] in _ASCII_WS or value[pos] == ","):
        pos += 1
    return pos


def _consume_srcset_url_token(value: str, pos: int) -> tuple[str, int, int]:
    """Read a ``srcset`` candidate URL token, returning ``(url_token, trailing_commas, next_pos)``."""
    n = len(value)
    url_start = pos
    while pos < n and value[pos] not in _ASCII_WS:
        pos += 1
    raw_token = value[url_start:pos]
    trimmed = raw_token.rstrip(",")
    return trimmed, len(raw_token) - len(trimmed), pos


def _consume_srcset_descriptor(value: str, pos: int) -> int:
    """Advance through a ``srcset`` descriptor until an unparenthesized comma or EOF."""
    n = len(value)
    in_parens = False
    while pos < n:
        ch = value[pos]
        if in_parens:
            if ch == ")":
                in_parens = False
        elif ch == "(":
            in_parens = True
        elif ch == ",":
            break
        pos += 1
    return pos


def rewrite_srcset(
    value: str,
    public_origin: str,
    artifact_id: str | None = None,
    media_token: str | None = None,
) -> str:
    """WHATWG-aligned ``srcset`` candidate URL rewriter preserving ``data:`` commas and descriptors."""
    safe_aid = _validated_artifact_id(artifact_id)
    if not safe_aid or not value:
        return value
    n = len(value)
    pos = 0
    out: list[str] = []
    changed = False

    while pos < n:
        sep_end = _consume_srcset_separator(value, pos)
        if sep_end > pos:
            out.append(value[pos:sep_end])
        pos = sep_end
        if pos >= n:
            break

        raw_url_token, trailing_commas, pos = _consume_srcset_url_token(value, pos)
        rewritten_url = (
            rewrite_media_url(raw_url_token, public_origin, safe_aid, media_token)
            if raw_url_token
            else raw_url_token
        )
        if rewritten_url != raw_url_token:
            changed = True
        out.append(rewritten_url)
        if trailing_commas:
            out.append("," * trailing_commas)
            continue

        desc_end = _consume_srcset_descriptor(value, pos)
        if desc_end > pos:
            out.append(value[pos:desc_end])
        pos = desc_end

    return "".join(out) if changed else value


def _rewrite_attrs(
    tag: str,
    attrs: list[tuple[str, str | None]],
    *,
    public_origin: str,
    manifest: VendorManifest,
    used_vendor_aliases: set[str],
    artifact_id: str | None = None,
    media_token: str | None = None,
) -> tuple[list[tuple[str, str | None]], bool]:
    out: list[tuple[str, str | None]] = []
    rewrote_vendor = False
    has_crossorigin = False
    media_url_attrs = _MEDIA_URL_ATTRS_BY_TAG.get(tag)
    for name, value in attrs:
        low_name = name.lower()
        if low_name == "crossorigin":
            has_crossorigin = True
        if low_name in _VENDOR_URL_ATTRS and value is not None:
            asset = manifest.resolve_vendor_path(value)
            if asset is not None:
                parsed = urlsplit(value.strip())
                suffix = f"?{parsed.query}" if parsed.query else ""
                if parsed.fragment:
                    suffix += f"#{parsed.fragment}"
                value = f"{public_origin}/vendor/{asset.filename}{suffix}"
                rewrote_vendor = True
                used_vendor_aliases.add(asset.alias)
        if value is not None and artifact_id:
            if media_url_attrs and low_name in media_url_attrs:
                value = rewrite_media_url(value, public_origin, artifact_id, media_token)
            elif tag in _MEDIA_SRCSET_TAGS and low_name == "srcset":
                value = rewrite_srcset(value, public_origin, artifact_id, media_token)
        out.append((name, value))
    if rewrote_vendor and not has_crossorigin and tag in {"script", "link"}:
        out.append(("crossorigin", "anonymous"))
    return out, rewrote_vendor


def _should_strip_meta(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        low_name = name.strip().lower()
        low_val = (value or "").strip().lower()
        if low_name == "http-equiv" and low_val in _STRIPPED_META_HTTP_EQUIV:
            return True
        if low_name == "name" and low_val == "viewport":
            return True
    return False


def _should_strip_link(attrs: list[tuple[str, str | None]], *, rewrote_vendor: bool) -> bool:
    if not rewrote_vendor:
        return True
    for name, value in attrs:
        if name.strip().lower() == "rel":
            tokens = {tok.strip().lower() for tok in (value or "").split() if tok.strip()}
            if tokens & _FORBIDDEN_LINK_RELS:
                return True
    return False


def _is_unsafe_comment(data: str) -> bool:
    """Reject HTML5 bang-terminated, abrupt-empty, or nested-terminator comments."""
    if "--!" in data or "<!-->" in data or "-->" in data:
        return True
    return data.startswith((">", "->"))


class _StructuralArtifactParser(HTMLParser):
    """Parse arbitrary HTML documents or fragments into separated head/body streams.

    Hardened against HTMLParser vs HTML5 parser differentials:
    - Treats ``title``, ``textarea``, ``noscript``, ``style``, and ``script``
      as raw-text/RCDATA in HTML namespace so ``<title><style></title>...``
      cannot desync CDATA mode.
    - Tracks ``<svg>``/``<math>`` foreign content (with HTML integration points)
      and disables ``set_cdata_mode`` inside foreign content so
      ``<svg><style><div><base>...`` is parsed tag-by-tag and sanitized.
    - Drops all HTML comments in ``<head>`` and drops any comment containing
      ``--!>``, ``<!-->``, ``-->``, or leading ``>``/``->``.
    - Strips ``<base>``, author CSP/refresh/x-dns-prefetch-control/viewport
      ``<meta>`` tags, and all non-vendor (or prefetch/preload/preconnect) ``<link>`` tags.
    - Allowlists ``<html>`` attributes and strips ``id`` from ``<html>`` and ``<body>``.
    - Rewrites relative ``/vendor/...`` URLs to content-addressed absolute URLs
      with ``crossorigin="anonymous"``.
    - Defers any ``<script>`` found inside ``<head>`` until after CSP meta,
      x-dns-prefetch-control meta, theme CSS, bootstrap payload, SDK, and vendor libs.
    """

    CDATA_CONTENT_ELEMENTS = (
        "script",
        "style",
        "title",
        "textarea",
        "noscript",
        "xmp",
        "iframe",
        "noembed",
        "noframes",
    )

    def __init__(
        self,
        *,
        public_origin: str,
        manifest: VendorManifest,
        artifact_id: str | None = None,
        media_token: str | None = None,
    ) -> None:
        super().__init__(convert_charrefs=False)
        self.public_origin = public_origin
        self.manifest = manifest
        self.artifact_id = _validated_artifact_id(artifact_id)
        self.media_token: str | None = media_token or None
        self.html_attrs: list[tuple[str, str | None]] = []
        self.body_attrs: list[tuple[str, str | None]] = []
        self._seen_html = False
        self._seen_body = False
        self._in_head = False
        self._in_body = False
        self._head_depth = 0
        self._script_in_head_depth = 0
        self._raw_tag_stack: list[str] = []
        # Stack of ("foreign" | "html", tag_name) tracking svg/math vs integration points.
        self._ns_stack: list[tuple[str, str]] = []
        self.head_parts: list[str] = []
        self.deferred_head_scripts: list[str] = []
        self.body_parts: list[str] = []
        self.used_vendor_aliases: set[str] = set()

    def _in_foreign_content(self) -> bool:
        return bool(self._ns_stack and self._ns_stack[-1][0] == "foreign")

    def set_cdata_mode(self, elem: str, **kwargs: Any) -> None:
        # Inside <svg>/<math>, HTML raw-text semantics do NOT apply to <style>/<script>/<title>.
        # Likewise, never allow a nested raw-text tag to overwrite an active cdata_elem,
        # and never enter Python 3.14+ plaintext mode since <plaintext> tags are stripped.
        low = elem.lower()
        if low == "plaintext" or self._in_foreign_content() or self.cdata_elem is not None:
            return
        if kwargs:
            super().set_cdata_mode(low, **kwargs)
        else:
            super().set_cdata_mode(low)

    def _target_list(self) -> list[str]:
        if self._script_in_head_depth > 0:
            return self.deferred_head_scripts
        if self._in_head and not self._in_body:
            return self.head_parts
        return self.body_parts

    def handle_decl(self, decl: str) -> None:
        # We emit a single canonical <!DOCTYPE html> ourselves.
        return

    def handle_pi(self, data: str) -> None:
        return

    def handle_comment(self, data: str) -> None:
        # Drop all comments from <head> and drop any comment with HTML5 terminator quirks.
        if self._in_head and not self._in_body and self._script_in_head_depth == 0:
            return
        if _is_unsafe_comment(data):
            return
        self._target_list().append(f"<!--{data}-->")

    def handle_entityref(self, name: str) -> None:
        self._target_list().append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._target_list().append(f"&#{name};")

    def handle_data(self, data: str) -> None:
        if self._script_in_head_depth > 0:
            self.deferred_head_scripts.append(data)
            return
        if self._in_head and not self._in_body:
            if data.strip() == "" and not self._raw_tag_stack:
                return
            if not self._raw_tag_stack:
                # Non-whitespace text inside <head> belongs in <body>.
                self.body_parts.append(data)
                return
            self.head_parts.append(data)
            return
        self.body_parts.append(data)

    def _filter_and_rewrite_tag(
        self,
        low: str,
        attrs: list[tuple[str, str | None]],
    ) -> list[tuple[str, str | None]] | None:
        """Strip forbidden tags or return rewritten attrs (empty list is kept, ``None`` strips)."""
        if low in {"base", "plaintext"}:
            return None
        if low == "meta" and _should_strip_meta(attrs):
            return None
        rewritten, rewrote_vendor = _rewrite_attrs(
            low,
            attrs,
            public_origin=self.public_origin,
            manifest=self.manifest,
            used_vendor_aliases=self.used_vendor_aliases,
            artifact_id=self.artifact_id,
            media_token=self.media_token,
        )
        if low == "link" and _should_strip_link(rewritten, rewrote_vendor=rewrote_vendor):
            return None
        return rewritten

    def _handle_structural_starttag(
        self,
        low: str,
        attrs: list[tuple[str, str | None]],
    ) -> bool:
        """Handle ``<html>``, ``<head>``, and ``<body>`` open tags; return True if consumed."""
        if low == "html":
            if not self._seen_html:
                self._seen_html = True
                self.html_attrs = _sanitize_html_attrs(attrs)
            return True
        if low == "head":
            self._head_depth += 1
            if not self._in_body:
                self._in_head = True
            return True
        if low == "body":
            self._in_head = False
            self._head_depth = 0
            self._in_body = True
            if not self._seen_body:
                self._seen_body = True
                self.body_attrs = _strip_id_attr(attrs)
            return True
        return False

    def _emit_head_starttag(self, low: str, serialized: str) -> bool:
        """Route a start tag encountered while in ``<head>``; return True if handled."""
        if low == "script" and not self._in_foreign_content():
            self._script_in_head_depth += 1
            self._raw_tag_stack.append(low)
            self.deferred_head_scripts.append(serialized)
            return True
        if low in _HEAD_ALLOWED_TAGS:
            if low in _RAW_TEXT_TAGS and not self._in_foreign_content():
                self._raw_tag_stack.append(low)
            self.head_parts.append(serialized)
            return True
        # Fragment / malformed HTML placed a body element before </head>; move it to body.
        self._in_head = False
        self._in_body = True
        return False

    def _track_body_open_tag(self, low: str) -> None:
        if low in _FOREIGN_ROOT_TAGS:
            self._ns_stack.append(("foreign", low))
        elif low in _HTML_INTEGRATION_TAGS and self._in_foreign_content():
            self._ns_stack.append(("html", low))
        elif low in _RAW_TEXT_TAGS and not self._in_foreign_content():
            self._raw_tag_stack.append(low)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if self._handle_structural_starttag(low, attrs):
            return
        rewritten = self._filter_and_rewrite_tag(low, attrs)
        if rewritten is None:
            return
        serialized = _serialize_start_tag(tag, rewritten, self_closing=False)
        if self._in_head and not self._in_body and self._emit_head_starttag(low, serialized):
            return
        self._track_body_open_tag(low)
        self.body_parts.append(serialized)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in {"html", "head", "body"}:
            return
        rewritten = self._filter_and_rewrite_tag(low, attrs)
        if rewritten is None:
            return
        # HTML5 has no self-closing <script/>; expand it to <script></script>.
        if low == "script" and not self._in_foreign_content():
            expanded = f"{_serialize_start_tag(tag, rewritten, self_closing=False)}</{tag}>"
            if self._in_head and not self._in_body:
                self.deferred_head_scripts.append(expanded)
            else:
                self.body_parts.append(expanded)
            return
        serialized = _serialize_start_tag(tag, rewritten, self_closing=True)
        if self._in_head and not self._in_body and low in _HEAD_ALLOWED_TAGS:
            self.head_parts.append(serialized)
        else:
            self.body_parts.append(serialized)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in {"html", "body", "base", "plaintext"}:
            return
        if low == "head":
            if self._head_depth > 0:
                self._head_depth -= 1
            if self._head_depth == 0:
                self._in_head = False
            return
        if low in _VOID_ELEMENTS:
            return
        if self._ns_stack and self._ns_stack[-1][1] == low:
            self._ns_stack.pop()
        if self._raw_tag_stack and self._raw_tag_stack[-1] == low:
            self._raw_tag_stack.pop()
        if low == "script" and self._script_in_head_depth > 0:
            self.deferred_head_scripts.append(f"</{tag}>")
            self._script_in_head_depth -= 1
            return
        if self._in_head and not self._in_body and low in _HEAD_ALLOWED_TAGS:
            self.head_parts.append(f"</{tag}>")
        else:
            self.body_parts.append(f"</{tag}>")


@dataclass(frozen=True)
class SrcdocTemplate:
    """Assembled srcdoc split around nonce slots so author HTML is never replaced."""

    segments: tuple[str, ...]
    slots: tuple[str, ...]  # sequence of "frame" / "host" between segments

    def render(self, *, frame_nonce: str, host_nonce: str) -> str:
        """Join segments inserting nonces ONLY into the bootstrap payload slots."""
        encoded_frame = escape_script_json(frame_nonce)
        encoded_host = escape_script_json(host_nonce)
        out: list[str] = [self.segments[0]]
        for idx, slot in enumerate(self.slots):
            if slot == "frame":
                out.append(encoded_frame)
            elif slot == "host":
                out.append(encoded_host)
            else:
                raise ValueError(f"Unknown slot {slot!r}")
            out.append(self.segments[idx + 1])
        return "".join(out)

    def render_with_placeholders(self) -> str:
        """Return template HTML containing placeholders ONLY in the bootstrap script."""
        out: list[str] = [self.segments[0]]
        for idx, slot in enumerate(self.slots):
            if slot == "frame":
                out.append(f'"{FRAME_NONCE_PLACEHOLDER}"')
            elif slot == "host":
                out.append(f'"{HOST_NONCE_PLACEHOLDER}"')
            out.append(self.segments[idx + 1])
        return "".join(out)


def _build_bootstrap_segments(
    *,
    meta: dict[str, Any],
    initial_state: dict[str, Any],
    initial_media: list[dict[str, Any]] | None = None,
    parent_origin: str,
    media_token: str | None = None,
    media_token_expires_at: int | None = None,
) -> tuple[tuple[str, str, str], tuple[str, str]]:
    """Build JSON bootstrap ``<script>`` with structured slots for frame & host nonces."""
    payload = {
        "parentOrigin": parent_origin,
        "mediaToken": media_token or "",
        "mediaTokenExpiresAt": int(media_token_expires_at) if media_token_expires_at else 0,
        "meta": meta,
        "state": initial_state,
        "media": initial_media if isinstance(initial_media, list) else [],
    }
    base_json = escape_script_json(payload)
    rest = base_json[1:]
    seg0 = '<script id="la-bootstrap" type="application/json">{"frameNonce":'
    seg1 = ',"hostNonce":'
    seg2 = f",{rest}</script>"
    return (seg0, seg1, seg2), ("frame", "host")


def _safe_inline_script_text(js_source: str) -> str:
    """Prevent accidental ``</script>`` termination inside trusted inline SDK JS."""
    return js_source.replace("</script", "<\\/script").replace("</SCRIPT", "<\\/SCRIPT")


def _safe_inline_style_text(css_source: str) -> str:
    return css_source.replace("</style", "<\\/style").replace("</STYLE", "<\\/STYLE")


def _assemble_srcdoc_template(
    author_html: str,
    *,
    public_origin: str,
    artifact_id: str,
    version: int,
    options: SrcdocOptions,
) -> SrcdocTemplate:
    """Shared structural ``srcdoc`` template builder for public sandbox entrypoints."""
    origin = origin_of(public_origin)
    safe_aid = _validated_artifact_id(artifact_id)
    if safe_aid is None:
        raise ValueError("Invalid artifact_id")

    title = options.get("title", "")
    libraries = options.get("libraries")
    initial_state = options.get("initial_state")
    initial_media = options.get("initial_media")
    state_revision = options.get("state_revision", 0)
    push_mode = options.get("push_mode", "explicit_submit")
    debounce_ms = options.get("debounce_ms", 2000)
    state_schema_version = options.get("state_schema_version", 1)
    theme = options.get("theme", "dark")
    vendor_dir = options.get("vendor_dir")
    media_token: str | None = options.get("media_token") or None
    media_token_expires_at = options.get("media_token_expires_at")

    manifest = load_vendor_manifest(vendor_dir)

    parser = _StructuralArtifactParser(
        public_origin=origin,
        manifest=manifest,
        artifact_id=safe_aid,
        media_token=media_token,
    )
    parser.feed(author_html or "")
    parser.close()

    csp_content = sandbox_csp_meta_content(origin, artifact_id=safe_aid)
    csp_meta = f'<meta http-equiv="Content-Security-Policy" content="{html.escape(csp_content, quote=True)}">'

    theme_css = _safe_inline_style_text(_read_sdk_file("artifact-theme.css"))
    activity_js = _safe_inline_script_text(_read_sdk_file("artifact-bridge-activity.js"))
    bridge_js = _safe_inline_script_text(_read_sdk_file("artifact-bridge.js"))

    meta_payload = {
        "artifactId": safe_aid,
        "version": int(version),
        "title": title,
        "pushMode": push_mode,
        "debounceMs": int(debounce_ms),
        "stateSchemaVersion": int(state_schema_version),
        "stateRevision": int(state_revision),
        "sdkVersion": SDK_VERSION,
        "theme": theme if theme in {"light", "dark"} else "dark",
    }

    (b0, b1, b2), slots = _build_bootstrap_segments(
        meta=meta_payload,
        initial_state=initial_state if isinstance(initial_state, dict) else {},
        initial_media=initial_media if isinstance(initial_media, list) else [],
        parent_origin=origin,
        media_token=media_token,
        media_token_expires_at=media_token_expires_at,
    )

    # Inject declared vendor libraries that were not already referenced via /vendor/...
    vendor_script_tags: list[str] = []
    for lib in libraries or []:
        alias = lib.strip().lower()
        if alias in parser.used_vendor_aliases:
            continue
        asset = manifest.libraries.get(alias)
        if asset is None or not asset.filename:
            continue
        src = html.escape(f"{origin}/vendor/{asset.filename}", quote=True)
        vendor_script_tags.append(f'<script src="{src}" crossorigin="anonymous"></script>')
        parser.used_vendor_aliases.add(alias)

    html_open_attrs = parser.html_attrs[:]
    if not any(k.lower() == "data-theme" for k, _ in html_open_attrs):
        html_open_attrs.append(("data-theme", meta_payload["theme"]))

    # IMPORTANT: csp_meta is strictly the VERY FIRST child of <head>, followed
    # immediately by x-dns-prefetch-control, charset, viewport, theme CSS,
    # bootstrap JSON (with nonce slots), SDK script, declared vendor scripts,
    # author head tags (no scripts/comments), and deferred head scripts.
    prefix_before_bootstrap = (
        "<!DOCTYPE html>"
        f"{_serialize_start_tag('html', html_open_attrs)}"
        "<head>"
        f"{csp_meta}"
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        f'<style data-la-theme="1">{theme_css}</style>'
        f"{b0}"
    )

    after_bootstrap = (
        f"{b2}"
        f'<script data-la-sdk="1">{activity_js}\n{bridge_js}</script>'
        f"{''.join(vendor_script_tags)}"
        f"{''.join(parser.head_parts)}"
        f"{''.join(parser.deferred_head_scripts)}"
        "</head>"
        f"{_serialize_start_tag('body', parser.body_attrs)}"
        f"{''.join(parser.body_parts)}"
        "</body>"
        "</html>"
    )

    return SrcdocTemplate(
        segments=(prefix_before_bootstrap, b1, after_bootstrap),
        slots=slots,
    )


def build_srcdoc_template(
    author_html: str,
    *,
    public_origin: str,
    artifact_id: str,
    version: int,
    **options: Unpack[SrcdocOptions],
) -> SrcdocTemplate:
    """Assemble a sandboxed ``srcdoc`` template structurally without regexes."""
    return _assemble_srcdoc_template(
        author_html,
        public_origin=public_origin,
        artifact_id=artifact_id,
        version=version,
        options=options,
    )


def assemble_srcdoc(
    author_html: str,
    *,
    public_origin: str,
    artifact_id: str,
    version: int,
    frame_nonce: str | None = None,
    host_nonce: str | None = None,
    **options: Unpack[SrcdocOptions],
) -> str:
    """Convenience wrapper returning the assembled ``srcdoc`` HTML string.

    If ``frame_nonce`` and ``host_nonce`` are omitted, placeholders are placed
    strictly in the bootstrap ``<script>`` block.
    """
    template = _assemble_srcdoc_template(
        author_html,
        public_origin=public_origin,
        artifact_id=artifact_id,
        version=version,
        options=options,
    )
    if frame_nonce is None or host_nonce is None:
        return template.render_with_placeholders()
    return template.render(frame_nonce=frame_nonce, host_nonce=host_nonce)
