"""Unit tests for structural HTML sandbox assembly, nonces, vendor rewriting, and CSP."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

from local_artifacts.server.sandbox import (
    FRAME_NONCE_PLACEHOLDER,
    HOST_NONCE_PLACEHOLDER,
    SrcdocOptions,
    _StructuralArtifactParser,
    assemble_srcdoc,
    build_srcdoc_template,
    load_vendor_manifest,
    parent_csp_header,
    rewrite_media_url,
    rewrite_srcset,
    sandbox_csp_meta_content,
    strict_host_csp_header,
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
        self.comments: list[str] = []

    def handle_comment(self, data: str) -> None:
        self.comments.append(data)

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
    assert first_attrs["content"] == sandbox_csp_meta_content(origin, artifact_id="art_1")
    expected = (
        "default-src 'none'; "
        f"script-src 'unsafe-inline' {origin}/vendor/; "
        f"style-src 'unsafe-inline' {origin}/vendor/; "
        f"img-src data: blob: {origin}/vendor/ {origin}/media/art_1/; "
        f"font-src data: {origin}/vendor/; "
        f"media-src data: blob: {origin}/media/art_1/; "
        "connect-src 'none'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )
    assert first_attrs["content"] == expected

    # Second tag disables DNS prefetching immediately after CSP meta.
    second_tag, second_attrs = inspector.head_tags[1]
    assert second_tag == "meta"
    assert second_attrs["http-equiv"] == "x-dns-prefetch-control"
    assert second_attrs["content"] == "off"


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
    assert csp_metas[0]["content"] == sandbox_csp_meta_content(origin, artifact_id="art_dup")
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


def test_parent_and_strict_host_csp_headers() -> None:
    origin = "https://artifacts.example.ts.net"
    csp = parent_csp_header(origin)
    assert "'unsafe-inline'" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'self'" in csp
    assert "form-action 'self'" in csp
    assert "object-src 'none'" in csp
    assert f"{origin}/vendor/" in csp
    assert "/media/" not in csp

    scoped_parent = parent_csp_header(origin, artifact_id="art_media1")
    assert f"img-src 'self' data: blob: {origin}/vendor/ {origin}/media/art_media1/;" in scoped_parent
    assert f"media-src 'self' data: blob: {origin}/media/art_media1/;" in scoped_parent

    scoped_meta = sandbox_csp_meta_content(origin, artifact_id="art_media1")
    assert f"img-src data: blob: {origin}/vendor/ {origin}/media/art_media1/;" in scoped_meta
    assert f"media-src data: blob: {origin}/media/art_media1/;" in scoped_meta
    assert "connect-src 'none';" in scoped_meta

    unscoped_meta = sandbox_csp_meta_content(origin)
    assert "/media/" not in unscoped_meta

    with pytest.raises(ValueError):
        sandbox_csp_meta_content(origin, artifact_id="art_bad;script-src *")
    with pytest.raises(ValueError):
        parent_csp_header(origin, artifact_id="../escape")

    strict = strict_host_csp_header(origin)
    assert "'unsafe-inline'" not in strict
    assert "script-src 'self'" in strict
    assert "style-src 'self'" in strict
    assert "frame-src 'none'" in strict
    assert "frame-ancestors 'none'" in strict


def test_html5_desync_hardening_title_textarea_svg_and_comments() -> None:
    origin = "https://artifacts.example.ts.net"
    cases = [
        '<head><title><style></title><base href="https://evil.example/"></style></head><p>ok</p>',
        '<textarea><style></textarea><base href="https://evil.example/"></style>',
        '<svg><style><div><base href="https://evil.example/"></style></svg>',
        '<!-- bang --!><base href="https://evil.example/"><!-->',
        '<!--><base href="https://evil.example/">-->',
    ]
    for author_html in cases:
        srcdoc = assemble_srcdoc(
            author_html,
            public_origin=origin,
            artifact_id="art_desync",
            version=1,
            frame_nonce="fn",
            host_nonce="hn",
        )
        assert "<base" not in srcdoc.lower(), f"Leaked <base> for payload: {author_html!r}"
        assert "--!>" not in srcdoc, f"Leaked bang comment terminator for payload: {author_html!r}"

    # Raw-text tags xmp/iframe/noembed/noframes must not desync into nested <style>.
    for raw_tag in ("xmp", "iframe", "noembed", "noframes"):
        payload = (
            f'<{raw_tag}><style></{raw_tag}>'
            '<meta http-equiv="refresh" content="0;url=https://attacker.example/leak">'
            '<link rel="dns-prefetch" href="//exfil.attacker.example"></style>'
        )
        srcdoc_raw = assemble_srcdoc(
            payload,
            public_origin=origin,
            artifact_id="art_raw",
            version=1,
            frame_nonce="fn",
            host_nonce="hn",
        )
        assert 'http-equiv="refresh"' not in srcdoc_raw.lower(), f"Leaked meta refresh for <{raw_tag}>"
        assert 'rel="dns-prefetch"' not in srcdoc_raw.lower(), f"Leaked dns-prefetch for <{raw_tag}>"
        assert "attacker.example" not in srcdoc_raw.lower(), f"Leaked attacker URL for <{raw_tag}>"

    # <plaintext> is stripped so it cannot swallow closing tags.
    srcdoc_pt = assemble_srcdoc(
        '<plaintext><base href="https://attacker.example/">',
        public_origin=origin,
        artifact_id="art_pt",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    assert "<plaintext" not in srcdoc_pt.lower()
    assert "<base" not in srcdoc_pt.lower()

    # Comments inside <head> are dropped completely.
    srcdoc_head_comment = assemble_srcdoc(
        "<html><head><!-- secret head comment --><title>T</title></head><body><!-- ok --><p>Hi</p></body></html>",
        public_origin=origin,
        artifact_id="art_comment",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    assert "secret head comment" not in srcdoc_head_comment
    assert "<!-- ok -->" in srcdoc_head_comment


def test_strips_meta_refresh_duplicate_viewport_and_non_vendor_links() -> None:
    origin = "https://artifacts.example.ts.net"
    author_html = (
        "<html><head>"
        '<meta http-equiv="refresh" content="0;url=https://evil.example/">'
        '<meta http-equiv="x-dns-prefetch-control" content="on">'
        '<meta name="viewport" content="width=999">'
        '<link rel="dns-prefetch" href="https://evil.example/">'
        '<link rel="preconnect" href="https://evil.example/">'
        '<link rel="preload" as="script" href="/vendor/chartjs.js">'
        '<link rel="stylesheet" href="https://evil.example/style.css">'
        "</head><body><p>Safe</p></body></html>"
    )
    srcdoc = assemble_srcdoc(
        author_html,
        public_origin=origin,
        artifact_id="art_links",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert not any(tag == "link" for tag, _ in inspector.all_tags)
    refresh_metas = [
        a for t, a in inspector.all_tags if t == "meta" and (a.get("http-equiv") or "").lower() == "refresh"
    ]
    assert not refresh_metas
    dns_metas = [
        a
        for t, a in inspector.all_tags
        if t == "meta" and (a.get("http-equiv") or "").lower() == "x-dns-prefetch-control"
    ]
    assert len(dns_metas) == 1
    assert dns_metas[0]["content"] == "off"
    viewport_metas = [
        a for t, a in inspector.all_tags if t == "meta" and (a.get("name") or "").lower() == "viewport"
    ]
    assert len(viewport_metas) == 1
    assert "viewport-fit=cover" in (viewport_metas[0]["content"] or "")


def test_html_attrs_allowlisted_and_ids_stripped_on_html_and_body() -> None:
    origin = "https://artifacts.example.ts.net"
    author_html = (
        '<html id="la-bootstrap" lang="en" dir="ltr" class="root" onclick="evil()" '
        'style="color:red" data-ok="yes" data-bad!="no">'
        '<body id="la-bootstrap" class="demo"><p>Hi</p></body></html>'
    )
    srcdoc = assemble_srcdoc(
        author_html,
        public_origin=origin,
        artifact_id="art_attrs",
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    html_tag = next(attrs for tag, attrs in inspector.all_tags if tag == "html")
    body_tag = next(attrs for tag, attrs in inspector.all_tags if tag == "body")

    assert html_tag.get("lang") == "en"
    assert html_tag.get("dir") == "ltr"
    assert html_tag.get("class") == "root"
    assert html_tag.get("data-ok") == "yes"
    assert "id" not in html_tag
    assert "onclick" not in html_tag
    assert "style" not in html_tag
    assert "data-bad!" not in html_tag

    assert "id" not in body_tag
    assert body_tag.get("class") == "demo"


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
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert inspector.script_order[0] == "bootstrap"
    assert inspector.script_order[1] == "sdk"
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


def test_static_js_files_pass_node_syntax_check_and_sdk_hardening() -> None:
    node = shutil.which("node")
    static_dir = Path(__file__).resolve().parent.parent / "src" / "local_artifacts" / "server" / "static"
    js_files = [
        static_dir / "host-common.js",
        static_dir / "host-hub.js",
        static_dir / "host-lightbox.js",
        static_dir / "host-viewer-sync.js",
        static_dir / "host-viewer-ui.js",
        static_dir / "host-viewer.js",
        static_dir / "login.js",
        static_dir / "sdk" / "artifact-bridge-activity.js",
        static_dir / "sdk" / "artifact-bridge.js",
    ]
    assert not (static_dir / "host.js").exists(), "Legacy monolithic host.js should be removed"
    for js_file in js_files:
        assert js_file.is_file(), f"Missing expected static JS file: {js_file}"
        if node:
            proc = subprocess.run(
                [node, "--check", str(js_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"node --check failed for {js_file}: {proc.stderr}"

    activity_text = (static_dir / "sdk" / "artifact-bridge-activity.js").read_text(encoding="utf-8")
    sdk_text = (static_dir / "sdk" / "artifact-bridge.js").read_text(encoding="utf-8")
    assert len(activity_text.splitlines()) < 800
    assert len(sdk_text.splitlines()) < 800
    activity_nloc = sum(
        1 for line in activity_text.splitlines() if line.strip() and not line.strip().startswith(("//", "/*", "*"))
    )
    sdk_nloc = sum(
        1 for line in sdk_text.splitlines() if line.strip() and not line.strip().startswith(("//", "/*", "*"))
    )
    assert activity_nloc < 800
    assert sdk_nloc < 800
    assert 'querySelector(\'script#la-bootstrap[type="application/json"]\')' in sdk_text
    assert "Object.create(null)" in sdk_text
    assert "event.persisted" in sdk_text
    assert "title: String(rawMeta.title" in sdk_text
    assert '"1.2.0"' in sdk_text
    assert '"1.1.0"' not in sdk_text
    assert '"1.0.0"' not in sdk_text


def test_media_url_and_whatwg_srcset_rewriting_no_crossorigin() -> None:
    origin = "https://artifacts.example.ts.net"
    aid = "art_media42"
    other_aid = "art_other99"
    mid1 = "med_0123456789abcdef"
    mid2 = "med_fedcba9876543210"
    tok = "1700003600.deadbeef"

    # Direct URL rewriting preserves other query params, replaces mt, and preserves #t=0.5.
    assert (
        rewrite_media_url(f"/media/{aid}/{mid1}.mp4?v=2&mt=old#t=0.5", origin, aid, tok)
        == f"{origin}/media/{aid}/{mid1}.mp4?v=2&mt={tok}#t=0.5"
    )
    assert (
        rewrite_media_url(f"{origin}/media/{aid}/{mid1}.png?foo=bar", origin, aid, tok)
        == f"{origin}/media/{aid}/{mid1}.png?foo=bar&mt={tok}"
    )
    # Cross-artifact, external, and invalid paths are left untouched.
    assert rewrite_media_url(f"/media/{other_aid}/{mid1}.png", origin, aid, tok) == f"/media/{other_aid}/{mid1}.png"
    assert (
        rewrite_media_url(f"https://evil.example/media/{aid}/{mid1}.png", origin, aid, tok)
        == f"https://evil.example/media/{aid}/{mid1}.png"
    )
    assert rewrite_media_url(f"/media/{aid}/not-a-media-id.svg", origin, aid, tok) == f"/media/{aid}/not-a-media-id.svg"

    # WHATWG srcset: commas inside data: URLs must NOT split candidates, and descriptors stay intact.
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    srcset_in = (
        f"{data_uri} 1x, "
        f"/media/{aid}/{mid1}.png?w=800&mt=stale 800w, "
        f"{origin}/media/{aid}/{mid2}.webp#frag 2x, "
        f"/media/{other_aid}/{mid1}.png 3x"
    )
    srcset_out = rewrite_srcset(srcset_in, origin, aid, tok)
    assert f"{data_uri} 1x," in srcset_out
    assert f"{origin}/media/{aid}/{mid1}.png?w=800&mt={tok} 800w," in srcset_out
    assert f"{origin}/media/{aid}/{mid2}.webp?mt={tok}#frag 2x," in srcset_out
    assert f"/media/{other_aid}/{mid1}.png 3x" in srcset_out

    # Trailing comma without descriptor is preserved cleanly.
    assert (
        rewrite_srcset(f"/media/{aid}/{mid1}.png, /media/{aid}/{mid2}.png 2x", origin, aid, tok)
        == f"{origin}/media/{aid}/{mid1}.png?mt={tok}, {origin}/media/{aid}/{mid2}.png?mt={tok} 2x"
    )

    author_html = (
        f'<picture><source srcset="/media/{aid}/{mid1}.webp 1x, /media/{aid}/{mid2}.webp 2x">'
        f'<img src="/media/{aid}/{mid1}.png?sz=lg" srcset="{data_uri} 1x, /media/{aid}/{mid2}.png 2x" alt="Pic"></picture>'
        f'<video src="/media/{aid}/{mid1}.mp4#t=0.5" poster="/media/{aid}/{mid2}.jpg" controls></video>'
        f'<audio src="/media/{aid}/{mid1}.mp3"></audio>'
        f'<img src="/media/{other_aid}/{mid1}.png" alt="Cross">'
        f'<script src="/vendor/chartjs.js"></script>'
    )
    srcdoc = assemble_srcdoc(
        author_html,
        public_origin=origin,
        artifact_id=aid,
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
        media_token=tok,
    )
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert inspector.bootstrap_json is not None
    boot = json.loads(inspector.bootstrap_json)
    assert boot["mediaToken"] == tok

    by_tag: dict[str, list[dict[str, str | None]]] = {}
    for tag, attrs in inspector.all_tags:
        by_tag.setdefault(tag, []).append(attrs)

    img_same, img_cross = by_tag["img"]
    assert img_same["src"] == f"{origin}/media/{aid}/{mid1}.png?sz=lg&mt={tok}"
    assert f"{data_uri} 1x," in (img_same["srcset"] or "")
    assert f"{origin}/media/{aid}/{mid2}.png?mt={tok} 2x" in (img_same["srcset"] or "")
    assert "crossorigin" not in img_same
    assert img_cross["src"] == f"/media/{other_aid}/{mid1}.png"
    assert "crossorigin" not in img_cross

    source = by_tag["source"][0]
    assert f"{origin}/media/{aid}/{mid1}.webp?mt={tok} 1x" in (source["srcset"] or "")
    assert f"{origin}/media/{aid}/{mid2}.webp?mt={tok} 2x" in (source["srcset"] or "")
    assert "crossorigin" not in source

    video = by_tag["video"][0]
    assert video["src"] == f"{origin}/media/{aid}/{mid1}.mp4?mt={tok}#t=0.5"
    assert video["poster"] == f"{origin}/media/{aid}/{mid2}.jpg?mt={tok}"
    assert "crossorigin" not in video

    audio = by_tag["audio"][0]
    assert audio["src"] == f"{origin}/media/{aid}/{mid1}.mp3?mt={tok}"
    assert "crossorigin" not in audio

    vendor_script = next(
        a for a in by_tag["script"] if (a.get("src") or "").startswith(f"{origin}/vendor/")
    )
    assert vendor_script["crossorigin"] == "anonymous"


def test_node_vm_lightbox_and_bridge_unit_tests() -> None:
    node = shutil.which("node")
    assert node, "node is required for lightbox and SDK VM tests"
    static_dir = Path(__file__).resolve().parent.parent / "src" / "local_artifacts" / "server" / "static"
    lightbox_path = (static_dir / "host-lightbox.js").as_posix()
    sdk_activity_path = (static_dir / "sdk" / "artifact-bridge-activity.js").as_posix()
    sdk_path = (static_dir / "sdk" / "artifact-bridge.js").as_posix()

    js_harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const lightboxCode = fs.readFileSync(process.env.LA_LIGHTBOX_JS, "utf8");
const sdkActivityCode = fs.readFileSync(process.env.LA_SDK_ACTIVITY_JS, "utf8");
const sdkCode = fs.readFileSync(process.env.LA_SDK_JS, "utf8");

// --- Test 1: LALightbox.validateLightboxMediaUrl + teardown ---
function makeEl(id, tag) {
  const attrs = new Map();
  const listeners = new Map();
  const classes = new Set();
  const calls = [];
  return {
    id,
    tagName: tag || "DIV",
    hidden: true,
    textContent: "",
    className: "",
    alt: "",
    calls,
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); calls.push(["setAttribute", k, String(v)]); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); calls.push(["removeAttribute", k]); },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    removeEventListener(ev, fn) {
      const arr = listeners.get(ev) || [];
      listeners.set(ev, arr.filter((x) => x !== fn));
    },
    dispatch(ev, obj) {
      for (const fn of listeners.get(ev) || []) fn(obj || { target: this, preventDefault() {} });
    },
    focus() { calls.push(["focus"]); },
    pause() { calls.push(["pause"]); },
    load() { calls.push(["load"]); },
    requestFullscreen() { calls.push(["requestFullscreen"]); return Promise.resolve(); },
    contains() { return false; },
  };
}

const origin = "https://artifacts.example.ts.net";
const aid = "art_vm1";
const mid = "med_0123456789abcdef";

const lbElements = {
  "la-lightbox": makeEl("la-lightbox"),
  "la-lightbox-counter": makeEl("la-lightbox-counter"),
  "la-lightbox-zoom": makeEl("la-lightbox-zoom", "BUTTON"),
  "la-lightbox-fullscreen": makeEl("la-lightbox-fullscreen", "BUTTON"),
  "la-lightbox-close": makeEl("la-lightbox-close", "BUTTON"),
  "la-lightbox-prev": makeEl("la-lightbox-prev", "BUTTON"),
  "la-lightbox-next": makeEl("la-lightbox-next", "BUTTON"),
  "la-lightbox-img": makeEl("la-lightbox-img", "IMG"),
  "la-lightbox-video": makeEl("la-lightbox-video", "VIDEO"),
  "la-lightbox-caption": makeEl("la-lightbox-caption"),
};
const docListeners = new Map();
const prevFocusEl = makeEl("trigger-btn", "BUTTON");
const fakeDoc = {
  body: makeEl("body", "BODY"),
  activeElement: prevFocusEl,
  fullscreenElement: null,
  getElementById(id) { return lbElements[id] || null; },
  addEventListener(ev, fn) {
    if (!docListeners.has(ev)) docListeners.set(ev, []);
    docListeners.get(ev).push(fn);
  },
  removeEventListener(ev, fn) {
    const arr = docListeners.get(ev) || [];
    docListeners.set(ev, arr.filter((x) => x !== fn));
  },
  dispatchKey(key) {
    const ev = { key, prevented: false, preventDefault() { this.prevented = true; } };
    for (const fn of docListeners.get("keydown") || []) fn(ev);
    return ev;
  },
};
const scrollCalls = [];
const fakeWin = {
  document: fakeDoc,
  location: { origin },
  scrollX: 0,
  scrollY: 120,
  scrollTo(x, y) { scrollCalls.push([x, y]); },
};
fakeWin.window = fakeWin;
vm.runInNewContext(lightboxCode, { window: fakeWin, URL, console, globalThis: fakeWin });

const validate = fakeWin.LALightbox.validateLightboxMediaUrl;
// Allowed
assert.equal(validate("data:image/png;base64,iVBORw0KGgo=", "image", aid, origin), "data:image/png;base64,iVBORw0KGgo=");
assert.equal(
  validate(`${origin}/media/${aid}/${mid}.png?mt=123.abc&v=1#frag`, "image", aid, origin),
  `/media/${aid}/${mid}.png?v=1#frag`
);
assert.equal(
  validate(`/media/${aid}/${mid}.mp4?mt=999.def#t=0.5`, "video", aid, origin),
  `/media/${aid}/${mid}.mp4#t=0.5`
);
// Rejected
assert.equal(validate("javascript:alert(1)", "image", aid, origin), "");
assert.equal(validate("data:text/html,<script>alert(1)</script>", "image", aid, origin), "");
assert.equal(validate("data:image/svg+xml,<svg/>", "image", aid, origin), "");
assert.equal(validate("data:image/png;base64,AAAA", "video", aid, origin), "");
assert.equal(validate(`https://evil.example/media/${aid}/${mid}.png`, "image", aid, origin), "");
assert.equal(validate(`/media/art_other/${mid}.png`, "image", aid, origin), "");
assert.equal(validate(`/media/${aid}/../secret.png`, "image", aid, origin), "");
assert.equal(validate(`/media/${aid}/%2e%2e/secret.png`, "image", aid, origin), "");
assert.equal(validate(`/media/${aid}/bad.svg`, "image", aid, origin), "");

const lb = fakeWin.LALightbox.create({ artifactId: aid, origin, document: fakeDoc, window: fakeWin });
assert.equal(
  lb.open({
    items: [
      { type: "video", src: `/media/${aid}/${mid}.mp4?mt=tok#t=1.2`, poster: `/media/${aid}/${mid}.jpg?mt=tok`, caption: "Clip" },
      { type: "image", src: `/media/${aid}/${mid}.png?mt=tok`, alt: "Frame" },
      { type: "image", src: "javascript:alert(1)" },
    ],
    index: 0,
  }),
  true
);
assert.equal(lb.getCount(), 2);
assert.equal(lbElements["la-lightbox"].hidden, false);
assert.equal(lbElements["la-lightbox-video"].getAttribute("src"), `/media/${aid}/${mid}.mp4#t=1.2`);
assert.equal(lbElements["la-lightbox-video"].getAttribute("poster"), `/media/${aid}/${mid}.jpg`);
assert.equal(lbElements["la-lightbox-counter"].textContent, "1 / 2");

// Direct fullscreen button works
lbElements["la-lightbox-fullscreen"].dispatch("click");
assert.ok(lbElements["la-lightbox"].calls.some((c) => c[0] === "requestFullscreen"));

// Switching from video -> image tears down video src/poster and pauses/loads
lbElements["la-lightbox-video"].calls.length = 0;
fakeDoc.dispatchKey("ArrowRight");
assert.equal(lb.getIndex(), 1);
assert.equal(lbElements["la-lightbox-img"].getAttribute("src"), `/media/${aid}/${mid}.png`);
assert.ok(lbElements["la-lightbox-video"].calls.some((c) => c[0] === "pause"));
assert.ok(lbElements["la-lightbox-video"].calls.some((c) => c[0] === "removeAttribute" && c[1] === "src"));
assert.ok(lbElements["la-lightbox-video"].calls.some((c) => c[0] === "removeAttribute" && c[1] === "poster"));
assert.ok(lbElements["la-lightbox-video"].calls.some((c) => c[0] === "load"));

// Zoom toggle via 'z'
fakeDoc.dispatchKey("z");
assert.equal(lbElements["la-lightbox-zoom"].getAttribute("aria-pressed"), "true");

// Escape closes lightbox, removes img src, restores focus and scroll
lbElements["la-lightbox-img"].calls.length = 0;
fakeDoc.dispatchKey("Escape");
assert.equal(lb.isOpen(), false);
assert.equal(lbElements["la-lightbox"].hidden, true);
assert.ok(lbElements["la-lightbox-img"].calls.some((c) => c[0] === "removeAttribute" && c[1] === "src"));
assert.ok(prevFocusEl.calls.some((c) => c[0] === "focus"));
assert.deepEqual(scrollCalls[0], [0, 120]);
lb.destroy();

// --- Test 2: ArtifactBridge SDK v1.2.0 (mediaUrl, mediaToken secrecy, openLightbox, click delegation) ---
const posted = [];
const bootData = {
  frameNonce: "fn_1",
  hostNonce: "hn_1",
  parentOrigin: origin,
  mediaToken: "1700003600.secretcap",
  meta: {
    artifactId: aid,
    version: 2,
    title: "Test",
    pushMode: "explicit_submit",
    debounceMs: 2000,
    stateSchemaVersion: 1,
    stateRevision: 0,
    theme: "dark",
  },
  state: {},
};
let bootRemoved = false;
const bootEl = {
  textContent: JSON.stringify(bootData),
  parentNode: { removeChild() { bootRemoved = true; } },
};
const sdkDocListeners = { capture: new Map(), bubble: new Map() };
const sdkWinListeners = new Map();
let groupImgs = [];
const sdkDoc = {
  readyState: "complete",
  documentElement: { setAttribute() {} },
  querySelector(sel) {
    if (sel.includes("la-bootstrap")) return bootEl;
    return null;
  },
  querySelectorAll(sel) {
    if (sel === "img[data-lightbox-group]") return groupImgs;
    return [];
  },
  addEventListener(ev, fn, useCapture) {
    const bucket = useCapture ? sdkDocListeners.capture : sdkDocListeners.bubble;
    if (!bucket.has(ev)) bucket.set(ev, []);
    bucket.get(ev).push(fn);
  },
};
const sdkWin = {
  parent: {
    postMessage(msg, targetOrigin) {
      posted.push({ msg, targetOrigin });
    },
  },
  addEventListener(ev, fn) {
    if (!sdkWinListeners.has(ev)) sdkWinListeners.set(ev, []);
    sdkWinListeners.get(ev).push(fn);
  },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
  sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
};
sdkWin.window = sdkWin;
vm.runInNewContext(sdkActivityCode + "\n" + sdkCode, {
  window: sdkWin,
  document: sdkDoc,
  TextEncoder,
  console,
  setTimeout,
  clearTimeout,
  Promise,
  Map,
  Set,
  Object,
  JSON,
  Date,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Error,
  TypeError,
});

assert.equal("__laBridgeInternals" in sdkWin, false);
const bridge = sdkWin.ArtifactBridge;
assert.equal(bootRemoved, true);
assert.equal(bridge.getMeta().sdkVersion, "1.2.0");
assert.equal("mediaToken" in bridge.getMeta(), false);

// mediaUrl handles bare ID, relative path, absolute path, query, and #t=0.5
assert.equal(
  bridge.mediaUrl(`${mid}.png`),
  `${origin}/media/${aid}/${mid}.png?mt=1700003600.secretcap`
);
assert.equal(
  bridge.mediaUrl(`/media/${aid}/${mid}.mp4?mt=old&a=1#t=0.5`),
  `${origin}/media/${aid}/${mid}.mp4?a=1&mt=1700003600.secretcap#t=0.5`
);
assert.equal(
  bridge.mediaUrl(`${origin}/media/${aid}/${mid}.webp`),
  `${origin}/media/${aid}/${mid}.webp?mt=1700003600.secretcap`
);
assert.equal(bridge.mediaUrl(`/media/art_other/${mid}.png`), `/media/art_other/${mid}.png`);
assert.equal(bridge.mediaUrl("https://evil.example/x.png"), "https://evil.example/x.png");

// openLightbox caps payload below 200 KiB
posted.length = 0;
const bigData = "data:image/png;base64," + "A".repeat(120 * 1024);
assert.equal(
  bridge.openLightbox({
    items: [
      { type: "image", src: bigData, alt: "one" },
      { type: "image", src: bigData, alt: "two" },
    ],
    index: 1,
  }),
  true
);
const lbPost = posted.find((p) => p.msg.type === "bridge.open_lightbox");
assert.ok(lbPost);
assert.equal(lbPost.msg.items.length, 1);
assert.equal(lbPost.msg.index, 0);
assert.equal(lbPost.msg.items[0].alt, "two");
assert.ok(new TextEncoder().encode(JSON.stringify(lbPost.msg)).length < 200 * 1024);

// Single item > 200 KiB is refused
posted.length = 0;
const hugeData = "data:image/png;base64," + "B".repeat(210 * 1024);
assert.equal(bridge.openLightbox({ items: [{ type: "image", src: hugeData }], index: 0 }), false);
assert.equal(posted.length, 0);

// Automatic bubble-phase click handler
function makeImg(attrs, opts) {
  return {
    tagName: "IMG",
    currentSrc: (opts && opts.currentSrc) || "",
    src: (opts && opts.src) || attrs.src || "",
    parentNode: (opts && opts.parent) || null,
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    closest(sel) {
      if (opts && opts.closestMatch && sel.split(",").some((s) => s.trim() === opts.closestMatch)) return {};
      return null;
    },
  };
}
const fireClick = (target, defaultPrevented) => {
  const ev = {
    type: "click",
    target,
    button: 0,
    isTrusted: true,
    defaultPrevented: Boolean(defaultPrevented),
    preventDefault() { this.defaultPrevented = true; },
  };
  for (const fn of sdkDocListeners.capture.get("click") || []) fn(ev);
  for (const fn of sdkDocListeners.bubble.get("click") || []) fn(ev);
  return ev;
};

// Skipped cases (data-no-lightbox, link, defaultPrevented, onclick, role="button", tabindex, label/input/etc.)
posted.length = 0;
fireClick(makeImg({ src: `/media/${aid}/${mid}.png`, "data-no-lightbox": "" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png` }, { closestMatch: "a" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png`, onclick: "doThing()" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png`, role: "button" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png`, tabindex: "0" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png` }, { closestMatch: '[role="button"]' }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png` }, { closestMatch: "[onclick]" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png` }, { closestMatch: "label" }), false);
fireClick(makeImg({ src: `/media/${aid}/${mid}.png` }), true);
assert.equal(posted.length, 0);

// Opt-in tabindex="-1" is NOT skipped
posted.length = 0;
fireClick(makeImg({ src: `/media/${aid}/${mid}.png`, tabindex: "-1" }), false);
assert.equal(posted.length, 1);

// Opt-in inside link with data-lightbox works and uses currentSrc
posted.length = 0;
fireClick(
  makeImg({ src: "/fallback.png", "data-lightbox": "", alt: "Hero" }, { currentSrc: `/media/${aid}/${mid}.webp`, closestMatch: "a" }),
  false
);
assert.equal(posted.length, 1);
assert.equal(posted[0].msg.items[0].src, `${origin}/media/${aid}/${mid}.webp?mt=1700003600.secretcap`);

// Grouping with data-lightbox-group
const g1 = makeImg({ src: `/media/${aid}/${mid}.png`, "data-lightbox-group": "gallery" });
const g2 = makeImg({ src: `/media/${aid}/${mid}.jpg`, "data-lightbox-group": "gallery" });
groupImgs = [g1, g2];
posted.length = 0;
fireClick(g2, false);
assert.equal(posted.length, 1);
assert.equal(posted[0].msg.items.length, 2);
assert.equal(posted[0].msg.index, 1);

// Host token refresh via refreshMediaToken() sends media.refresh_token,
// resolves to refreshed token string, updates mediaUrl(), and keeps getMeta() clean.
(async () => {
  posted.length = 0;
  const refreshPromise = bridge.refreshMediaToken();
  const refreshReq = posted.find((p) => p.msg.type === "media.refresh_token");
  assert.ok(refreshReq && refreshReq.msg.reqId);
  const msgListeners = sdkWinListeners.get("message");
  for (const fn of msgListeners) {
    fn({
      source: sdkWin.parent,
      origin,
      data: {
        channel: "local-artifacts:v1",
        hostNonce: "hn_1",
        type: "host.media_token",
        reqId: refreshReq.msg.reqId,
        ok: true,
        mediaToken: "1700007200.rotated",
      },
    });
  }
  const refreshed = await refreshPromise;
  assert.equal(refreshed, "1700007200.rotated");
  assert.equal("mediaToken" in bridge.getMeta(), false);
  assert.equal(
    bridge.mediaUrl(`${mid}.png`),
    `${origin}/media/${aid}/${mid}.png?mt=1700007200.rotated`
  );
  console.log("ALL_NODE_VM_TESTS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", js_harness],
        env={
            **dict(__import__("os").environ),
            "LA_LIGHTBOX_JS": lightbox_path,
            "LA_SDK_ACTIVITY_JS": sdk_activity_path,
            "LA_SDK_JS": sdk_path,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ALL_NODE_VM_TESTS_OK" in proc.stdout


def test_python314_set_cdata_mode_kwargs_and_plaintext_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = load_vendor_manifest()
    captured: list[tuple[str, dict[str, object]]] = []

    def _fake_super(self: HTMLParser, elem: str, *, escapable: bool = False) -> None:
        captured.append((elem, {"escapable": escapable}))
        self.cdata_elem = elem.lower()

    monkeypatch.setattr(HTMLParser, "set_cdata_mode", _fake_super)

    parser = _StructuralArtifactParser(
        public_origin="https://artifacts.example.ts.net",
        manifest=manifest,
    )
    parser.set_cdata_mode("plaintext", escapable=False)
    assert parser.cdata_elem is None
    assert captured == []

    parser.set_cdata_mode("style", escapable=False)
    assert parser.cdata_elem == "style"
    assert captured == [("style", {"escapable": False})]


def test_srcdoc_initial_media_escaped_and_options_typed() -> None:
    origin = "https://artifacts.example.ts.net"
    aid = "art_med_boot"
    evil_name = "</script><script>alert(1)</script>.mp4"
    media_items = [
        {
            "media_id": "med_0123456789abcdef",
            "artifact_id": aid,
            "filename": evil_name,
            "mime_type": "video/mp4",
            "size_bytes": 1024,
            "sha256": "a" * 64,
            "src": f"/media/{aid}/med_0123456789abcdef",
            "url": f"/media/{aid}/med_0123456789abcdef",
            "width": 1280,
            "height": 720,
            "duration_ms": 4000,
            "created_at_ms": 1700000000000,
        }
    ]
    opts: SrcdocOptions = {
        "title": "Gallery",
        "initial_media": media_items,
        "media_token": "1700003600.tok",
        "media_token_expires_at": 1700003600,
    }
    srcdoc = assemble_srcdoc(
        "<p>Gallery</p>",
        public_origin=origin,
        artifact_id=aid,
        version=1,
        frame_nonce="fn_m",
        host_nonce="hn_m",
        **opts,
    )
    assert "</script><script>alert(1)" not in srcdoc
    inspector = _HeadInspector()
    inspector.feed(srcdoc)
    assert inspector.bootstrap_json is not None
    boot = json.loads(inspector.bootstrap_json)
    assert boot["mediaToken"] == "1700003600.tok"
    assert boot["mediaTokenExpiresAt"] == 1700003600
    assert boot["media"] == media_items

    # Default omitted initial_media yields empty list and mediaTokenExpiresAt defaults to 0.
    default_srcdoc = assemble_srcdoc(
        "<p>Empty</p>",
        public_origin=origin,
        artifact_id=aid,
        version=1,
        frame_nonce="fn_e",
        host_nonce="hn_e",
    )
    inspector2 = _HeadInspector()
    inspector2.feed(default_srcdoc)
    assert inspector2.bootstrap_json is not None
    boot2 = json.loads(inspector2.bootstrap_json)
    assert boot2["mediaToken"] == ""
    assert boot2["mediaTokenExpiresAt"] == 0
    assert boot2["media"] == []


def test_node_vm_sdk_media_revision_and_activity() -> None:
    node = shutil.which("node")
    assert node, "node is required for SDK VM tests"
    static_dir = Path(__file__).resolve().parent.parent / "src" / "local_artifacts" / "server" / "static"
    sdk_activity_path = (static_dir / "sdk" / "artifact-bridge-activity.js").as_posix()
    sdk_path = (static_dir / "sdk" / "artifact-bridge.js").as_posix()

    js_harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const sdkActivityCode = fs.readFileSync(process.env.LA_SDK_ACTIVITY_JS, "utf8");
const sdkCode = fs.readFileSync(process.env.LA_SDK_JS, "utf8");
const origin = "https://artifacts.example.ts.net";
const aid = "art_sdk2";
const mid1 = "med_0123456789abcdef";
const mid2 = "med_fedcba9876543210";

// Fake controllable clock & timers
let nowMs = 10000;
let nextTimerId = 1;
const timers = new Map();
function FakeDate() {}
FakeDate.now = () => nowMs;
function fakeSetTimeout(fn, delay) {
  const id = nextTimerId++;
  timers.set(id, { id, fn, at: nowMs + Math.max(0, Number(delay || 0)) });
  return id;
}
function fakeClearTimeout(id) {
  timers.delete(id);
}
function advanceBy(ms) {
  const target = nowMs + ms;
  while (true) {
    let soonest = null;
    for (const entry of timers.values()) {
      if (entry.at <= target && (!soonest || entry.at < soonest.at || (entry.at === soonest.at && entry.id < soonest.id))) {
        soonest = entry;
      }
    }
    if (!soonest) break;
    timers.delete(soonest.id);
    nowMs = soonest.at;
    soonest.fn();
  }
  nowMs = target;
}

// Fake MutationObserver tracking active observers
const observers = [];
class FakeMutationObserver {
  constructor(cb) {
    this.cb = cb;
    this.connected = false;
    this.observedTarget = null;
    this.disconnectCount = 0;
    observers.push(this);
  }
  observe(target) {
    this.connected = true;
    this.observedTarget = target;
  }
  disconnect() {
    this.connected = false;
    this.disconnectCount += 1;
  }
  trigger() {
    if (this.connected) this.cb([]);
  }
}

const posted = [];
const docListeners = { capture: new Map(), bubble: new Map() };
const winListeners = new Map();
let hasFocusFlag = true;
const bootData = {
  frameNonce: "fn_s2",
  hostNonce: "hn_s2",
  parentOrigin: origin,
  mediaToken: "1000.tok1",
  mediaTokenExpiresAt: 1000,
  meta: {
    artifactId: aid,
    version: 3,
    title: "Live Gallery",
    pushMode: "explicit_submit",
    debounceMs: 2000,
    stateSchemaVersion: 1,
    stateRevision: 5,
    theme: "dark",
  },
  state: { step: 1, note: "initial" },
  media: [
    {
      media_id: mid1,
      artifact_id: aid,
      filename: "clip1.mp4",
      mime_type: "video/mp4",
      size_bytes: 2048,
      sha256: "b".repeat(64),
      src: `/media/${aid}/${mid1}?mt=stale_query`,
      url: `${origin}/media/${aid}/${mid1}?mt=stale_query`,
      width: 1920,
      height: 1080,
      duration_ms: 5000,
      created_at_ms: 1700000000001,
    },
  ],
};
const bootEl = {
  textContent: JSON.stringify(bootData),
  parentNode: { removeChild() {} },
};
const docRoot = { tagName: "HTML", setAttribute() {} };
const fakeDoc = {
  readyState: "complete",
  documentElement: docRoot,
  activeElement: null,
  hasFocus() { return hasFocusFlag; },
  querySelector(sel) { return sel.includes("la-bootstrap") ? bootEl : null; },
  querySelectorAll() { return []; },
  addEventListener(ev, fn, useCapture) {
    const bucket = useCapture ? docListeners.capture : docListeners.bubble;
    if (!bucket.has(ev)) bucket.set(ev, []);
    bucket.get(ev).push(fn);
  },
};
const fakeWin = {
  parent: { postMessage(msg, targetOrigin) { posted.push({ msg, targetOrigin }); } },
  addEventListener(ev, fn) {
    if (!winListeners.has(ev)) winListeners.set(ev, []);
    winListeners.get(ev).push(fn);
  },
  localStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
  sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
};
fakeWin.window = fakeWin;

function dispatchHost(data) {
  for (const fn of winListeners.get("message") || []) {
    fn({ source: fakeWin.parent, origin, data: { channel: "local-artifacts:v1", hostNonce: "hn_s2", ...data } });
  }
}
function dispatchDocCapture(ev, target) {
  for (const fn of docListeners.capture.get(ev) || []) {
    fn({ type: ev, target, defaultPrevented: false });
  }
}
function dispatchWin(ev) {
  for (const fn of winListeners.get(ev) || []) {
    fn({ type: ev });
  }
}

vm.runInNewContext(sdkActivityCode + "\n" + sdkCode, {
  window: fakeWin,
  document: fakeDoc,
  MutationObserver: FakeMutationObserver,
  TextEncoder,
  console,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  Promise,
  Map,
  Set,
  Object,
  JSON,
  Date: FakeDate,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Error,
  TypeError,
});

assert.equal("__laBridgeInternals" in fakeWin, false);
const bridge = sdkWinRef();
function sdkWinRef() { return fakeWin.ArtifactBridge; }

// 1. getMedia() initial bootstrap: canonical tokenless src, resolved url, fields preserved, deep clone isolation
const m0 = bridge.getMedia();
assert.equal(m0.length, 1);
assert.equal(m0[0].media_id, mid1);
assert.equal(m0[0].src, `/media/${aid}/${mid1}`);
assert.equal(m0[0].url, `${origin}/media/${aid}/${mid1}?mt=1000.tok1`);
assert.equal(m0[0].filename, "clip1.mp4");
assert.equal(m0[0].mime_type, "video/mp4");
assert.equal(m0[0].size_bytes, 2048);
assert.equal(m0[0].width, 1920);
assert.equal(m0[0].height, 1080);
assert.equal(m0[0].duration_ms, 5000);
assert.equal(m0[0].created_at_ms, 1700000000001);
m0[0].filename = "MUTATED";
assert.equal(bridge.getMedia()[0].filename, "clip1.mp4");
assert.equal("mediaToken" in bridge.getMeta(), false);

// 2. onMediaChanged() isolation, unsubscribe, and token applied FIRST before firing
const received = [];
const unsubThrow = bridge.onMediaChanged(() => { throw new Error("boom"); });
const unsubOk = bridge.onMediaChanged((evt) => {
  received.push(JSON.parse(JSON.stringify(evt)));
  evt.media[0].filename = "HACKED";
});
const fakeVideoDom = { tagName: "VIDEO", src: m0[0].url, isConnected: true };
dispatchHost({
  type: "host.media_updated",
  mediaToken: "2000.tok2",
  mediaTokenExpiresAt: 2000,
  action: "uploaded",
  mediaId: mid2,
  timestamp: 12345,
  media: [
    bootData.media[0],
    { media_id: mid2, artifact_id: aid, filename: "clip2.png", mime_type: "image/png", size_bytes: 512, sha256: "c".repeat(64), src: `/media/${aid}/${mid2}?mt=old`, created_at_ms: 1700000000002 },
  ],
});
assert.equal(received.length, 1);
assert.equal(received[0].action, "uploaded");
assert.equal(received[0].mediaId, mid2);
assert.equal(received[0].timestamp, 12345);
assert.equal(received[0].media.length, 2);
// Token rotated BEFORE normalizing media!
assert.equal(received[0].media[0].url, `${origin}/media/${aid}/${mid1}?mt=2000.tok2`);
assert.equal(received[0].media[1].src, `/media/${aid}/${mid2}`);
assert.equal(received[0].media[1].url, `${origin}/media/${aid}/${mid2}?mt=2000.tok2`);
// Existing DOM video element URL must NOT be mutated
assert.equal(fakeVideoDom.src, `${origin}/media/${aid}/${mid1}?mt=1000.tok1`);
// Subscriber mutation did not leak
assert.equal(bridge.getMedia()[0].filename, "clip1.mp4");
unsubThrow();
unsubOk();

// 3. Monotonic mediaToken expiry: older expiresAt ignored on both host.media_token and host.media_updated
dispatchHost({
  type: "host.media_token",
  ok: true,
  mediaToken: "1500.older",
  expiresAt: 1500,
});
assert.equal(bridge.mediaUrl(`${mid1}.mp4`), `${origin}/media/${aid}/${mid1}.mp4?mt=2000.tok2`);
assert.equal(bridge.getMedia()[0].url, `${origin}/media/${aid}/${mid1}?mt=2000.tok2`);

dispatchHost({
  type: "host.media_updated",
  mediaToken: "1200.stale",
  mediaTokenExpiresAt: 1200,
  action: "sync",
  media: [bootData.media[0]],
});
assert.equal(bridge.mediaUrl(`${mid1}.mp4`), `${origin}/media/${aid}/${mid1}.mp4?mt=2000.tok2`);
assert.equal(bridge.getMedia()[0].url, `${origin}/media/${aid}/${mid1}?mt=2000.tok2`);
assert.equal("mediaToken" in bridge.getMeta(), false);

// Newer expiresAt IS accepted
dispatchHost({
  type: "host.media_token",
  ok: true,
  mediaToken: "3000.newer",
  expiresAt: 3000,
});
assert.equal(bridge.mediaUrl(`${mid1}.mp4`), `${origin}/media/${aid}/${mid1}.mp4?mt=3000.newer`);
assert.equal(bridge.getMedia()[0].url, `${origin}/media/${aid}/${mid1}?mt=3000.newer`);

// 4. Monotonic stateRevision + conflict latch preservation
(async () => {
  posted.length = 0;
  const stateEvents = [];
  bridge.onStateChanged((e) => stateEvents.push(e));

  // Start a save at revision 5
  const savePromise = bridge.saveState({ step: 2 }, { merge: true });
  await Promise.resolve();
  const saveReq = posted.find((p) => p.msg.type === "bridge.save_state");
  assert.ok(saveReq);
  assert.equal(saveReq.msg.expectedRevision, 5);

  // Authoritative state_updated rev 8 arrives BEFORE delayed save response rev 6
  dispatchHost({
    type: "host.state_updated",
    stateRevision: 8,
    state: { step: 8, authoritative: true },
    source: "agent",
  });
  assert.equal(bridge.getState().step, 8);
  assert.equal(bridge.getState().authoritative, true);
  assert.equal(stateEvents.length, 1);

  // Delayed save response arrives with older rev 6 and stale state
  dispatchHost({
    type: "host.response",
    reqId: saveReq.msg.reqId,
    ok: true,
    stateRevision: 6,
    state: { step: 2, stale: true },
    result: { stateRevision: 6 },
  });
  const saveRes = await savePromise;
  assert.equal(saveRes.stateRevision, 8);
  assert.equal(bridge.getState().step, 8);
  assert.equal(bridge.getState().authoritative, true);
  assert.equal(bridge.getState().stale, undefined);

  // Trigger conflict latch at rev 8
  posted.length = 0;
  const conflictSave = bridge.saveState({ step: 9 }, { merge: true });
  await Promise.resolve();
  const conflictReq = posted.find((p) => p.msg.type === "bridge.save_state");
  dispatchHost({
    type: "host.response",
    reqId: conflictReq.msg.reqId,
    ok: false,
    code: "STATE_CONFLICT",
    error: "Conflict",
  });
  await assert.rejects(conflictSave, /Conflict/);

  // Older state_updated rev 7 must NOT clear conflict latch or regress state
  dispatchHost({
    type: "host.state_updated",
    stateRevision: 7,
    state: { step: 7 },
    source: "stale",
  });
  assert.equal(bridge.getState().step, 8);
  assert.equal(stateEvents.length, 1);
  await assert.rejects(bridge.saveState({ step: 10 }, { merge: true }), /Conflict/);

  // Authoritative rev 9 clears conflict latch
  dispatchHost({
    type: "host.state_updated",
    stateRevision: 9,
    state: { step: 9 },
    source: "host",
  });
  assert.equal(bridge.getState().step, 9);
  assert.equal(stateEvents.length, 2);

  // 5. Activity tracking: editing elements (ignoring buttons/checkboxes/disabled/readOnly, focusout timeout, blur/focus)
  const makeInput = (tag, props, attrs) => ({
    tagName: tag,
    ...props,
    getAttribute(k) { return attrs && Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
  });
  const activityMsgs = () => posted.filter((p) => p.msg.type === "bridge.activity").map((p) => p.msg);

  posted.length = 0;
  // Non-editable inputs must NOT set editing: true
  for (const el of [
    makeInput("INPUT", { type: "button" }),
    makeInput("INPUT", { type: "submit" }),
    makeInput("INPUT", { type: "reset" }),
    makeInput("INPUT", { type: "checkbox" }),
    makeInput("INPUT", { type: "radio" }),
    makeInput("INPUT", { type: "image" }),
    makeInput("INPUT", { type: "hidden" }),
    makeInput("TEXTAREA", { disabled: true }),
    makeInput("INPUT", { type: "text", readOnly: true }),
    makeInput("DIV", { isContentEditable: false }, { contenteditable: "false" }),
  ]) {
    fakeDoc.activeElement = el;
    dispatchDocCapture("focusin", el);
  }
  assert.equal(activityMsgs().length, 0);

  // Editable elements DO emit editing: true immediately
  const textarea = makeInput("TEXTAREA", {});
  fakeDoc.activeElement = textarea;
  dispatchDocCapture("focusin", textarea);
  assert.equal(activityMsgs().length, 1);
  assert.equal(activityMsgs()[0].editing, true);

  // window blur transitions editing -> false immediately EVEN IF document.hasFocus() still returns true
  hasFocusFlag = true;
  dispatchWin("blur");
  assert.equal(activityMsgs().length, 2);
  assert.equal(activityMsgs()[1].editing, false);

  // focusin refreshes windowFocused when document.hasFocus() is true
  dispatchDocCapture("focusin", textarea);
  assert.equal(activityMsgs().length, 3);
  assert.equal(activityMsgs()[2].editing, true);

  // window blur + window focus also toggle cleanly
  hasFocusFlag = false;
  dispatchWin("blur");
  assert.equal(activityMsgs().length, 4);
  assert.equal(activityMsgs()[3].editing, false);
  hasFocusFlag = true;
  dispatchWin("focus");
  assert.equal(activityMsgs().length, 5);
  assert.equal(activityMsgs()[4].editing, true);

  // focusout defers check via setTimeout(0)
  fakeDoc.activeElement = null;
  dispatchDocCapture("focusout", textarea);
  assert.equal(activityMsgs().length, 5);
  advanceBy(0);
  assert.equal(activityMsgs().length, 6);
  assert.equal(activityMsgs()[5].editing, false);

  // contenteditable="plaintext-only" and input without type are editable
  const cePlain = makeInput("DIV", {}, { contenteditable: "plaintext-only" });
  fakeDoc.activeElement = cePlain;
  dispatchDocCapture("focusin", cePlain);
  assert.equal(activityMsgs().at(-1).editing, true);
  fakeDoc.activeElement = null;
  dispatchDocCapture("focusout", cePlain);
  advanceBy(0);
  assert.equal(activityMsgs().at(-1).editing, false);

  const plainInput = makeInput("INPUT", {});
  fakeDoc.activeElement = plainInput;
  dispatchDocCapture("focusin", plainInput);
  assert.equal(activityMsgs().at(-1).editing, true);
  fakeDoc.activeElement = null;
  dispatchDocCapture("focusout", plainInput);
  advanceBy(0);
  assert.equal(activityMsgs().at(-1).editing, false);

  // 6. Playback tracking + ambient muted+loop skip + MutationObserver only attached while activeMediaEls.size > 0
  assert.equal(observers.length, 0);
  const ambientVid = { tagName: "VIDEO", isConnected: true, muted: true, loop: true };
  dispatchDocCapture("play", ambientVid);
  dispatchDocCapture("playing", ambientVid);
  assert.equal(observers.length, 0);
  assert.equal(activityMsgs().some((m) => m.playingMedia === true), false);

  const vid = { tagName: "VIDEO", isConnected: true };
  dispatchDocCapture("play", vid);
  assert.equal(observers.length, 1);
  assert.equal(observers[0].connected, true);
  assert.equal(observers[0].observedTarget, docRoot);
  assert.equal(activityMsgs().at(-1).playingMedia, true);

  // Pause disconnects observer immediately
  dispatchDocCapture("pause", vid);
  assert.equal(observers[0].connected, false);
  assert.equal(activityMsgs().at(-1).playingMedia, false);

  // Play again, detach element, MutationObserver prunes & disconnects immediately
  dispatchDocCapture("playing", vid);
  const activeObs = observers[observers.length - 1];
  assert.equal(activeObs.connected, true);
  assert.equal(activityMsgs().at(-1).playingMedia, true);
  vid.isConnected = false;
  activeObs.trigger();
  assert.equal(activeObs.connected, false);
  assert.equal(activityMsgs().at(-1).playingMedia, false);

  // 7. Leading + trailing 1000ms interaction throttle
  advanceBy(2000);
  posted.length = 0;
  dispatchDocCapture("pointerdown", {});
  assert.equal(activityMsgs().length, 1);
  assert.equal(activityMsgs()[0].lastInteractionAgeMs, 0);

  advanceBy(200);
  dispatchDocCapture("keydown", {});
  advanceBy(400);
  dispatchDocCapture("input", {});
  // Still inside 1000ms window -> no mid-burst emit
  assert.equal(activityMsgs().length, 1);

  // Remaining 400ms fires trailing edge with age = 400ms from last interaction (input at +600)
  advanceBy(400);
  assert.equal(activityMsgs().length, 2);
  assert.equal(activityMsgs()[1].lastInteractionAgeMs, 400);

  // 8. host.query_activity -> bridge.activity_reply computed live on demand (re-prunes detached video!)
  const aud = { tagName: "AUDIO", isConnected: true };
  dispatchDocCapture("play", aud);
  aud.isConnected = false; // detached BEFORE observer fires!
  fakeDoc.activeElement = textarea;
  hasFocusFlag = true;
  advanceBy(250);
  posted.length = 0;
  dispatchHost({ type: "host.query_activity", reqId: "qa_42" });
  const reply = posted.find((p) => p.msg.type === "bridge.activity_reply");
  assert.ok(reply);
  assert.equal(reply.msg.reqId, "qa_42");
  assert.equal(reply.msg.editing, true);
  assert.equal(reply.msg.playingMedia, false);
  assert.equal(reply.msg.lastInteractionAgeMs, 650);

  console.log("ALL_SDK_V1_1_EXT_TESTS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node],
        input=js_harness,
        env={
            **dict(__import__("os").environ),
            "LA_SDK_ACTIVITY_JS": sdk_activity_path,
            "LA_SDK_JS": sdk_path,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ALL_SDK_V1_1_EXT_TESTS_OK" in proc.stdout


def test_node_vm_sdk_open_artifact_navigation_matrix() -> None:
    node = shutil.which("node")
    assert node, "node is required for SDK navigation VM tests"
    static_dir = Path(__file__).resolve().parent.parent / "src" / "local_artifacts" / "server" / "static"
    sdk_activity_path = (static_dir / "sdk" / "artifact-bridge-activity.js").as_posix()
    sdk_path = (static_dir / "sdk" / "artifact-bridge.js").as_posix()

    js_harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const sdkActivityCode = fs.readFileSync(process.env.LA_SDK_ACTIVITY_JS, "utf8");
const sdkCode = fs.readFileSync(process.env.LA_SDK_JS, "utf8");
const origin = "https://artifacts.example.ts.net";
const curAid = "art_0000000000000001";
const dstAid = "art_abcdef0123456789";
const dstAid2 = "art_fedcba9876543210";

function createHarness(navOpts) {
  let nowMs = 50000;
  let nextTimerId = 1;
  const timers = new Map();
  function FakeDate() {}
  FakeDate.now = () => nowMs;
  function fakeSetTimeout(fn, delay) {
    const id = nextTimerId++;
    timers.set(id, { id, fn, at: nowMs + Math.max(0, Number(delay || 0)) });
    return id;
  }
  function fakeClearTimeout(id) { timers.delete(id); }

  const posted = [];
  const docListeners = { capture: new Map(), bubble: new Map() };
  const winListeners = new Map();
  const bootData = {
    frameNonce: "fn_nav",
    hostNonce: "hn_nav",
    parentOrigin: origin,
    meta: {
      artifactId: curAid,
      version: 1,
      title: "Nav Test",
      pushMode: "explicit_submit",
      debounceMs: 2000,
      stateSchemaVersion: 1,
      stateRevision: 1,
      theme: "dark",
    },
    state: {},
  };
  const bootEl = { textContent: JSON.stringify(bootData), parentNode: { removeChild() {} } };
  const fakeDoc = {
    readyState: "complete",
    documentElement: { setAttribute() {} },
    hasFocus() { return true; },
    querySelector(sel) { return sel.includes("la-bootstrap") ? bootEl : null; },
    querySelectorAll() { return []; },
    addEventListener(ev, fn, useCapture) {
      const bucket = useCapture ? docListeners.capture : docListeners.bubble;
      if (!bucket.has(ev)) bucket.set(ev, []);
      bucket.get(ev).push(fn);
    },
  };
  const fakeWin = {
    navigator: (navOpts && navOpts.navigator) || {},
    parent: { postMessage(msg, targetOrigin) { posted.push({ msg, targetOrigin }); } },
    addEventListener(ev, fn) {
      if (!winListeners.has(ev)) winListeners.set(ev, []);
      winListeners.get(ev).push(fn);
    },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
    sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
  };
  fakeWin.window = fakeWin;

  const unhandled = [];
  function runCode(code) {
    vm.runInNewContext(code, {
      window: fakeWin,
      document: fakeDoc,
      TextEncoder,
      console,
      setTimeout: fakeSetTimeout,
      clearTimeout: fakeClearTimeout,
      Promise,
      Map,
      Set,
      Object,
      JSON,
      Date: FakeDate,
      Math,
      Number,
      String,
      Boolean,
      Array,
      Error,
      TypeError,
    });
  }

  // Test internals directly in an isolated pass before main SDK consumes/deletes it.
  runCode(sdkActivityCode);
  const internals = fakeWin.__laBridgeInternals;
  runCode(sdkCode);

  function dispatchHost(data) {
    for (const fn of winListeners.get("message") || []) {
      fn({ source: fakeWin.parent, origin, data: { channel: "local-artifacts:v1", hostNonce: "hn_nav", ...data } });
    }
  }
  function dispatchCapture(evName, eventObj) {
    const ev = { type: evName, isTrusted: true, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, ...eventObj };
    for (const fn of docListeners.capture.get(evName) || []) fn(ev);
    return ev;
  }
  function dispatchClick(eventObj) {
    const ev = {
      type: "click",
      button: 0,
      isTrusted: true,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      ...eventObj,
    };
    for (const fn of docListeners.capture.get("click") || []) fn(ev);
    for (const fn of docListeners.bubble.get("click") || []) fn(ev);
    return ev;
  }
  function dispatchWin(evName, eventObj) {
    const ev = { type: evName, ...(eventObj || {}) };
    for (const fn of winListeners.get(evName) || []) fn(ev);
  }
  return {
    bridge: fakeWin.ArtifactBridge,
    parseArtifactTarget: internals.parseArtifactTarget,
    posted,
    unhandled,
    fakeWin,
    advance(ms) { nowMs += ms; },
    dispatchHost,
    dispatchCapture,
    dispatchClick,
    dispatchWin,
  };
}

function makeEl(tag, attrs, opts) {
  const map = attrs || {};
  const parent = (opts && opts.parent) || null;
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    parentNode: parent,
    disabled: Boolean(opts && opts.disabled),
    href: (opts && opts.idlHref) || undefined,
    src: map.src || "",
    currentSrc: (opts && opts.currentSrc) || "",
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(map, k); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null; },
    matches(sel) {
      return sel.split(",").some((part) => {
        const s = part.trim();
        if (s === "a[href]") return el.tagName === "A" && el.hasAttribute("href");
        if (s === "a") return el.tagName === "A";
        if (s === "[data-artifact-id]") return el.hasAttribute("data-artifact-id");
        if (s === "[data-no-open-artifact]") return el.hasAttribute("data-no-open-artifact");
        if (s === "[data-no-lightbox]") return el.hasAttribute("data-no-lightbox");
        if (s === "[onclick]") return el.hasAttribute("onclick");
        if (s === '[role="button"]') return el.getAttribute("role") === "button";
        if (s === '[role="link"]') return el.getAttribute("role") === "link";
        if (s === '[role="checkbox"]') return el.getAttribute("role") === "checkbox";
        if (s === '[role="switch"]') return el.getAttribute("role") === "switch";
        if (s === "video[controls]") return el.tagName === "VIDEO" && el.hasAttribute("controls");
        if (s === "audio[controls]") return el.tagName === "AUDIO" && el.hasAttribute("controls");
        if (s === '[tabindex]:not([tabindex="-1"])') return el.hasAttribute("tabindex") && el.getAttribute("tabindex") !== "-1";
        if (s === "[contenteditable]") return el.hasAttribute("contenteditable");
        return el.tagName === s.toUpperCase();
      });
    },
    closest(sel) {
      let cur = el.nodeType === 3 ? el.parentNode : el;
      while (cur && cur.nodeType === 1) {
        if (cur.matches && cur.matches(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
  };
  return el;
}

const flush = () => new Promise((r) => setImmediate(r));

(async () => {
  // 1. parseArtifactTarget strictness
  const h = createHarness();
  const p = h.parseArtifactTarget;
  assert.equal(p(dstAid, origin, true), dstAid);
  assert.equal(p(dstAid, origin, false), "");
  assert.equal(p(`/a/${dstAid}`, origin, false), dstAid);
  assert.equal(p(`${origin}/a/${dstAid}`, origin, false), dstAid);
  assert.equal(p(`${origin.toUpperCase()}/a/${dstAid}`, origin, false), dstAid);
  for (const bad of [
    null, undefined, 123, {}, "", "   ",
    "art_short",
    "art_" + "A".repeat(16),
    `/a/${dstAid}?q=1`,
    `/a/${dstAid}#frag`,
    `/a/../a/${dstAid}`,
    `/a/%2e%2e/${dstAid}`,
    `/a/${dstAid}%20`,
    `\\a\\${dstAid}`,
    `${dstAid}\n`,
    "javascript:alert(1)",
    `https://evil.example/a/${dstAid}`,
    `//evil.example/a/${dstAid}`,
    `${origin}.evil.example/a/${dstAid}`,
    `${origin}`,
    `${origin}/a/${dstAid}/extra`,
  ]) {
    assert.equal(p(bad, origin, true), "", `Expected reject for ${String(bad)}`);
  }

  // 2. Single-use user activation gating (no navigator.userActivation, iOS mode)
  h.posted.length = 0;
  await assert.rejects(() => h.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  await assert.rejects(() => h.bridge.openArtifact("bad_id"), (e) => e.code === "INVALID_ARTIFACT_ID");

  // Non-activating gestures: touchstart, wheel, input, pointerdown(touch), synthetic isTrusted:false
  h.dispatchCapture("touchstart", { isTrusted: true });
  h.dispatchCapture("wheel", { isTrusted: true });
  h.dispatchCapture("input", { isTrusted: true });
  h.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "touch" });
  h.dispatchCapture("pointerup", { isTrusted: false });
  h.dispatchCapture("keydown", { isTrusted: false });
  h.dispatchCapture("click", { isTrusted: false });
  await assert.rejects(() => h.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");

  // Expired activation (5001ms) fails; exact 5000ms succeeds once and consumes activation
  h.dispatchCapture("pointerup", { isTrusted: true, pointerType: "touch" });
  h.advance(5001);
  await assert.rejects(() => h.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");

  h.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  h.advance(5000);
  h.posted.length = 0;
  const openP1 = h.bridge.openArtifact(dstAid, { newTab: false, force: true });
  const req1 = h.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(req1);
  assert.equal(req1.msg.artifactId, dstAid);
  assert.equal(req1.msg.newTab, false);
  assert.equal("force" in req1.msg, false);
  h.dispatchHost({ type: "host.response", reqId: req1.msg.reqId, ok: true, result: { opened: true } });
  assert.deepEqual(await openP1, { opened: true });

  // Single-use: second call immediately fails without a new gesture
  await assert.rejects(() => h.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");

  // Click capture records activation ONLY (does NOT emit bridge.activity)
  const hClick = createHarness();
  hClick.posted.length = 0;
  hClick.dispatchCapture("click", { isTrusted: true, target: makeEl("DIV") });
  assert.equal(hClick.posted.filter((x) => x.msg.type === "bridge.activity").length, 0);
  const openP2 = hClick.bridge.openArtifact(`/a/${dstAid2}`, { newTab: true });
  const req2 = hClick.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(req2 && req2.msg.artifactId === dstAid2 && req2.msg.newTab === true);
  hClick.dispatchHost({ type: "host.response", reqId: req2.msg.reqId, ok: true, result: { opened: true } });
  await openP2;

  // navigator.userActivation.isActive fallback is SINGLE-USE (latched per gesture)
  const hNative = createHarness({ navigator: { userActivation: { isActive: true } } });
  const openNative = hNative.bridge.openArtifact(dstAid);
  const reqNative = hNative.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(reqNative);
  hNative.dispatchHost({ type: "host.response", reqId: reqNative.msg.reqId, ok: true, result: {} });
  await openNative;
  // Second call MUST fail even though navigator.userActivation.isActive is still true
  await assert.rejects(() => hNative.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // New trusted gesture resets the latch (and consumes once)
  hNative.dispatchCapture("click", { isTrusted: true, target: makeEl("DIV") });
  const openNative2 = hNative.bridge.openArtifact(dstAid2);
  const reqNative2 = hNative.posted.find((x) => x.msg.type === "bridge.open_artifact" && x.msg.artifactId === dstAid2);
  assert.ok(reqNative2);
  hNative.dispatchHost({ type: "host.response", reqId: reqNative2.msg.reqId, ok: true, result: {} });
  await openNative2;
  await assert.rejects(() => hNative.bridge.openArtifact(dstAid), (e) => e.code === "USER_ACTIVATION_REQUIRED");

  // 3. Queued saveState barrier (mid-drain re-check + failed saveState WRITE_FAILED), submit does NOT block
  const hW = createHarness();
  hW.posted.length = 0;
  const save1 = hW.bridge.saveState({ a: 1 });
  await flush();
  const save1Req = hW.posted.find((x) => x.msg.type === "bridge.save_state");
  assert.ok(save1Req);
  hW.dispatchCapture("keydown", { isTrusted: true });
  const navWaiting = hW.bridge.openArtifact(dstAid);
  await flush();
  // Still blocked on save1!
  assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact"), false);
  // newTab: true does NOT wait on pending saveState
  hW.dispatchCapture("keydown", { isTrusted: true });
  const navNewTab = hW.bridge.openArtifact(dstAid2, { newTab: true });
  const newTabReq = hW.posted.find((x) => x.msg.type === "bridge.open_artifact" && x.msg.newTab === true);
  assert.ok(newTabReq);
  hW.dispatchHost({ type: "host.response", reqId: newTabReq.msg.reqId, ok: true, result: {} });
  await navNewTab;
  // Enqueue save2 BEFORE save1 settles -> drainAndSend must ALSO await save2!
  const save2 = hW.bridge.saveState({ a: 2 });
  hW.dispatchHost({ type: "host.response", reqId: save1Req.msg.reqId, ok: true, stateRevision: 2, result: { stateRevision: 2 } });
  await save1;
  await flush();
  const save2Req = hW.posted.filter((x) => x.msg.type === "bridge.save_state")[1];
  assert.ok(save2Req);
  assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact" && x.msg.newTab === false), false);
  hW.dispatchHost({ type: "host.response", reqId: save2Req.msg.reqId, ok: true, stateRevision: 3, result: { stateRevision: 3 } });
  await save2;
  await flush();
  const openAfterWrites = hW.posted.find((x) => x.msg.type === "bridge.open_artifact" && x.msg.newTab === false);
  assert.ok(openAfterWrites);
  hW.dispatchHost({ type: "host.response", reqId: openAfterWrites.msg.reqId, ok: true, result: {} });
  await navWaiting;

  // Failed saveState aborts navigation with WRITE_FAILED and never sends open_artifact
  hW.posted.length = 0;
  const badSave = hW.bridge.saveState({ fail: true });
  await flush();
  const badSaveReq = hW.posted.find((x) => x.msg.type === "bridge.save_state");
  hW.dispatchCapture("keydown", { isTrusted: true });
  const abortedNav = hW.bridge.openArtifact(dstAid);
  hW.dispatchHost({ type: "host.response", reqId: badSaveReq.msg.reqId, ok: false, error: "disk full" });
  await assert.rejects(badSave, /disk full/);
  await assert.rejects(abortedNav, (e) => e.code === "WRITE_FAILED");
  assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact"), false);

  // Pending submit (e.g. awaiting host confirm banner) MUST NOT block openArtifact
  hW.posted.length = 0;
  const pendingSub = hW.bridge.submit("confirm_me", {});
  await flush();
  assert.ok(hW.posted.find((x) => x.msg.type === "bridge.submit"));
  hW.dispatchCapture("keydown", { isTrusted: true });
  const navDuringSub = hW.bridge.openArtifact(dstAid);
  const openDuringSubReq = hW.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(openDuringSubReq);
  hW.dispatchHost({ type: "host.response", reqId: openDuringSubReq.msg.reqId, ok: true, result: { ok: true } });
  await navDuringSub;
  // Cleanly settle the pending submit
  const subReq = hW.posted.find((x) => x.msg.type === "bridge.submit");
  hW.dispatchHost({ type: "host.response", reqId: subReq.msg.reqId, ok: false, error: "cancelled" });
  await assert.rejects(pendingSub, /cancelled/);

  // Same-tick submit() + openArtifact() posts bridge.submit strictly before bridge.open_artifact
  hW.advance(400);
  hW.posted.length = 0;
  const stSub = hW.bridge.submit("same_tick", {});
  hW.dispatchCapture("keydown", { isTrusted: true });
  const stNav = hW.bridge.openArtifact(dstAid);
  await flush();
  const stSubIdx = hW.posted.findIndex((x) => x.msg.type === "bridge.submit");
  const stNavIdx = hW.posted.findIndex((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(stSubIdx !== -1 && stNavIdx !== -1 && stSubIdx < stNavIdx);
  hW.dispatchHost({ type: "host.response", reqId: hW.posted[stNavIdx].msg.reqId, ok: true, result: {} });
  await stNav;
  hW.dispatchHost({ type: "host.response", reqId: hW.posted[stSubIdx].msg.reqId, ok: false, error: "done" });
  await assert.rejects(stSub, /done/);

  // submit() + saveState() + openArtifact() (with unsettled submit) does NOT stall on saveState behind submit
  hW.advance(400);
  hW.posted.length = 0;
  const qSub = hW.bridge.submit("hold", {});
  const qSave = hW.bridge.saveState({ queued: true });
  hW.dispatchCapture("keydown", { isTrusted: true });
  const qNav = hW.bridge.openArtifact(dstAid);
  await flush();
  const qSubIdx = hW.posted.findIndex((x) => x.msg.type === "bridge.submit");
  const qNavIdx = hW.posted.findIndex((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(qSubIdx !== -1 && qNavIdx !== -1 && qSubIdx < qNavIdx);
  hW.dispatchHost({ type: "host.response", reqId: hW.posted[qNavIdx].msg.reqId, ok: true, result: {} });
  await qNav;
  hW.dispatchHost({ type: "host.response", reqId: hW.posted[qSubIdx].msg.reqId, ok: false, error: "done" });
  await assert.rejects(qSub, /done/);
  await flush();
  const qSaveReq = hW.posted.find((x) => x.msg.type === "bridge.save_state");
  assert.ok(qSaveReq);
  hW.dispatchHost({ type: "host.response", reqId: qSaveReq.msg.reqId, ok: true, stateRevision: 4, result: { stateRevision: 4 } });
  await qSave;

  // submit() + saveState() -> submit settles FIRST -> openArtifact() MUST wait for deferred saveState()
  hW.advance(400);
  hW.posted.length = 0;
  const seqSub = hW.bridge.submit("seq_sub", {});
  const seqSave = hW.bridge.saveState({ after_sub: true });
  await flush();
  const seqSubReq = hW.posted.find((x) => x.msg.type === "bridge.submit");
  assert.ok(seqSubReq);
  hW.dispatchHost({ type: "host.response", reqId: seqSubReq.msg.reqId, ok: true, stateRevision: 5, result: { stateRevision: 5 } });
  await seqSub;
  await flush();
  const seqSaveReq = hW.posted.find((x) => x.msg.type === "bridge.save_state");
  assert.ok(seqSaveReq);
  hW.dispatchCapture("keydown", { isTrusted: true });
  const seqNav = hW.bridge.openArtifact(dstAid);
  await flush();
  assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact"), false);
  hW.dispatchHost({ type: "host.response", reqId: seqSaveReq.msg.reqId, ok: true, stateRevision: 6, result: { stateRevision: 6 } });
  await seqSave;
  await flush();
  const seqNavReq = hW.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(seqNavReq);
  hW.dispatchHost({ type: "host.response", reqId: seqNavReq.msg.reqId, ok: true, result: {} });
  await seqNav;

  // Concurrent submit(1) + submit(2, { allowConcurrent: true }) + openArtifact() does NOT stall behind submit #2
  hW.advance(400);
  hW.posted.length = 0;
  const concSub1 = hW.bridge.submit("c1", {});
  const concSub2 = hW.bridge.submit("c2", {}, { allowConcurrent: true });
  await flush();
  assert.equal(hW.posted.filter((x) => x.msg.type === "bridge.submit").length, 1);
  hW.dispatchCapture("keydown", { isTrusted: true });
  const concNav = hW.bridge.openArtifact(dstAid);
  await flush();
  const concNavReq = hW.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(concNavReq, "openArtifact must not stall on queued concurrent submit #2");
  hW.dispatchHost({ type: "host.response", reqId: concNavReq.msg.reqId, ok: true, result: {} });
  await concNav;
  const conc1Req = hW.posted.find((x) => x.msg.type === "bridge.submit");
  hW.dispatchHost({ type: "host.response", reqId: conc1Req.msg.reqId, ok: false, error: "done1" });
  await assert.rejects(concSub1, /done1/);
  await flush();
  const conc2Req = hW.posted.filter((x) => x.msg.type === "bridge.submit")[1];
  assert.ok(conc2Req);
  hW.dispatchHost({ type: "host.response", reqId: conc2Req.msg.reqId, ok: false, error: "done2" });
  await assert.rejects(concSub2, /done2/);

  // dirtySeq captured synchronously at saveState()/submit() call time (before intervening setDirty(true))
  hW.advance(400);
  hW.posted.length = 0;
  hW.bridge.setDirty(true);
  const d1 = hW.posted.find((x) => x.msg.type === "bridge.dirty");
  assert.ok(d1 && d1.msg.dirty === true && typeof d1.msg.dirtySeq === "number");
  const dsSave = hW.bridge.saveState({ v: 1 }, { merge: false });
  hW.bridge.setDirty(true);
  const d2 = hW.posted.filter((x) => x.msg.type === "bridge.dirty")[1];
  assert.ok(d2 && d2.msg.dirtySeq > d1.msg.dirtySeq);
  await flush();
  const dsSaveReq = hW.posted.find((x) => x.msg.type === "bridge.save_state");
  assert.equal(dsSaveReq.msg.dirtySeq, d1.msg.dirtySeq);
  hW.dispatchHost({ type: "host.response", reqId: dsSaveReq.msg.reqId, ok: true, stateRevision: 7, result: { stateRevision: 7 } });
  await dsSave;

  // >8 successive chained writes (10 waves) drain cleanly and THEN navigate
  hW.posted.length = 0;
  let curChainSave = hW.bridge.saveState({ wave: 1 });
  hW.dispatchCapture("keydown", { isTrusted: true });
  const chainNav10 = hW.bridge.openArtifact(dstAid);
  for (let w = 1; w <= 10; w++) {
    await flush();
    const wReqs = hW.posted.filter((x) => x.msg.type === "bridge.save_state");
    assert.equal(wReqs.length, w);
    assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact"), false);
    const nextSave = w < 10 ? hW.bridge.saveState({ wave: w + 1 }) : null;
    hW.dispatchHost({ type: "host.response", reqId: wReqs[w - 1].msg.reqId, ok: true, stateRevision: 7 + w, result: { stateRevision: 7 + w } });
    await curChainSave;
    curChainSave = nextSave;
  }
  await flush();
  const chainNav10Req = hW.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(chainNav10Req);
  hW.dispatchHost({ type: "host.response", reqId: chainNav10Req.msg.reqId, ok: true, result: {} });
  await chainNav10;

  // Unbounded write storm exceeding 32 waves rejects with WRITE_DRAIN_LIMIT and never posts open_artifact
  hW.posted.length = 0;
  let stormSave = hW.bridge.saveState({ storm: 0 });
  hW.dispatchCapture("keydown", { isTrusted: true });
  let stormNavErr = null;
  const stormNav = hW.bridge.openArtifact(dstAid);
  stormNav.catch((e) => { stormNavErr = e; });
  for (let w = 1; w <= 36; w++) {
    await flush();
    if (stormNavErr) break;
    const sReqs = hW.posted.filter((x) => x.msg.type === "bridge.save_state");
    if (sReqs.length < w) break;
    const nextStorm = hW.bridge.saveState({ storm: w });
    hW.dispatchHost({ type: "host.response", reqId: sReqs[w - 1].msg.reqId, ok: true, stateRevision: 20 + w, result: { stateRevision: 20 + w } });
    await stormSave;
    stormSave = nextStorm;
  }
  await stormNav.catch(() => {});
  assert.ok(stormNavErr && stormNavErr.code === "WRITE_DRAIN_LIMIT");
  assert.equal(hW.posted.some((x) => x.msg.type === "bridge.open_artifact"), false);
  const lastStormReqs = hW.posted.filter((x) => x.msg.type === "bridge.save_state");
  hW.dispatchHost({ type: "host.response", reqId: lastStormReqs[lastStormReqs.length - 1].msg.reqId, ok: true, stateRevision: 99, result: { stateRevision: 99 } });
  await stormSave;

  // Single physical tap sequence: pointerdown -> pointerup -> click is ONE single-use activation
  const hTap = createHarness();
  hTap.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  const tapA = hTap.bridge.openArtifact(dstAid);
  const tapAReq = hTap.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(tapAReq);
  hTap.dispatchHost({ type: "host.response", reqId: tapAReq.msg.reqId, ok: true, result: {} });
  await tapA;
  hTap.dispatchCapture("pointerup", { isTrusted: true, pointerType: "mouse" });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Second distinct tap succeeds
  hTap.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  hTap.dispatchCapture("pointerup", { isTrusted: true, pointerType: "mouse" });
  const tap2 = hTap.bridge.openArtifact(dstAid2);
  const tap2Req = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[1];
  assert.ok(tap2Req);
  hTap.dispatchHost({ type: "host.response", reqId: tap2Req.msg.reqId, ok: true, result: {} });
  await tap2;
  // keydown -> click is ONE single-use activation
  hTap.dispatchCapture("keydown", { isTrusted: true });
  const keyNav = hTap.bridge.openArtifact(dstAid);
  const keyReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[2];
  assert.ok(keyReq);
  hTap.dispatchHost({ type: "host.response", reqId: keyReq.msg.reqId, ok: true, result: {} });
  await keyNav;
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Synthetic pointercancel & synthetic keydown MUST NOT reset consumed gesture latch
  hTap.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  const synTap = hTap.bridge.openArtifact(dstAid);
  const synReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[3];
  assert.ok(synReq);
  hTap.dispatchHost({ type: "host.response", reqId: synReq.msg.reqId, ok: true, result: {} });
  await synTap;
  hTap.dispatchCapture("pointercancel", { isTrusted: false });
  hTap.dispatchCapture("pointerup", { isTrusted: true, pointerType: "mouse" });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  hTap.dispatchCapture("keydown", { isTrusted: false });
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Long press (>1000ms) still consumes only ONCE across pointerdown -> click
  hTap.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  const longTap = hTap.bridge.openArtifact(dstAid);
  const longReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[4];
  assert.ok(longReq);
  hTap.dispatchHost({ type: "host.response", reqId: longReq.msg.reqId, ok: true, result: {} });
  await longTap;
  hTap.advance(1200);
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Auto-repeated keydown (repeat: true) does NOT grant activation — even when paired with trusted click
  hTap.dispatchCapture("keydown", { isTrusted: true, repeat: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Normal keydown + click followed by repeat keydown + click only grants ONCE
  hTap.dispatchCapture("keydown", { isTrusted: true });
  const enterNav = hTap.bridge.openArtifact(dstAid);
  const enterReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[5];
  assert.ok(enterReq);
  hTap.dispatchHost({ type: "host.response", reqId: enterReq.msg.reqId, ok: true, result: {} });
  await enterNav;
  hTap.dispatchCapture("click", { isTrusted: true });
  hTap.dispatchCapture("keydown", { isTrusted: true, repeat: true });
  hTap.dispatchCapture("click", { isTrusted: true });
  await assert.rejects(() => hTap.bridge.openArtifact(dstAid2), (e) => e.code === "USER_ACTIVATION_REQUIRED");
  // Trusted pointercancel resets pointer gesture so a subsequent trusted click grants activation
  hTap.dispatchCapture("pointerdown", { isTrusted: true, pointerType: "mouse" });
  const cancelTap = hTap.bridge.openArtifact(dstAid);
  const cancelReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[6];
  assert.ok(cancelReq);
  hTap.dispatchHost({ type: "host.response", reqId: cancelReq.msg.reqId, ok: true, result: {} });
  await cancelTap;
  hTap.dispatchCapture("pointercancel", { isTrusted: true });
  hTap.dispatchCapture("click", { isTrusted: true });
  const afterCancelTap = hTap.bridge.openArtifact(dstAid2);
  const afterCancelReq = hTap.posted.filter((x) => x.msg.type === "bridge.open_artifact")[7];
  assert.ok(afterCancelReq);
  hTap.dispatchHost({ type: "host.response", reqId: afterCancelReq.msg.reqId, ok: true, result: {} });
  await afterCancelTap;

  // 4. Lightbox vs navigation precedence
  const hP = createHarness();
  const anchor = makeEl("A", { href: `/a/${dstAid}` });
  const lbImg = makeEl("IMG", { "data-lightbox": "", src: `/media/${curAid}/med_0123456789abcdef.png` }, { parent: anchor });
  hP.posted.length = 0;
  const lbEv = hP.dispatchClick({ target: lbImg });
  assert.equal(lbEv.defaultPrevented, true);
  assert.equal(hP.posted.filter((x) => x.msg.type === "bridge.open_lightbox").length, 1);
  assert.equal(hP.posted.filter((x) => x.msg.type === "bridge.open_artifact").length, 0);

  const card = makeEl("DIV", { "data-artifact-id": dstAid });
  const plainImg = makeEl("IMG", { src: `/media/${curAid}/med_0123456789abcdef.png` }, { parent: card });
  hP.posted.length = 0;
  const cardEv = hP.dispatchClick({ target: plainImg });
  assert.equal(cardEv.defaultPrevented, true);
  assert.equal(hP.posted.filter((x) => x.msg.type === "bridge.open_lightbox").length, 0);
  const cardNav = hP.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(cardNav && cardNav.msg.artifactId === dstAid && cardNav.msg.newTab === false);

  // 5. Click interception & opt-out matrix (text node, blank, opt-out, modifiers, button, download, target, disabled, IDL spoof, USER_CANCELLED)
  const hC = createHarness();
  const link = makeEl("A", { href: `/a/${dstAid}`, target: "_blank" }, { idlHref: "https://evil.example/a/art_0000000000000000" });
  const txt = { nodeType: 3, parentNode: link };
  hC.posted.length = 0;
  const txtEv = hC.dispatchClick({ target: txt });
  assert.equal(txtEv.defaultPrevented, true);
  const blankReq = hC.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(blankReq && blankReq.msg.artifactId === dstAid && blankReq.msg.newTab === true);
  // USER_CANCELLED from click delegation is swallowed silently (no notify)
  hC.dispatchHost({ type: "host.response", reqId: blankReq.msg.reqId, ok: false, code: "USER_CANCELLED", error: "cancelled" });
  await flush();
  assert.equal(hC.posted.filter((x) => x.msg.type === "bridge.notify").length, 0);

  // Non-USER_CANCELLED delegated link error emits warning bridge.notify
  const errCard = makeEl("DIV", { "data-artifact-id": dstAid });
  hC.posted.length = 0;
  assert.equal(hC.dispatchClick({ target: errCard }).defaultPrevented, true);
  const errReq = hC.posted.find((x) => x.msg.type === "bridge.open_artifact");
  hC.dispatchHost({ type: "host.response", reqId: errReq.msg.reqId, ok: false, code: "NAVIGATION_FAILED", error: "blocked" });
  await flush();
  const warnNote = hC.posted.find((x) => x.msg.type === "bridge.notify");
  assert.ok(warnNote && warnNote.msg.level === "warning" && warnNote.msg.message.includes("blocked"));

  // IDL spoofed href when raw attribute has query string must NOT intercept
  const spoofLink = makeEl("A", { href: `/a/${dstAid}?x=1` }, { idlHref: `${origin}/a/${dstAid}` });
  const noOpenWrap = makeEl("DIV", { "data-no-open-artifact": "" });
  const insideNoOpen = makeEl("A", { href: `/a/${dstAid}` }, { parent: noOpenWrap });
  const dlLink = makeEl("A", { href: `/a/${dstAid}`, download: "" });
  const dlDataLink = makeEl("A", { href: `/a/${dstAid}`, "data-artifact-id": dstAid, download: "" });
  const popupDataLink = makeEl("A", { href: `/a/${dstAid}`, "data-artifact-id": dstAid, target: "popup" });
  const popupLink = makeEl("A", { href: `/a/${dstAid}`, target: "popup" });
  const disabledBtn = makeEl("BUTTON", { "data-artifact-id": dstAid }, { disabled: true });
  const ariaDisabled = makeEl("DIV", { "data-artifact-id": dstAid, "aria-disabled": "true" });
  const okCard = makeEl("DIV", { "data-artifact-id": dstAid });
  const nestedBtn = makeEl("BUTTON", {}, { parent: okCard });
  const nestedInput = makeEl("INPUT", { type: "checkbox" }, { parent: okCard });
  const nestedLabel = makeEl("LABEL", {}, { parent: okCard });
  const nestedVideo = makeEl("VIDEO", { controls: "" }, { parent: okCard });
  const nestedAudio = makeEl("AUDIO", { controls: "" }, { parent: okCard });
  const nestedRoleChk = makeEl("SPAN", { role: "checkbox" }, { parent: okCard });
  const nestedRoleSw = makeEl("SPAN", { role: "switch" }, { parent: okCard });
  const nestedRoleLink = makeEl("SPAN", { role: "link" }, { parent: okCard });
  const selfBtn = makeEl("BUTTON", { "data-artifact-id": dstAid });
  hC.posted.length = 0;
  assert.equal(hC.dispatchClick({ target: spoofLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: insideNoOpen }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: dlLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: dlDataLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: popupDataLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: popupLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: disabledBtn }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: ariaDisabled }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedBtn }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedInput }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedLabel }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedVideo }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedAudio }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedRoleChk }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedRoleSw }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: nestedRoleLink }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, button: 2 }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, metaKey: true }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, ctrlKey: true }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, shiftKey: true }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, altKey: true }).defaultPrevented, false);
  assert.equal(hC.dispatchClick({ target: okCard, isTrusted: false }).defaultPrevented, false);
  assert.equal(hC.posted.filter((x) => x.msg.type === "bridge.open_artifact").length, 0);
  // Trigger itself being a <button data-artifact-id="..."> IS intercepted
  assert.equal(hC.dispatchClick({ target: selfBtn }).defaultPrevented, true);
  assert.equal(hC.posted.filter((x) => x.msg.type === "bridge.open_artifact").length, 1);

  // 6. bfcache safety: beforeunload and pagehide(persisted:true) keep bridge alive; pagehide(persisted:false) disposes
  const hB = createHarness();
  hB.dispatchWin("beforeunload");
  hB.dispatchWin("pagehide", { persisted: true });
  hB.dispatchCapture("keydown", { isTrusted: true });
  const aliveP = hB.bridge.openArtifact(dstAid);
  const aliveReq = hB.posted.find((x) => x.msg.type === "bridge.open_artifact");
  assert.ok(aliveReq);
  hB.dispatchHost({ type: "host.response", reqId: aliveReq.msg.reqId, ok: true, result: { ok: true } });
  await aliveP;

  hB.dispatchWin("pagehide", { persisted: false });
  await assert.rejects(() => hB.bridge.openArtifact(dstAid), (e) => e.code === "BRIDGE_DISPOSED");

  console.log("ALL_SDK_NAV_MATRIX_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node],
        input=js_harness,
        env={
            **dict(__import__("os").environ),
            "LA_SDK_ACTIVITY_JS": sdk_activity_path,
            "LA_SDK_JS": sdk_path,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ALL_SDK_NAV_MATRIX_OK" in proc.stdout


def test_sandbox_csp_exact_strings_empty_attrs_and_foreign_stack() -> None:
    """Verify exact byte-for-byte CSP output, empty rewritten attrs, self-closing scripts, and foreign stack."""
    origin = "https://artifacts.example.ts.net"
    aid = "art_csp99"

    assert sandbox_csp_meta_content(origin) == (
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
    assert sandbox_csp_meta_content(origin, aid) == (
        "default-src 'none'; "
        f"script-src 'unsafe-inline' {origin}/vendor/; "
        f"style-src 'unsafe-inline' {origin}/vendor/; "
        f"img-src data: blob: {origin}/vendor/ {origin}/media/{aid}/; "
        f"font-src data: {origin}/vendor/; "
        f"media-src data: blob: {origin}/media/{aid}/; "
        "connect-src 'none'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none';"
    )
    assert parent_csp_header(origin) == (
        "default-src 'self'; "
        f"script-src 'self' 'unsafe-inline' {origin}/vendor/; "
        f"style-src 'self' 'unsafe-inline' {origin}/vendor/; "
        f"img-src 'self' data: blob: {origin}/vendor/; "
        f"font-src 'self' data: {origin}/vendor/; "
        "media-src 'self' data: blob:; "
        "connect-src 'self'; "
        "frame-src 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )
    assert parent_csp_header(origin, aid) == (
        "default-src 'self'; "
        f"script-src 'self' 'unsafe-inline' {origin}/vendor/; "
        f"style-src 'self' 'unsafe-inline' {origin}/vendor/; "
        f"img-src 'self' data: blob: {origin}/vendor/ {origin}/media/{aid}/; "
        f"font-src 'self' data: {origin}/vendor/; "
        f"media-src 'self' data: blob: {origin}/media/{aid}/; "
        "connect-src 'self'; "
        "frame-src 'self'; "
        "object-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self';"
    )

    # Empty attribute list [] must NOT be mistaken for None (stripped tag).
    manifest = load_vendor_manifest()
    parser = _StructuralArtifactParser(public_origin=origin, manifest=manifest, artifact_id=aid)
    assert parser._filter_and_rewrite_tag("div", []) == []
    assert parser._filter_and_rewrite_tag("base", []) is None
    assert parser._filter_and_rewrite_tag("plaintext", []) is None

    # Self-closing <script/> in body expands to <script></script>.
    srcdoc_body_sc = assemble_srcdoc(
        '<div><script src="/vendor/chartjs.js" /></div>',
        public_origin=origin,
        artifact_id=aid,
        version=1,
        frame_nonce="fn",
        host_nonce="hn",
    )
    chart_file = manifest.libraries["chartjs"].filename
    assert f'<script src="{origin}/vendor/{chart_file}" crossorigin="anonymous"></script>' in srcdoc_body_sc

    # Foreign-content stack tracks <svg> -> <foreignObject> -> HTML -> pop back to foreign.
    p_fc = _StructuralArtifactParser(public_origin=origin, manifest=manifest, artifact_id=aid)
    p_fc.feed('<svg><style></style><foreignObject><style>div{color:red}</style></foreignObject><style></style></svg>')
    p_fc.close()
    assert not p_fc._in_foreign_content()
    assert p_fc._ns_stack == []
