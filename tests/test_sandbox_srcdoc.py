"""Unit tests for structural HTML sandbox assembly, nonces, vendor rewriting, and CSP."""

from __future__ import annotations

import json
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

from local_artifacts.server.sandbox import (
    FRAME_NONCE_PLACEHOLDER,
    HOST_NONCE_PLACEHOLDER,
    assemble_srcdoc,
    build_srcdoc_template,
    load_vendor_manifest,
    parent_csp_header,
    sandbox_csp_meta_content,
)


class _HeadInspector(HTMLParser):
    """Minimal HTMLParser helper to inspect <head> children and attributes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.head_tags: list[tuple[str, dict[str, str | None]]] = []
        self.all_tags: list[tuple[str, dict[str, str | None]]] = []
        self.bootstrap_json: str | None = None
        self._in_bootstrap = False
        self.script_order: list[str] = []
        self._in_script = False
        self._script_label = ""
        self._script_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): v for k, v in attrs}
        low = tag.lower()
        self.all_tags.append((low, attr_map))
        if low == "head":
            self.in_head = True
            return
        if self.in_head:
            self.head_tags.append((low, attr_map))
        if low == "script":
            self._in_script = True
            self._script_buf = []
            if attr_map.get("id") == "la-bootstrap":
                self._in_bootstrap = True
                self._script_label = "bootstrap"
            elif attr_map.get("data-la-sdk"):
                self._script_label = "sdk"
            elif attr_map.get("src"):
                self._script_label = f"src:{attr_map['src']}"
            else:
                self._script_label = "inline-author"

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._script_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "head":
            self.in_head = False
        if low == "script" and self._in_script:
            content = "".join(self._script_buf)
            if self._in_bootstrap:
                self.bootstrap_json = content
                self._in_bootstrap = False
            label = self._script_label
            if label == "inline-author" and content.strip():
                label = f"author:{content.strip()[:24]}"
            self.script_order.append(label)
            self._in_script = False


def test_csp_meta_is_very_first_head_child_and_exact() -> None:
    origin = "https://artifacts.example.ts.net"
    srcdoc = assemble_srcdoc(
        "<!DOCTYPE html><html><head><title>Demo</title></head><body><p>Hi</p></body></html>",
        public_origin=origin,
        artifact_id="art_1",
        version=1,
        frame_nonce="fn-123",
        host_nonce="hn-456",
        title="Demo",
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)

    assert inspector.head_tags, "Expected <head> child tags"
    first_tag, first_attrs = inspector.head_tags[0]
    assert first_tag == "meta"
    assert first_attrs["http-equiv"] == "Content-Security-Policy"
    assert first_attrs["content"] == sandbox_csp_meta_content(origin)
    expected = (
        "default-src 'none'; "
        f"script-src 'unsafe-inline' {origin}/vendor/; "
        f"style-src 'unsafe-inline' {origin}/vendor/; "
        f"img-src data: blob: {origin}/vendor/; "
        f"font-src data: {origin}/vendor/; "
        "media-src data: blob:; "
        "connect-src 'none'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )
    assert first_attrs["content"] == expected


def test_strips_base_and_author_csp_and_handles_duplicate_head() -> None:
    origin = "https://artifacts.example.ts.net"
    author_html = (
        "<html>"
        '<head><base href="https://evil.example/"><meta http-equiv="Content-Security-Policy" content="default-src *"></head>'
        '<head><META HTTP-EQUIV="content-security-policy" content="connect-src *"><title>Twice</title></head>'
        '<body><base href="https://evil2.example/"><p>Content</p></body>'
        "</html>"
    )
    srcdoc = assemble_srcdoc(
        author_html,
        public_origin=origin,
        artifact_id="art_dup",
        version=2,
        frame_nonce="fn",
        host_nonce="hn",
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)

    assert not any(tag == "base" for tag, _ in inspector.all_tags)
    csp_metas = [
        attrs
        for tag, attrs in inspector.all_tags
        if tag == "meta" and (attrs.get("http-equiv") or "").lower() == "content-security-policy"
    ]
    assert len(csp_metas) == 1
    assert csp_metas[0]["content"] == sandbox_csp_meta_content(origin)
    assert any(tag == "title" for tag, _ in inspector.head_tags)


def test_fragment_input_and_author_head_script_deferred_after_bootstrap() -> None:
    origin = "https://artifacts.example.ts.net"
    srcdoc = assemble_srcdoc(
        "<head><script>window.EARLY = true;</script></head><div id='app'>Hello</div><script>window.LATE = true;</script>",
        public_origin=origin,
        artifact_id="art_frag",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
        libraries=["chartjs"],
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)

    assert inspector.script_order[0] == "bootstrap"
    assert inspector.script_order[1] == "sdk"
    assert inspector.script_order[2].startswith(f"src:{origin}/vendor/chart.umd.")
    assert inspector.script_order[3].startswith("author:window.EARLY")
    assert inspector.script_order[4].startswith("author:window.LATE")


def test_script_breakout_in_state_and_title_is_escaped() -> None:
    evil = "</script><script>alert(1)</script>&\u2028\u2029"
    srcdoc = assemble_srcdoc(
        "<p>Safe</p>",
        public_origin="https://artifacts.example.ts.net",
        artifact_id="art_xss",
        version=1,
        frame_nonce="fn_abc",
        host_nonce="hn_xyz",
        title=evil,
        initial_state={"note": evil, "nested": {"k": "</SCRIPT>"}},
    )
    assert "</script><script>alert(1)" not in srcdoc
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert inspector.bootstrap_json is not None
    parsed = json.loads(inspector.bootstrap_json)
    assert parsed["meta"]["title"] == evil
    assert parsed["state"]["note"] == evil
    assert parsed["frameNonce"] == "fn_abc"
    assert parsed["hostNonce"] == "hn_xyz"


def test_nonce_placeholders_do_not_replace_author_text() -> None:
    author_html = (
        f"<p>Literal tokens: {FRAME_NONCE_PLACEHOLDER} and {HOST_NONCE_PLACEHOLDER}</p>"
        f'<input value="{FRAME_NONCE_PLACEHOLDER}">'
    )
    template = build_srcdoc_template(
        author_html,
        public_origin="https://artifacts.example.ts.net",
        artifact_id="art_ph",
        version=1,
    )
    with_placeholders = template.render_with_placeholders()
    # 2 in bootstrap + 3 in author HTML
    assert with_placeholders.count(FRAME_NONCE_PLACEHOLDER) == 3
    assert with_placeholders.count(HOST_NONCE_PLACEHOLDER) == 2

    rendered = template.render(frame_nonce="REAL_FRAME_123", host_nonce="REAL_HOST_456")
    # Author HTML text MUST remain untouched!
    assert f"Literal tokens: {FRAME_NONCE_PLACEHOLDER} and {HOST_NONCE_PLACEHOLDER}" in rendered
    assert f'value="{FRAME_NONCE_PLACEHOLDER}"' in rendered
    # Live nonces appear strictly inside bootstrap JSON
    inspector = _HeadInspector()
    inspector.feed(rendered)
    assert inspector.bootstrap_json is not None
    boot = json.loads(inspector.bootstrap_json)
    assert boot["frameNonce"] == "REAL_FRAME_123"
    assert boot["hostNonce"] == "REAL_HOST_456"


def test_vendor_relative_path_rewritten_with_crossorigin() -> None:
    origin = "https://artifacts.example.ts.net"
    manifest = load_vendor_manifest()
    chart_file = manifest.libraries["chartjs"].filename
    srcdoc = assemble_srcdoc(
        '<head><script src="/vendor/chartjs.js"></script></head><canvas id="c"></canvas>',
        public_origin=origin,
        artifact_id="art_vendor",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
        libraries=["chartjs"],
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    vendor_scripts = [
        attrs
        for tag, attrs in inspector.all_tags
        if tag == "script" and (attrs.get("src") or "").startswith(f"{origin}/vendor/")
    ]
    # Should NOT duplicate chartjs script when already referenced via /vendor/chartjs.js
    assert len(vendor_scripts) == 1
    assert vendor_scripts[0]["src"] == f"{origin}/vendor/{chart_file}"
    assert vendor_scripts[0]["crossorigin"] == "anonymous"


def test_parent_csp_header_allows_srcdoc_and_locks_ancestors() -> None:
    origin = "https://artifacts.example.ts.net"
    csp = parent_csp_header(origin)
    assert "'unsafe-inline'" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "form-action 'self'" in csp
    assert "object-src 'none'" in csp
    assert f"{origin}/vendor/" in csp


def test_vendor_bundler_verify_offline_passes() -> None:
    script = Path(__file__).resolve().parent.parent / "scripts" / "bundle_vendor.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--verify"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "Vendor verification passed" in proc.stdout


def test_script_inside_title_and_noscript_not_deferred() -> None:
    origin = "https://artifacts.example.ts.net"
    author_html = (
        "<html><head>"
        "<title>Demo <script>alert(1)</script></title>"
        "<noscript><script>window.NO=1;</script></noscript>"
        "<script>window.REAL=1;</script>"
        "</head><body><p>Body</p></body></html>"
    )
    srcdoc = assemble_srcdoc(
        author_html,
        public_origin=origin,
        artifact_id="art_noscript",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    # The only deferred author script should be window.REAL=1 (after bootstrap + sdk)
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert inspector.script_order[0] == "bootstrap"
    assert inspector.script_order[1] == "sdk"
    # Verify <noscript> still wraps its script tag before the deferred window.REAL script
    ns_pos = srcdoc.index("<noscript>")
    real_pos = srcdoc.index("window.REAL=1")
    assert ns_pos < real_pos


def test_self_closing_head_script_expanded_and_deferred() -> None:
    origin = "https://artifacts.example.ts.net"
    manifest = load_vendor_manifest()
    chart_file = manifest.libraries["chartjs"].filename
    srcdoc = assemble_srcdoc(
        '<head><script src="/vendor/chartjs.js" /></head><canvas id="c"></canvas>',
        public_origin=origin,
        artifact_id="art_sc",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    expected_tag = f'<script src="{origin}/vendor/{chart_file}" crossorigin="anonymous"></script>'
    assert expected_tag in srcdoc
    assert srcdoc.index('data-la-sdk="1"') < srcdoc.index(expected_tag)


def test_vendor_manifest_legacy_paths_deduplicated() -> None:
    manifest = load_vendor_manifest()
    for alias, asset in manifest.libraries.items():
        assert len(asset.legacy_paths) == len(set(asset.legacy_paths)), (
            f"Duplicate legacy_paths for {alias}: {asset.legacy_paths}"
        )
