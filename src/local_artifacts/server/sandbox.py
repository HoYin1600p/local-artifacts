"""Structural HTML sandbox assembler, vendor manifest loader, and CSP helpers.

All HTML assembly uses Python's standard-library :mod:`html.parser` — no regex
rewriting of HTML tags or global string replacement across author markup.

Nonce placeholders (``__LA_FRAME_NONCE__`` and ``__LA_HOST_NONCE__``) exist
only inside the generated bootstrap ``<script>`` segment and are substituted by
joining structured parts, never by calling ``str.replace`` over author HTML.
"""

from __future__ import annotations

import html
import importlib.resources as importlib_resources
import json
from dataclasses import dataclass, field
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from local_artifacts.core.config import origin_of
from local_artifacts.core.constants import SDK_VERSION
from local_artifacts.core.security import escape_script_json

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
_RAW_TEXT_TAGS = frozenset({"script", "style", "textarea", "title"})
_VENDOR_URL_ATTRS = frozenset({"src", "href"})

_SERVER_DIR = Path(__file__).resolve().parent
_STATIC_DIR = _SERVER_DIR / "static"
_SDK_DIR = _STATIC_DIR / "sdk"
_VENDOR_DIR = _SERVER_DIR.parent / "resources" / "vendor"


@dataclass(frozen=True)
class VendorAsset:
    alias: str
    display_name: str
    version: str
    filename: str
    sha256: str
    license: str
    source_url: str
    global_symbol: str
    legacy_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class VendorManifest:
    manifest_version: int
    libraries: dict[str, VendorAsset]
    vendor_dir: Path
    _by_filename: dict[str, VendorAsset] = field(repr=False)
    _by_path: dict[str, VendorAsset] = field(repr=False)

    def resolve_vendor_path(self, raw_url: str) -> VendorAsset | None:
        """Resolve a relative ``/vendor/...`` URL to an allowlisted asset, if any."""
        parsed = urlsplit(raw_url.strip())
        if parsed.scheme or parsed.netloc:
            return None
        path = parsed.path
        if not path.startswith("/vendor/"):
            return None
        if ".." in path or "\\" in path:
            return None
        exact = self._by_path.get(path.lower())
        if exact is not None:
            return exact
        filename = path[len("/vendor/") :]
        return self._by_filename.get(filename.lower())

    def get_filename(self, filename: str) -> Path | None:
        """Return safe disk path ONLY for allowlisted content-addressed filenames."""
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        asset = self._by_filename.get(filename.lower())
        if asset is None or asset.filename != filename:
            return None
        candidate = (self.vendor_dir / asset.filename).resolve()
        if candidate.parent != self.vendor_dir.resolve() or not candidate.is_file():
            return None
        return candidate


def _locate_vendor_dir() -> Path:
    try:
        ref = importlib_resources.files("local_artifacts.resources").joinpath("vendor")
        path = Path(str(ref))
        if (path / "vendor-manifest.json").is_file():
            return path
    except (ModuleNotFoundError, FileNotFoundError, OSError):
        pass
    return _VENDOR_DIR


@lru_cache(maxsize=4)
def load_vendor_manifest(vendor_dir: str | None = None) -> VendorManifest:
    """Load and index ``vendor-manifest.json`` from package resources or path."""
    resolved_dir = Path(vendor_dir) if vendor_dir else _locate_vendor_dir()
    manifest_path = resolved_dir / "vendor-manifest.json"
    if not manifest_path.is_file():
        return VendorManifest(
            manifest_version=0,
            libraries={},
            vendor_dir=resolved_dir,
            _by_filename={},
            _by_path={},
        )
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    libraries: dict[str, VendorAsset] = {}
    by_filename: dict[str, VendorAsset] = {}
    by_path: dict[str, VendorAsset] = {}

    for alias, entry in (raw.get("libraries") or {}).items():
        legacy = tuple(str(p) for p in entry.get("legacy_paths", ()))
        asset = VendorAsset(
            alias=str(alias).lower(),
            display_name=str(entry.get("display_name", alias)),
            version=str(entry.get("version", "")),
            filename=str(entry.get("filename", "")),
            sha256=str(entry.get("sha256", "")),
            license=str(entry.get("license", "")),
            source_url=str(entry.get("source_url", "")),
            global_symbol=str(entry.get("global_symbol", "")),
            legacy_paths=legacy,
        )
        libraries[asset.alias] = asset
        if asset.filename:
            by_filename[asset.filename.lower()] = asset
            by_path[f"/vendor/{asset.filename}".lower()] = asset
        for lp in legacy:
            by_path[lp.lower()] = asset

    return VendorManifest(
        manifest_version=int(raw.get("manifest_version", 1)),
        libraries=libraries,
        vendor_dir=resolved_dir,
        _by_filename=by_filename,
        _by_path=by_path,
    )


def clear_caches() -> None:
    """Reset cached vendor manifest and SDK assets (useful in tests)."""
    load_vendor_manifest.cache_clear()
    _read_sdk_file.cache_clear()


@lru_cache(maxsize=8)
def _read_sdk_file(filename: str) -> str:
    return (_SDK_DIR / filename).read_text(encoding="utf-8")


def sandbox_csp_meta_content(public_origin: str) -> str:
    """Return the exact strict CSP injected as the first child of iframe ``<head>``."""
    origin = origin_of(public_origin)
    vendor = f"{origin}/vendor/"
    return (
        "default-src 'none'; "
        f"script-src 'unsafe-inline' {vendor}; "
        f"style-src 'unsafe-inline' {vendor}; "
        f"img-src data: blob: {vendor}; "
        f"font-src data: {vendor}; "
        "media-src data: blob:; "
        "connect-src 'none'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )


def parent_csp_header(public_origin: str) -> str:
    """Build parent document ``Content-Security-Policy`` compatible with ``srcdoc``.

    IMPORTANT: Browsers enforce the intersection of the parent document's CSP and
    an ``<iframe srcdoc>`` child document's CSP (child ``srcdoc`` inherits parent
    CSP). Therefore, the parent header intentionally allows ``'unsafe-inline'``
    for scripts and styles so inline scripts/styles inside sandboxed ``srcdoc``
    artifacts continue to execute, while keeping the parent shell tightly locked
    down on ``connect-src 'self'``, ``frame-ancestors 'none'``, ``base-uri 'self'``,
    ``form-action 'self'``, and ``object-src 'none'``. Inside the child ``srcdoc``,
    the injected ``<meta http-equiv="Content-Security-Policy">`` further restricts
    ``connect-src 'none'``, ``frame-src 'none'``, ``base-uri 'none'``, and
    ``form-action 'none'``.
    """
    origin = origin_of(public_origin)
    vendor = f"{origin}/vendor/"
    return (
        "default-src 'self'; "
        f"script-src 'self' 'unsafe-inline' {vendor}; "
        f"style-src 'self' 'unsafe-inline' {vendor}; "
        f"img-src 'self' data: blob: {vendor}; "
        f"font-src 'self' data: {vendor}; "
        "media-src 'self' data: blob:; "
        "connect-src 'self'; "
        "frame-src 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )


def _format_attr(name: str, value: str | None) -> str:
    if value is None:
        return f" {name}"
    return f' {name}="{html.escape(value, quote=True)}"'


def _serialize_start_tag(tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool = False) -> str:
    attr_str = "".join(_format_attr(k, v) for k, v in attrs)
    if self_closing:
        return f"<{tag}{attr_str} />"
    return f"<{tag}{attr_str}>"


def _rewrite_attrs(
    tag: str,
    attrs: list[tuple[str, str | None]],
    *,
    public_origin: str,
    manifest: VendorManifest,
    used_vendor_aliases: set[str],
) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    rewrote_vendor = False
    has_crossorigin = False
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
        out.append((name, value))
    if rewrote_vendor and not has_crossorigin and tag in {"script", "link"}:
        out.append(("crossorigin", "anonymous"))
    return out


def _is_csp_meta(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        if name.lower() == "http-equiv" and (value or "").strip().lower() == "content-security-policy":
            return True
    return False


class _StructuralArtifactParser(HTMLParser):
    """Parse arbitrary HTML documents or fragments into separated head/body streams.

    - Strips ``<base>`` tags completely.
    - Strips author ``<meta http-equiv="Content-Security-Policy">`` tags.
    - Handles missing or duplicate ``<html>``, ``<head>``, and ``<body>`` tags.
    - Rewrites relative ``/vendor/...`` URLs to content-addressed absolute URLs
      with ``crossorigin="anonymous"``.
    - Moves any ``<script>`` found inside ``<head>`` into ``deferred_head_scripts``
      so NO author script can ever run before our CSP meta, theme CSS, bootstrap
      payload, SDK, and declared vendor libraries.
    """

    def __init__(self, *, public_origin: str, manifest: VendorManifest) -> None:
        super().__init__(convert_charrefs=False)
        self.public_origin = public_origin
        self.manifest = manifest
        self.html_attrs: list[tuple[str, str | None]] = []
        self.body_attrs: list[tuple[str, str | None]] = []
        self._seen_html = False
        self._seen_body = False
        self._in_head = False
        self._in_body = False
        self._head_depth = 0
        self._script_in_head_depth = 0
        self._noscript_depth = 0
        self._raw_tag_stack: list[str] = []
        self.head_parts: list[str] = []
        self.deferred_head_scripts: list[str] = []
        self.body_parts: list[str] = []
        self.used_vendor_aliases: set[str] = set()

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

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low == "html":
            if not self._seen_html:
                self._seen_html = True
                self.html_attrs = list(attrs)
            return
        if low == "head":
            self._head_depth += 1
            if not self._in_body:
                self._in_head = True
            return
        if low == "body":
            self._in_head = False
            self._head_depth = 0
            self._in_body = True
            if not self._seen_body:
                self._seen_body = True
                self.body_attrs = list(attrs)
            return
        if low == "base":
            # Always strip <base> to prevent relative URL hijacking.
            return
        if low == "meta" and _is_csp_meta(attrs):
            # Always strip author CSP meta so ours is authoritative and first.
            return

        rewritten = _rewrite_attrs(
            low,
            attrs,
            public_origin=self.public_origin,
            manifest=self.manifest,
            used_vendor_aliases=self.used_vendor_aliases,
        )
        serialized = _serialize_start_tag(tag, rewritten, self_closing=False)

        if self._in_head and not self._in_body:
            if low == "noscript":
                self._noscript_depth += 1
                self.head_parts.append(serialized)
                return
            if low == "script" and self._noscript_depth == 0 and not any(
                t in {"title", "textarea"} for t in self._raw_tag_stack
            ):
                self._script_in_head_depth += 1
                self._raw_tag_stack.append(low)
                self.deferred_head_scripts.append(serialized)
                return
            if low in _HEAD_ALLOWED_TAGS or self._noscript_depth > 0 or any(
                t in {"title", "textarea"} for t in self._raw_tag_stack
            ):
                if low in _RAW_TEXT_TAGS:
                    self._raw_tag_stack.append(low)
                self.head_parts.append(serialized)
                return
            # Fragment / malformed HTML placed a body element before </head>; move it to body.
            self._in_head = False
            self._in_body = True
            if low in _RAW_TEXT_TAGS:
                self._raw_tag_stack.append(low)
            self.body_parts.append(serialized)
            return

        if low in _RAW_TEXT_TAGS:
            self._raw_tag_stack.append(low)
        self.body_parts.append(serialized)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in {"base", "html", "head", "body"}:
            return
        if low == "meta" and _is_csp_meta(attrs):
            return
        rewritten = _rewrite_attrs(
            low,
            attrs,
            public_origin=self.public_origin,
            manifest=self.manifest,
            used_vendor_aliases=self.used_vendor_aliases,
        )
        # HTML5 has no self-closing <script/>; expand it to <script></script>.
        if low == "script" and not any(t in {"title", "textarea"} for t in self._raw_tag_stack):
            expanded = f"{_serialize_start_tag(tag, rewritten, self_closing=False)}</{tag}>"
            if self._in_head and not self._in_body and self._noscript_depth == 0:
                self.deferred_head_scripts.append(expanded)
            elif self._in_head and not self._in_body:
                self.head_parts.append(expanded)
            else:
                self.body_parts.append(expanded)
            return
        serialized = _serialize_start_tag(tag, rewritten, self_closing=True)
        if self._in_head and not self._in_body and (low in _HEAD_ALLOWED_TAGS or self._noscript_depth > 0):
            self.head_parts.append(serialized)
        else:
            self.body_parts.append(serialized)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in {"html", "body", "base"}:
            return
        if low == "head":
            if self._head_depth > 0:
                self._head_depth -= 1
            if self._head_depth == 0:
                self._in_head = False
            return
        if low in _VOID_ELEMENTS:
            return
        if self._raw_tag_stack and self._raw_tag_stack[-1] == low:
            self._raw_tag_stack.pop()
        if low == "noscript" and self._noscript_depth > 0:
            self._noscript_depth -= 1
            if self._in_head and not self._in_body:
                self.head_parts.append(f"</{tag}>")
            else:
                self.body_parts.append(f"</{tag}>")
            return
        if low == "script" and self._script_in_head_depth > 0:
            self.deferred_head_scripts.append(f"</{tag}>")
            self._script_in_head_depth -= 1
            return
        if self._in_head and not self._in_body and (
            low in _HEAD_ALLOWED_TAGS or self._noscript_depth > 0
        ):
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
        # Strip surrounding JSON quotes because the template embeds tokens inside JSON strings
        # or directly as complete JSON string literals (we emit complete literal slots!).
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
    parent_origin: str,
) -> tuple[tuple[str, str, str], tuple[str, str]]:
    """Build JSON bootstrap ``<script>`` with structured slots for frame & host nonces."""
    payload = {
        "parentOrigin": parent_origin,
        "meta": meta,
        "state": initial_state,
    }
    # escape_script_json outputs a JSON object string starting with "{" and ending with "}"
    # with all <, >, &, U+2028, U+2029 escaped safely.
    base_json = escape_script_json(payload)
    # Splice frameNonce and hostNonce fields cleanly right after opening "{".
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


def build_srcdoc_template(
    author_html: str,
    *,
    public_origin: str,
    artifact_id: str,
    version: int,
    title: str = "",
    libraries: list[str] | None = None,
    initial_state: dict[str, Any] | None = None,
    state_revision: int = 0,
    push_mode: str = "explicit_submit",
    debounce_ms: int = 2000,
    state_schema_version: int = 1,
    theme: str = "dark",
    vendor_dir: str | None = None,
) -> SrcdocTemplate:
    """Assemble a sandboxed ``srcdoc`` template structurally without regexes."""
    origin = origin_of(public_origin)
    manifest = load_vendor_manifest(vendor_dir)

    parser = _StructuralArtifactParser(public_origin=origin, manifest=manifest)
    parser.feed(author_html or "")
    parser.close()

    csp_content = sandbox_csp_meta_content(origin)
    csp_meta = f'<meta http-equiv="Content-Security-Policy" content="{html.escape(csp_content, quote=True)}">'

    theme_css = _safe_inline_style_text(_read_sdk_file("artifact-theme.css"))
    bridge_js = _safe_inline_script_text(_read_sdk_file("artifact-bridge.js"))

    meta_payload = {
        "artifactId": artifact_id,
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
        parent_origin=origin,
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
    # immediately by theme CSS, bootstrap JSON (with nonce slots), SDK script,
    # declared vendor scripts, author head tags (no scripts), and deferred head
    # scripts (always after bootstrap + SDK + vendor!).
    prefix_before_bootstrap = (
        "<!DOCTYPE html>"
        f"{_serialize_start_tag('html', html_open_attrs)}"
        "<head>"
        f"{csp_meta}"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        f'<style data-la-theme="1">{theme_css}</style>'
        f"{b0}"
    )

    after_bootstrap = (
        f"{b2}"
        f'<script data-la-sdk="1">{bridge_js}</script>'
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


def assemble_srcdoc(
    author_html: str,
    *,
    public_origin: str,
    artifact_id: str,
    version: int,
    frame_nonce: str | None = None,
    host_nonce: str | None = None,
    title: str = "",
    libraries: list[str] | None = None,
    initial_state: dict[str, Any] | None = None,
    state_revision: int = 0,
    push_mode: str = "explicit_submit",
    debounce_ms: int = 2000,
    state_schema_version: int = 1,
    theme: str = "dark",
    vendor_dir: str | None = None,
) -> str:
    """Convenience wrapper returning the assembled ``srcdoc`` HTML string.

    If ``frame_nonce`` and ``host_nonce`` are omitted, placeholders are placed
    strictly in the bootstrap ``<script>`` block.
    """
    template = build_srcdoc_template(
        author_html,
        public_origin=public_origin,
        artifact_id=artifact_id,
        version=version,
        title=title,
        libraries=libraries,
        initial_state=initial_state,
        state_revision=state_revision,
        push_mode=push_mode,
        debounce_ms=debounce_ms,
        state_schema_version=state_schema_version,
        theme=theme,
        vendor_dir=vendor_dir,
    )
    if frame_nonce is None or host_nonce is None:
        return template.render_with_placeholders()
    return template.render(frame_nonce=frame_nonce, host_nonce=host_nonce)
