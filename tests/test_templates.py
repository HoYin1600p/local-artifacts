"""Unit, security, sandbox, runtime JS, CLI, and packaging tests for built-in artifact templates."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from local_artifacts.mcp_client.cli import main as cli_main
from local_artifacts.mcp_client.client_base import substitute_media_placeholders
from local_artifacts.mcp_client.installer_skills import _load_skill_bundle
from local_artifacts.server.sandbox import assemble_srcdoc
from local_artifacts.templates import (
    ReviewGallerySpec,
    get_sample_data,
    get_template_info,
    get_template_schema,
    list_templates,
    render_review_gallery,
    render_template,
)


def _extract_inline_scripts(doc: str) -> list[str]:
    return re.findall(r'<script(?![^>]*type="application/json")[^>]*>(.*?)</script>', doc, flags=re.DOTALL)


def _extract_data_json_raw(doc: str) -> str:
    match = re.search(r'<script id="la-rg-data" type="application/json">(.*?)</script>', doc, flags=re.DOTALL)
    assert match is not None, "Missing la-rg-data script block"
    return match.group(1)


def _extract_hidden_refs(doc: str) -> list[tuple[str, str]]:
    tags = re.findall(r'<img\b[^>]*class="rg-hidden-ref"[^>]*>', doc)
    out: list[tuple[str, str]] = []
    for tag in tags:
        km = re.search(r'data-ref-key="([^"]*)"', tag)
        sm = re.search(r'src="([^"]*)"', tag)
        assert km is not None and sm is not None
        out.append((km.group(1), sm.group(1)))
    return out


def _run_gallery_runtime_in_node(
    tmp_path: Path,
    assembled_html: str,
    harness_js: str,
) -> dict[str, Any]:
    """Execute the actual rendered review-gallery script inside Node with a realistic DOM + bridge stub."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed in test environment")

    data_json_raw = _extract_data_json_raw(assembled_html)
    scripts = _extract_inline_scripts(assembled_html)
    # Last inline script in assembled_srcdoc is the gallery script
    gallery_js = scripts[-1]
    hidden_refs = _extract_hidden_refs(assembled_html)

    runner = f"""
"use strict";
const vm = require("vm");

function makeClassList(el) {{
  const set = new Set();
  return {{
    add(...cls) {{ cls.forEach(c => c && set.add(c)); el._syncClass(set); }},
    remove(...cls) {{ cls.forEach(c => set.delete(c)); el._syncClass(set); }},
    toggle(c, force) {{
      if (force === undefined) {{ if (set.has(c)) set.delete(c); else set.add(c); }}
      else if (force) set.add(c); else set.delete(c);
      el._syncClass(set);
    }},
    contains(c) {{ return set.has(c); }},
    _setFromString(s) {{ set.clear(); String(s || "").split(/\\s+/).filter(Boolean).forEach(c => set.add(c)); }},
    _toString() {{ return Array.from(set).join(" "); }}
  }};
}}

function makeEl(tag) {{
  const attrs = Object.create(null);
  const listeners = Object.create(null);
  const styleMap = Object.create(null);
  const el = {{
    tagName: String(tag || "div").toUpperCase(),
    children: [],
    parentNode: null,
    _text: "",
    value: "",
    checked: false,
    disabled: false,
    inert: false,
    complete: true,
    naturalWidth: 0,
    naturalHeight: 0,
    offsetWidth: 400,
    offsetHeight: 600,
    scrollTop: 0,
    style: new Proxy(styleMap, {{
      get(t, p) {{
        if (p === "setProperty") return (k, v) => {{ t[k] = String(v); }};
        if (p === "getPropertyValue") return (k) => t[k] || "";
        return t[p] || "";
      }},
      set(t, p, v) {{ t[p] = String(v); return true; }}
    }}),
    setAttribute(k, v) {{
      attrs[k] = String(v);
      if (k === "class") el.classList._setFromString(v);
      if (k === "id") el.id = String(v);
    }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; }},
    removeAttribute(k) {{ delete attrs[k]; }},
    appendChild(child) {{
      if (child && typeof child === "object") {{ child.parentNode = el; el.children.push(child); }}
      return child;
    }},
    addEventListener(type, fn) {{
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    }},
    dispatchEvent(type, ev) {{
      const event = Object.assign({{ type, target: el, preventDefault() {{}} }}, ev || {{}});
      const list = listeners[type] || [];
      return Promise.all(list.map(fn => fn(event)));
    }},
    click() {{ return el.dispatchEvent("click"); }},
    focus() {{ doc.activeElement = el; }},
    getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 400, height: 600 }}; }},
    setPointerCapture() {{}},
    releasePointerCapture() {{}},
    _syncClass(s) {{ attrs.class = Array.from(s).join(" "); }},
    get id() {{ return attrs.id || ""; }},
    set id(v) {{ attrs.id = String(v); }},
    get className() {{ return el.classList._toString(); }},
    set className(v) {{ el.classList._setFromString(v); attrs.class = el.classList._toString(); }},
    get src() {{ return attrs.src || ""; }},
    set src(v) {{ attrs.src = String(v); }},
    get alt() {{ return attrs.alt || ""; }},
    set alt(v) {{ attrs.alt = String(v); }},
    get htmlFor() {{ return attrs.for || ""; }},
    set htmlFor(v) {{ attrs.for = String(v); }},
    get textContent() {{
      if (!el.children.length) return el._text;
      return el._text + el.children.map(c => c.textContent || "").join("");
    }},
    set textContent(v) {{ el._text = String(v); el.children = []; }},
    querySelectorAll(sel) {{ return queryAll(el, sel); }},
    querySelector(sel) {{ return queryAll(el, sel)[0] || null; }}
  }};
  el.classList = makeClassList(el);
  return el;
}}

function matchesSel(node, sel) {{
  if (!node || !node.tagName) return false;
  if (sel === "img.rg-hidden-ref[data-ref-key]") {{
    return node.tagName === "IMG" && node.classList.contains("rg-hidden-ref") && node.getAttribute("data-ref-key") !== null;
  }}
  if (sel === "img[data-rg-media-ref]") {{
    return node.tagName === "IMG" && node.getAttribute("data-rg-media-ref") !== null;
  }}
  if (sel === "[data-pick-for]") return node.getAttribute("data-pick-for") !== null;
  if (sel === ".rg-fbtn") return node.classList.contains("rg-fbtn");
  if (sel === "img") return node.tagName === "IMG";
  if (sel === "button.rg-rbtn") return node.tagName === "BUTTON" && node.classList.contains("rg-rbtn");
  if (sel === "textarea") return node.tagName === "TEXTAREA";
  if (sel === 'input[type="checkbox"]') return node.tagName === "INPUT" && node.type === "checkbox";
  if (sel.startsWith(".")) return node.classList.contains(sel.slice(1));
  return false;
}}

function queryAll(root, sel) {{
  const res = [];
  function walk(n) {{
    if (!n || !n.children) return;
    for (const c of n.children) {{
      if (matchesSel(c, sel)) res.push(c);
      walk(c);
    }}
  }}
  walk(root);
  return res;
}}

const body = makeEl("body");
const docEl = makeEl("html");
docEl.appendChild(body);
const ids = Object.create(null);

function reg(tag, id) {{
  const e = makeEl(tag);
  e.id = id;
  ids[id] = e;
  body.appendChild(e);
  return e;
}}

const HIDDEN_REFS = {json.dumps(hidden_refs)};
for (const [k, s] of HIDDEN_REFS) {{
  const im = makeEl("img");
  im.className = "rg-hidden-ref";
  im.setAttribute("data-ref-key", k);
  im.setAttribute("src", s);
  body.appendChild(im);
}}

[
  ["div","rg-app"],["h1","rg-title"],["div","rg-subtitle"],["div","rg-vis-count"],
  ["div","rg-agent-reply"],["div","rg-stats"],["nav","rg-pager-top"],["nav","rg-pager-bottom"],
  ["input","rg-search"],["div","rg-filter-rows"],["section","rg-grid"],
  ["div","rg-submit-bar"],["div","rg-sb-txt"],["button","rg-sb-clear"],["button","rg-sb-go"],
  ["div","rg-modal-backdrop"],["div","rg-modal-content"],["button","rg-modal-close"],
  ["div","rg-lb-backdrop"],["div","rg-lb-stage"],["div","rg-lb-zoom-layer"],["div","rg-lb-crop"],
  ["img","rg-lb-img"],["div","rg-lb-cap"],["span","rg-lb-idx"],["button","rg-lb-zreset"],
  ["button","rg-lb-expand"],["svg","rg-lb-ico-expand"],["svg","rg-lb-ico-shrink"],
  ["button","rg-lb-close"],["button","rg-lb-prev"],["button","rg-lb-next"],
  ["button","rg-lb-zin"],["button","rg-lb-zout"]
].forEach(([t, i]) => reg(t, i));

const dataNode = reg("script", "la-rg-data");
dataNode.textContent = {json.dumps(data_json_raw)};

const docListeners = Object.create(null);
const winListeners = Object.create(null);
const doc = {{
  documentElement: docEl,
  body,
  activeElement: null,
  getElementById(id) {{ return ids[id] || null; }},
  createElement(tag) {{ return makeEl(tag); }},
  createTextNode(txt) {{ return {{ _text: String(txt), get textContent() {{ return this._text; }} }}; }},
  querySelectorAll(sel) {{ return queryAll(body, sel); }},
  querySelector(sel) {{ return queryAll(body, sel)[0] || null; }},
  addEventListener(type, fn) {{ (docListeners[type] ||= []).push(fn); }}
}};

const context = {{
  console,
  setTimeout,
  clearTimeout,
  Promise,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  JSON,
  RegExp,
  parseFloat,
  isFinite,
  requestAnimationFrame(fn) {{ fn(); }},
  navigator: {{}},
  document: doc,
  window: null,
  __ids: ids,
  __queryAll: (sel) => queryAll(body, sel),
}};
context.window = context;
context.addEventListener = (type, fn) => {{ (winListeners[type] ||= []).push(fn); }};
context.__gallerySource = {json.dumps(gallery_js)};

const vmCtx = vm.createContext(context);
const runPromise = vm.runInContext(`(async () => {{
{harness_js}
}})()`, vmCtx);
Promise.resolve(runPromise).then(res => {{
  process.stdout.write(JSON.stringify(res));
}}).catch(err => {{
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
}});
"""
    script_path = tmp_path / "run_gallery_runtime.js"
    script_path.write_text(runner, encoding="utf-8")
    proc = subprocess.run([node, str(script_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node runtime failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    return json.loads(proc.stdout)


def test_registry_lists_review_gallery_and_rejects_unknown() -> None:
    templates = list_templates()
    names = [t.name for t in templates]
    assert "review-gallery" in names

    info = get_template_info("review-gallery")
    assert info.name == "review-gallery"
    assert info.schema_version >= 1

    schema = get_template_schema("review-gallery")
    assert schema["type"] == "object"
    assert "items" in schema["properties"]
    assert "filter_groups" in schema["properties"]

    with pytest.raises(ValueError, match="Unknown template"):
        get_template_info("does-not-exist")


def test_render_sample_passes_sandbox_and_csp_cleanly() -> None:
    sample = get_sample_data("review-gallery")
    rendered = render_template("review-gallery", sample)

    assert "<!doctype html>" in rendered.lower()
    assert "<!--LA_RG_" not in rendered
    assert "innerHTML" not in rendered
    assert "rg-lb-expand" in rendered
    assert "la-lb-big" in rendered
    assert "100dvh" in rendered
    assert "100vw" in rendered
    assert 'img.loading = "lazy"' in rendered

    assembled = assemble_srcdoc(
        rendered,
        public_origin="https://artifacts.example.test",
        artifact_id="art_0123456789abcdef01234567",
        version=1,
        frame_nonce="f" * 64,
        host_nonce="h" * 64,
        title="Sample Review Gallery",
    )
    assert "Content-Security-Policy" in assembled
    assert "la-bootstrap" in assembled
    assert len(rendered.encode("utf-8")) < 128_000


def test_runtime_sprite_crop_and_direct_media_and_token_rotation(tmp_path: Path) -> None:
    spec: dict[str, Any] = {
        "title": "Sprite + Direct Gallery",
        "sheets": ["sheet_base", "sheet_angles"],
        "filter_groups": [
            {"key": "category", "label": "Category", "all_label": "All Categories"},
        ],
        "items": [
            {
                "id": "pack-1",
                "display_id": "#0001",
                "title": "Layered Jacket",
                "status": "REVIEW",
                "status_tone": "warn",
                "thumbnail": {"crop": {"alias": "sheet_base", "col": 0, "row": 0, "cols": 4, "rows": 4}},
                "views": [
                    {
                        "label": "Front",
                        "view_key": "front",
                        "dims": "1024x1536",
                        "crop": {"alias": "sheet_angles", "col": 1, "row": 0, "cols": 3, "rows": 3},
                    },
                    {
                        "label": "Detail",
                        "view_key": "detail",
                        "src": "media:closeup_01",
                    },
                ],
                "reference": {"crop": {"alias": "sheet_base", "col": 0, "row": 0, "cols": 4, "rows": 4}},
                "filters": {"category": ["Apparel", "Apparel"]},
                "submit_meta": {"memo": "literal media:sheet_base text stays untouched"},
            }
        ],
    }

    html_out = render_review_gallery(spec)
    assert 'data-ref-key="alias:sheet_base"' in html_out
    assert 'src="media:sheet_base"' in html_out
    assert 'loading="lazy"' in html_out
    assert 'data-ref-key="alias:closeup_01"' in html_out

    aid = "art_abcdef0123456789abcdef01"
    replaced = substitute_media_placeholders(
        html_out,
        {
            "sheet_base": f"/media/{aid}/med_1111111111111111",
            "sheet_angles": f"/media/{aid}/med_2222222222222222",
            "closeup_01": f"/media/{aid}/med_3333333333333333",
        },
    )
    assembled = assemble_srcdoc(
        replaced,
        public_origin="https://artifacts.example.test",
        artifact_id=aid,
        version=2,
        frame_nonce="a" * 64,
        host_nonce="b" * 64,
        media_token="9999999999.oldtok",
    )

    harness = """
let currentTok = "9999999999.oldtok";
let onMediaCb = null;
window.ArtifactBridge = {
  getState: () => ({}),
  saveState: async () => ({ stateRevision: 1 }),
  submit: async () => ({}),
  setDirty: () => {},
  notify: () => {},
  ready: () => {},
  mediaUrl: (u) => {
    const clean = String(u).split("?")[0];
    const abs = clean.startsWith("http") ? clean : ("https://artifacts.example.test" + clean);
    return abs + "?mt=" + currentTok;
  },
  onMediaChanged: (fn) => { onMediaCb = fn; },
  onStateChanged: () => {},
  onHostMessage: () => {},
  onBeforeReload: () => {},
};
eval(window.__gallerySource);

const card = __ids["rg-grid"].children[0];
const gridImgSrc = card.querySelector("img").getAttribute("src");

// Simulate token-only rotation (no onMediaChanged fired)
currentTok = "9999999999.newtok";
await card.click();
const modalImgs = __ids["rg-modal-content"].querySelectorAll("img").map(i => i.getAttribute("src"));

// Verify literal submit_meta memo was NOT clobbered by placeholder substitution
const parsedSpec = JSON.parse(__ids["la-rg-data"].textContent);
const memo = parsedSpec.items[0].submit_meta.memo;
const catCount = parsedSpec.filter_groups[0].options[0].count;

// Simulate onMediaChanged rotation updating rendered grid & modal images
onMediaCb({
  action: "sync",
  media: [
    { media_id: "med_1111111111111111", src: "/media/art_abcdef0123456789abcdef01/med_1111111111111111", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_1111111111111111?mt=9999999999.newtok" },
    { media_id: "med_2222222222222222", src: "/media/art_abcdef0123456789abcdef01/med_2222222222222222", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_2222222222222222?mt=9999999999.newtok" },
    { media_id: "med_3333333333333333", src: "/media/art_abcdef0123456789abcdef01/med_3333333333333333", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_3333333333333333?mt=9999999999.newtok" }
  ]
});
const gridImgAfterSync = card.querySelector("img").getAttribute("src");

// Simulate empty media snapshot clearing removed image
onMediaCb({ action: "deleted", media: [] });
const gridImgAfterEmpty = card.querySelector("img").getAttribute("src");

return { gridImgSrc, modalImgs, memo, catCount, gridImgAfterSync, gridImgAfterEmpty };
"""
    res = _run_gallery_runtime_in_node(tmp_path, assembled, harness)
    assert res["gridImgSrc"] == f"https://artifacts.example.test/media/{aid}/med_1111111111111111?mt=9999999999.oldtok"
    assert res["modalImgs"] == [
        f"https://artifacts.example.test/media/{aid}/med_2222222222222222?mt=9999999999.newtok",
        f"https://artifacts.example.test/media/{aid}/med_3333333333333333?mt=9999999999.newtok",
        f"https://artifacts.example.test/media/{aid}/med_1111111111111111?mt=9999999999.newtok",
    ]
    assert res["memo"] == "literal media:sheet_base text stays untouched"
    assert res["catCount"] == 1
    assert res["gridImgAfterSync"].endswith("?mt=9999999999.newtok")
    assert res["gridImgAfterEmpty"] is None


def test_runtime_state_preservation_orphan_pruning_and_submit_lock(tmp_path: Path) -> None:
    sample = get_sample_data("review-gallery")
    # Also test per-item actions=[] disabling review panel for item-001
    sample["items"][0]["actions"] = []
    rendered = render_review_gallery(sample)
    assembled = assemble_srcdoc(
        rendered,
        public_origin="https://artifacts.example.test",
        artifact_id="art_0123456789abcdef01234567",
        version=1,
        frame_nonce="f" * 64,
        host_nonce="h" * 64,
    )

    harness = """
let serverState = {
  agent_notes: "must survive",
  decisions: {
    "removed-orphan": { item_id: "removed-orphan", decision: "REJECTED", views: [], note: "stale" }
  }
};
let saveCalls = [];
let submitCalls = [];
let resolveSubmit = null;
let onStateCb = null;

window.ArtifactBridge = {
  getState: () => JSON.parse(JSON.stringify(serverState)),
  saveState: async (st, opts) => {
    saveCalls.push({ st, opts });
    serverState = JSON.parse(JSON.stringify(st));
    return { stateRevision: saveCalls.length };
  },
  submit: (action, payload, opts) => {
    submitCalls.push({ action, payload, opts });
    return new Promise((res) => {
      resolveSubmit = () => {
        if (opts && opts.state) serverState = JSON.parse(JSON.stringify(opts.state));
        res({ ok: true });
      };
    });
  },
  setDirty: () => {},
  notify: () => {},
  ready: () => {},
  onStateChanged: (fn) => { onStateCb = fn; },
  onHostMessage: () => {},
  onMediaChanged: () => {},
  onBeforeReload: () => {},
};
eval(window.__gallerySource);

// 1. Orphan decision should NOT appear queued
const initialBarOpen = __ids["rg-submit-bar"].classList.contains("show");

// 2. item-001 has actions: [] so modal should have zero action buttons
const card1 = __ids["rg-grid"].children[0];
await card1.click();
const item1Buttons = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn").length;
await __ids["rg-modal-close"].click();

// 3. Pick Approve on item-002; verify sibling key 'agent_notes' survives saveState
const card2 = __ids["rg-grid"].children[1];
await card2.click();
const approveBtn = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await approveBtn.click();
const savedHasSibling = saveCalls.length === 1 && saveCalls[0].st.agent_notes === "must survive";

// 4. Click Submit; while pending, verify Clear & modal action buttons are locked
const submitPromise = __ids["rg-sb-go"].click();
await new Promise(r => setTimeout(r, 10));
const lockedWhilePending = __ids["rg-sb-clear"].disabled && __ids["rg-sb-go"].disabled && approveBtn.disabled;
const submittedIds = submitCalls[0].payload.decisions.map(d => d.item_id);
const submitStateHasSibling = submitCalls[0].opts.state.agent_notes === "must survive";

// Resolve submit and verify NO redundant post-submit saveState call occurred
const savesBeforeResolve = saveCalls.length;
resolveSubmit();
await submitPromise;
const savesAfterResolve = saveCalls.length;
const barHiddenAfterSubmit = !__ids["rg-submit-bar"].classList.contains("show");

// 5. Remote state reset to {} clears queued picks cleanly
await approveBtn.click();
const queuedBeforeReset = __ids["rg-submit-bar"].classList.contains("show");
onStateCb({ state: {} });
const queuedAfterReset = __ids["rg-submit-bar"].classList.contains("show");

return {
  initialBarOpen,
  item1Buttons,
  savedHasSibling,
  lockedWhilePending,
  submittedIds,
  submitStateHasSibling,
  redundantPostSubmitSave: savesAfterResolve !== savesBeforeResolve,
  barHiddenAfterSubmit,
  queuedBeforeReset,
  queuedAfterReset,
};
"""
    res = _run_gallery_runtime_in_node(tmp_path, assembled, harness)
    assert res == {
        "initialBarOpen": False,
        "item1Buttons": 0,
        "savedHasSibling": True,
        "lockedWhilePending": True,
        "submittedIds": ["item-002"],
        "submitStateHasSibling": True,
        "redundantPostSubmitSave": False,
        "barHiddenAfterSubmit": True,
        "queuedBeforeReset": True,
        "queuedAfterReset": False,
    }


def test_xss_and_script_breakout_escaping() -> None:
    evil = '</script><img src=x onerror="alert(1)">'
    spec = {
        "title": evil,
        "subtitle": evil,
        "items": [
            {
                "id": "evil-1",
                "display_id": evil[:30],
                "title": evil,
                "summary": evil,
                "thumbnail": {"src": "media:safe_sheet"},
            }
        ],
    }
    rendered = render_review_gallery(spec)
    assert "</script><img" not in rendered
    assert "<title>&lt;/script&gt;&lt;img" in rendered
    assert "\\u003c/script\\u003e" in rendered


@pytest.mark.parametrize(
    "bad_src",
    [
        "javascript:alert(1)",
        "vbscript:msgbox(1)",
        "data:text/html;base64,PHNjcmlwdD4=",
        "data:image/svg+xml;base64,PHN2Zz4=",
        "https://cdn.example.com/blocked.png",
        "http://example.com/blocked.jpg",
        "/media/art_1234567890abcdef/med_1111111111111111?mt=expired",
        "media:../etc/passwd",
        "media:bad alias with spaces",
        "",
        "   ",
    ],
)
def test_unsafe_and_csp_blocked_image_sources_rejected(bad_src: str) -> None:
    with pytest.raises(ValidationError):
        ReviewGallerySpec.model_validate(
            {
                "items": [
                    {
                        "id": "x1",
                        "title": "Bad",
                        "thumbnail": {"src": bad_src},
                    }
                ]
            }
        )


def test_uppercase_media_prefix_normalized() -> None:
    spec = ReviewGallerySpec.model_validate(
        {
            "items": [
                {
                    "id": "norm-1",
                    "title": "Normalized",
                    "thumbnail": {"src": "MEDIA:sheet_01"},
                }
            ]
        }
    )
    assert spec.items[0].thumbnail.src == "media:sheet_01"
    rendered = render_review_gallery(spec)
    assert 'data-ref-key="alias:sheet_01"' in rendered
    assert 'src="media:sheet_01"' in rendered


def test_validation_catches_edge_cases_and_reserved_keys() -> None:
    # Crop bounds
    with pytest.raises(ValidationError, match="col"):
        ReviewGallerySpec.model_validate(
            {
                "items": [
                    {
                        "id": "a",
                        "title": "Out of bounds col",
                        "thumbnail": {"crop": {"alias": "s1", "col": 4, "row": 0, "cols": 4, "rows": 4}},
                    }
                ]
            }
        )

    # Mutual exclusivity of src and crop
    with pytest.raises(ValidationError, match="only one"):
        ReviewGallerySpec.model_validate(
            {
                "items": [
                    {
                        "id": "both",
                        "title": "Both",
                        "thumbnail": {
                            "src": "media:s1",
                            "crop": {"alias": "s1", "col": 0, "row": 0, "cols": 2, "rows": 2},
                        },
                    }
                ]
            }
        )

    # Zero denominator & Unicode digits in aspect_ratio must raise ValidationError (never ZeroDivisionError)
    for bad_ar in ("1 / 0", "0 / 0", "0", "1;background:red", "٢ / ٣"):
        with pytest.raises(ValidationError):
            ReviewGallerySpec.model_validate(
                {
                    "items": [
                        {
                            "id": "ar1",
                            "title": "Bad AR",
                            "thumbnail": {"src": "media:a", "aspect_ratio": bad_ar},
                        }
                    ]
                }
            )

    # Duplicate item IDs, filter group keys, action IDs, and view keys
    with pytest.raises(ValidationError, match="Duplicate"):
        ReviewGallerySpec.model_validate(
            {
                "items": [
                    {"id": "dup", "title": "One", "thumbnail": {"src": "media:a"}},
                    {"id": "dup", "title": "Two", "thumbnail": {"src": "media:b"}},
                ]
            }
        )

    with pytest.raises(ValidationError, match="Duplicate filter_group"):
        ReviewGallerySpec.model_validate(
            {
                "filter_groups": [{"key": "cat"}, {"key": "cat"}],
            }
        )

    with pytest.raises(ValidationError, match="Duplicate resolved view key"):
        ReviewGallerySpec.model_validate(
            {
                "items": [
                    {
                        "id": "vdup",
                        "title": "Dup views",
                        "thumbnail": {"src": "media:a"},
                        "views": [
                            {"label": "Front", "src": "media:a"},
                            {"label": "Front", "src": "media:b"},
                        ],
                    }
                ]
            }
        )

    # Reserved JS prototype property names & submit_meta collisions
    for bad_key in ("__proto__", "constructor", "prototype"):
        with pytest.raises(ValidationError, match="reserved JS prototype"):
            ReviewGallerySpec.model_validate({"state_key": bad_key})
        with pytest.raises(ValidationError, match="reserved JS prototype"):
            ReviewGallerySpec.model_validate(
                {"items": [{"id": bad_key, "title": "Proto", "thumbnail": {"src": "media:a"}}]}
            )

    for reserved in ("decision", "review_revision"):
        with pytest.raises(ValidationError, match="reserved decision field"):
            ReviewGallerySpec.model_validate(
                {
                    "items": [
                        {
                            "id": "m1",
                            "title": "Collide",
                            "thumbnail": {"src": "media:a"},
                            "submit_meta": {reserved: "FORGED"},
                        }
                    ]
                }
            )

    # Bad page link URL
    with pytest.raises(ValidationError, match="page link"):
        ReviewGallerySpec.model_validate({"page_links": [{"label": "Evil", "url": "javascript:alert(1)"}]})


def test_page_links_bare_artifact_id_normalization_and_rejection() -> None:
    aid = "art_0123456789abcdef01234567"
    spec = ReviewGallerySpec.model_validate(
        {
            "page_links": [
                {"label": "Page 1", "url": aid},
                {"label": "Page 2", "url": f"  {aid}  "},
                {"label": "Same origin", "url": f"/a/{aid}"},
                {"label": "External", "url": "https://example.test/docs"},
            ]
        }
    )
    assert spec.page_links[0].url == f"/a/{aid}"
    assert spec.page_links[1].url == f"/a/{aid}"
    assert spec.page_links[2].url == f"/a/{aid}"
    assert spec.page_links[3].url == "https://example.test/docs"

    for bad_id in (
        "art_short",
        "art_0123456789ABCDEF01234567",
        "art_0123456789abcdefg",
        "art_" + "a" * 65,
        f"{aid}?foo=bar",
        f"{aid}#frag",
        f"{aid}/extra",
        "../art_0123456789abcdef01234567",
    ):
        with pytest.raises(ValidationError, match="page link"):
            ReviewGallerySpec.model_validate({"page_links": [{"label": "Bad", "url": bad_id}]})


def test_runtime_page_links_navigation_fallbacks_and_save_dirty_race(tmp_path: Path) -> None:
    aid_a = "art_111111111111111111111111"
    aid_b = "art_222222222222222222222222"
    aid_c = "art_333333333333333333333333"
    ext_url = "https://docs.example.test/guide"

    sample = get_sample_data("review-gallery")
    sample["page_links"] = [
        {"label": "Active", "url": aid_a, "active": True},
        {"label": "Next", "url": aid_a},
        {"label": "Cancel", "url": aid_b},
        {"label": "Fail", "url": aid_c},
        {"label": "External", "url": ext_url},
    ]
    rendered = render_review_gallery(sample)
    assembled = assemble_srcdoc(
        rendered,
        public_origin="https://artifacts.example.test",
        artifact_id=aid_a,
        version=1,
        frame_nonce="f" * 64,
        host_nonce="h" * 64,
    )

    harness = """
let openCalls = [];
let notifications = [];
let clipboardWrites = [];
let dirtyHistory = [];
let currentDirty = false;
let pendingSaves = [];

navigator.clipboard = {
  writeText: (txt) => {
    clipboardWrites.push(String(txt));
    return Promise.resolve();
  }
};

window.ArtifactBridge = {
  getState: () => ({}),
  saveState: () => new Promise((res) => { pendingSaves.push(res); }),
  submit: async () => ({}),
  setDirty: (d) => { currentDirty = Boolean(d); dirtyHistory.push(currentDirty); },
  notify: (msg, level) => { notifications.push({ msg: String(msg), level: String(level) }); },
  ready: () => {},
  openArtifact: (target, opts) => {
    openCalls.push({ target, opts });
    if (target.endsWith("222222222222222222222222")) {
      return Promise.reject({ code: "USER_CANCELLED", message: "Cancelled" });
    }
    if (target.endsWith("333333333333333333333333")) {
      return Promise.reject({ code: "WRITE_FAILED", message: "Pre-navigation save failed" });
    }
    if (target.startsWith("https://")) {
      return Promise.reject({ code: "INVALID_ARTIFACT_ID", message: "Not an artifact URL" });
    }
    return Promise.resolve({ artifactId: target, requested: true, navigated: true, newTab: false, sameArtifact: false });
  },
  onStateChanged: () => {},
  onHostMessage: () => {},
  onMediaChanged: () => {},
  onBeforeReload: () => {},
};
eval(window.__gallerySource);

const pagerChildren = __ids["rg-pager-top"].children;
// [0] = "Pages:" label, [1] = Active span, [2] = Next <a>, [3] = Cancel <a>, [4] = Fail <a>, [5] = External <a>
const linkNext = pagerChildren[2];
const linkCancel = pagerChildren[3];
const linkFail = pagerChildren[4];
const linkExt = pagerChildren[5];

// 1. Modifier click does NOT intercept or call openArtifact
let modPrevented = false;
await linkNext.dispatchEvent("click", { button: 0, ctrlKey: true, preventDefault() { modPrevented = true; } });
const openCountAfterMod = openCalls.length;

// 2. Primary unmodified click calls bridge.openArtifact(url, { newTab: false })
let primaryPrevented = false;
await linkNext.dispatchEvent("click", { button: 0, preventDefault() { primaryPrevented = true; } });
await new Promise(r => setTimeout(r, 10));

// 3. USER_CANCELLED aborts silently (no notification, no clipboard write)
const notifBeforeCancel = notifications.length;
const clipBeforeCancel = clipboardWrites.length;
await linkCancel.dispatchEvent("click", { button: 0 });
await new Promise(r => setTimeout(r, 10));
const cancelSilent = notifications.length === notifBeforeCancel && clipboardWrites.length === clipBeforeCancel;

// 4. WRITE_FAILED notifies warning WITHOUT clobbering clipboard
const clipBeforeFail = clipboardWrites.length;
await linkFail.dispatchEvent("click", { button: 0 });
await new Promise(r => setTimeout(r, 10));
const failNotif = notifications[notifications.length - 1];
const failSkippedClipboard = clipboardWrites.length === clipBeforeFail;

// 5. INVALID_ARTIFACT_ID falls back to clipboard copy + info toast
await linkExt.dispatchEvent("click", { button: 0 });
await new Promise(r => setTimeout(r, 10));
const extClipboard = clipboardWrites[clipboardWrites.length - 1];
const extNotif = notifications[notifications.length - 1];

// 6. Save dirty-clear race: save A resolves while save B is still queued -> stays dirty!
const card1 = __ids["rg-grid"].children[0];
await card1.click();
const approveBtn1 = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await approveBtn1.click(); // enqueue save A
await __ids["rg-modal-close"].click();

const card2 = __ids["rg-grid"].children[1];
await card2.click();
const approveBtn2 = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await approveBtn2.click(); // enqueue save B
const savesQueued = pendingSaves.length;
pendingSaves[0]({ stateRevision: 1 }); // resolve save A first
await new Promise(r => setTimeout(r, 10));
const dirtyAfterSaveA = currentDirty;
pendingSaves[1]({ stateRevision: 2 }); // resolve save B (latest)
await new Promise(r => setTimeout(r, 10));
const dirtyAfterSaveB = currentDirty;

// 7. Local note & view edits before any decision mark dirty immediately
await __ids["rg-modal-close"].click();
await __ids["rg-sb-clear"].click();
pendingSaves[pendingSaves.length - 1]({ stateRevision: 3 });
await new Promise(r => setTimeout(r, 10));
currentDirty = false;
await card1.click();
const noteEl = __ids["rg-modal-content"].querySelector("textarea");
noteEl.value = "draft note before decision";
await noteEl.dispatchEvent("input");
const dirtyAfterDraftNote = currentDirty;

currentDirty = false;
const viewCb = __ids["rg-modal-content"].querySelector('input[type="checkbox"]');
viewCb.checked = true;
await viewCb.dispatchEvent("change");
const dirtyAfterDraftView = currentDirty;

// Clear draft note and checkbox -> clears dirty cleanly when no drafts or saves remain
noteEl.value = "";
await noteEl.dispatchEvent("input");
const dirtyAfterClearNoteOnly = currentDirty;
viewCb.checked = false;
await viewCb.dispatchEvent("change");
const dirtyAfterClearAllDrafts = currentDirty;

// 8. Opus #3 regression: type draft note on item A (no decision), approve item B ->
//    save B completes -> dirty MUST remain true (do NOT clear to false)!
noteEl.value = "unsaved draft on A";
await noteEl.dispatchEvent("input");
await __ids["rg-modal-close"].click();

await card2.click();
const approveBtn2Again = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await approveBtn2Again.click();
pendingSaves[pendingSaves.length - 1]({ stateRevision: 4 });
await new Promise(r => setTimeout(r, 10));
const dirtyAfterSaveBWithDraftA = currentDirty;

return {
  modPrevented,
  openCountAfterMod,
  primaryPrevented,
  firstOpenCall: openCalls[0],
  cancelSilent,
  failNotif,
  failSkippedClipboard,
  extClipboard,
  extNotif,
  savesQueued,
  dirtyAfterSaveA,
  dirtyAfterSaveB,
  dirtyAfterDraftNote,
  dirtyAfterDraftView,
  dirtyAfterClearNoteOnly,
  dirtyAfterClearAllDrafts,
  dirtyAfterSaveBWithDraftA,
};
"""
    res = _run_gallery_runtime_in_node(tmp_path, assembled, harness)
    assert res["modPrevented"] is False
    assert res["openCountAfterMod"] == 0
    assert res["primaryPrevented"] is True
    assert res["firstOpenCall"] == {"target": f"/a/{aid_a}", "opts": {"newTab": False}}
    assert res["cancelSilent"] is True
    assert res["failNotif"] == {"msg": "Pre-navigation save failed", "level": "warning"}
    assert res["failSkippedClipboard"] is True
    assert res["extClipboard"] == ext_url
    assert res["extNotif"] == {"msg": "Link copied to clipboard.", "level": "info"}
    assert res["savesQueued"] == 2
    assert res["dirtyAfterSaveA"] is True
    assert res["dirtyAfterSaveB"] is False
    assert res["dirtyAfterDraftNote"] is True
    assert res["dirtyAfterDraftView"] is True
    assert res["dirtyAfterClearNoteOnly"] is True
    assert res["dirtyAfterClearAllDrafts"] is False
    assert res["dirtyAfterSaveBWithDraftA"] is True

    # 8. Standalone preview without bridge.openArtifact and without clipboard API shows visible URL fallback
    standalone_harness = """
navigator.clipboard = undefined;
window.ArtifactBridge = null;
eval(window.__gallerySource);

const linkNext = __ids["rg-pager-top"].children[2];
let prevented = false;
await linkNext.dispatchEvent("click", { button: 0, preventDefault() { prevented = true; } });
await new Promise(r => setTimeout(r, 10));
return {
  prevented,
  bannerText: __ids["rg-agent-reply"].textContent,
  bannerDisplay: __ids["rg-agent-reply"].style.display,
};
"""
    standalone_res = _run_gallery_runtime_in_node(tmp_path, assembled, standalone_harness)
    assert standalone_res["prevented"] is True
    assert f"/a/{aid_a}" in standalone_res["bannerText"]
    assert standalone_res["bannerDisplay"] == "block"


def test_runtime_dirty_reconciliation_round3(tmp_path: Path) -> None:
    """Cover Round 3 dirty-state reconciliation invariants:
    - submit with undecided draft note on item A keeps dirty true
    - draft typed on undecided item A while decision save is in flight stays dirty after save resolves
    - failed decision save followed by typing & erasing a draft note never calls setDirty(false)
    - remote edit updating a decided item's note does not stay falsely dirty once undecided drafts clear
    """
    sample = get_sample_data("review-gallery")
    rendered = render_review_gallery(sample)
    assembled = assemble_srcdoc(
        rendered,
        public_origin="https://artifacts.example.test",
        artifact_id="art_0123456789abcdef01234567",
        version=1,
        frame_nonce="f" * 64,
        host_nonce="h" * 64,
    )

    harness = """
let dirtyEvents = [];
let currentDirty = false;
let pendingSaves = [];
let failNextSave = false;
let serverState = {};
let onStateCb = null;

window.ArtifactBridge = {
  getState: () => JSON.parse(JSON.stringify(serverState)),
  saveState: (st) => {
    const snap = JSON.parse(JSON.stringify(st));
    if (failNextSave) {
      failNextSave = false;
      return Promise.reject(new Error("save boom"));
    }
    return new Promise((res) => {
      pendingSaves.push(() => {
        serverState = snap;
        res({ stateRevision: pendingSaves.length });
      });
    });
  },
  submit: async (action, payload, opts) => {
    serverState = opts && opts.state ? JSON.parse(JSON.stringify(opts.state)) : {};
    return { ok: true };
  },
  setDirty: (d) => { currentDirty = Boolean(d); dirtyEvents.push(currentDirty); },
  notify: () => {},
  ready: () => {},
  onStateChanged: (fn) => { onStateCb = fn; },
  onHostMessage: () => {},
  onMediaChanged: () => {},
  onBeforeReload: () => {},
};
eval(window.__gallerySource);

const card1 = __ids["rg-grid"].children[0];
const card2 = __ids["rg-grid"].children[1];

// 1. Draft note on undecided item A, approve item B, submit -> dirty stays true AFTER submit
await card1.click();
let note1 = __ids["rg-modal-content"].querySelector("textarea");
note1.value = "undecided draft on A";
await note1.dispatchEvent("input");
await __ids["rg-modal-close"].click();

await card2.click();
await __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0].click();
pendingSaves.shift()();
await new Promise(r => setTimeout(r, 10));
await __ids["rg-modal-close"].click();

const eventsBeforeSubmit = dirtyEvents.length;
await __ids["rg-sb-go"].click();
await new Promise(r => setTimeout(r, 10));
const dirtyEventsAfterSubmit = dirtyEvents.slice(eventsBeforeSubmit);
const dirtyAfterSubmit = currentDirty;

// Clear draft on A so state becomes clean again
await card1.click();
note1 = __ids["rg-modal-content"].querySelector("textarea");
note1.value = "";
await note1.dispatchEvent("input");
await __ids["rg-modal-close"].click();
const dirtyAfterClearingA = currentDirty;

// 2. Start decision save on B, type draft note on undecided A while save is in flight,
//    then resolve save B -> setDirty(true) emitted AFTER save B resolves
await card2.click();
await __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0].click();
await __ids["rg-modal-close"].click();

await card1.click();
note1 = __ids["rg-modal-content"].querySelector("textarea");
note1.value = "draft while save B in flight";
await note1.dispatchEvent("input");
await __ids["rg-modal-close"].click();

const eventsBeforeSaveBResolve = dirtyEvents.length;
pendingSaves.shift()();
await new Promise(r => setTimeout(r, 10));
const dirtyEventsOnSaveBResolve = dirtyEvents.slice(eventsBeforeSaveBResolve);
const dirtyAfterSaveBResolve = currentDirty;

// 3. Remote edit via onStateChanged updates decided item B's note ->
//    clearing undecided draft on A results in setDirty(false) (no false-dirty from B)
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "APPROVED", views: [], note: "remote edited note" }
    }
  }
});
await card1.click();
note1 = __ids["rg-modal-content"].querySelector("textarea");
note1.value = "";
await note1.dispatchEvent("input");
await __ids["rg-modal-close"].click();
const dirtyAfterRemoteEditAndClearA = currentDirty;

// 4. Failed decision save, then type & erase draft note on undecided A ->
//    setDirty(false) is NEVER called (host stays dirty)
failNextSave = true;
const eventsBeforeFail = dirtyEvents.length;
await card2.click();
await __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0].click();
await new Promise(r => setTimeout(r, 10));
await __ids["rg-modal-close"].click();

await card1.click();
note1 = __ids["rg-modal-content"].querySelector("textarea");
note1.value = "temp draft after fail";
await note1.dispatchEvent("input");
note1.value = "";
await note1.dispatchEvent("input");
await __ids["rg-modal-close"].click();
const dirtyEventsAfterFail = dirtyEvents.slice(eventsBeforeFail);
const dirtyAfterFailAndErase = currentDirty;

// 5. Remote onStateChanged with NO decision change does NOT clear lastSaveFailed
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "APPROVED", views: [], note: "remote edited note" }
    },
    other_meta: 1
  }
});
const dirtyAfterUnrelatedRemote = currentDirty;

// 5b. Authoritative remote decision update clears lastSaveFailed when no pending drafts remain
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "APPROVED", views: [], note: "remote resolved" }
    }
  }
});
const dirtyAfterRemoteClearsFailure = currentDirty;

// 6. Unsaved view checkbox toggled on a non-view-action decided item counts as pending draft,
//    persists when reopening, and survives an unrelated remote update + cancelled submit
await card2.click();
const viewChk = __ids["rg-modal-content"].querySelector('input[type="checkbox"]');
if (!viewChk) throw new Error("expected view checkbox in modal");
viewChk.checked = true;
await viewChk.dispatchEvent("change");
const dirtyAfterNonViewDecidedCheckbox = currentDirty;
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "APPROVED", views: [], note: "remote resolved" }
    }
  }
});
const dirtyAfterSameRemotePreservesViews = currentDirty;
await __ids["rg-modal-close"].click();
await card2.click();
const viewChkReopened = __ids["rg-modal-content"].querySelector('input[type="checkbox"]');
const checkboxPersistedOnReopen = Boolean(viewChkReopened && viewChkReopened.checked);
await __ids["rg-modal-close"].click();

// 7. Remote decision change from a requires_views action to non-view APPROVED clears stale draftViews -> CLEAN
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "REDO_VIEW", views: ["front"], note: "" }
    }
  }
});
onStateCb({
  state: {
    decisions: {
      "item-002": { item_id: "item-002", decision: "APPROVED", views: [], note: "" }
    }
  }
});
const dirtyAfterRemoteClearsStaleViews = currentDirty;

return {
  dirtyEventsAfterSubmit,
  dirtyAfterSubmit,
  dirtyAfterClearingA,
  dirtyEventsOnSaveBResolve,
  dirtyAfterSaveBResolve,
  dirtyAfterRemoteEditAndClearA,
  dirtyEventsAfterFail,
  dirtyAfterFailAndErase,
  dirtyAfterUnrelatedRemote,
  dirtyAfterRemoteClearsFailure,
  dirtyAfterNonViewDecidedCheckbox,
  dirtyAfterSameRemotePreservesViews,
  checkboxPersistedOnReopen,
  dirtyAfterRemoteClearsStaleViews,
};
"""
    res = _run_gallery_runtime_in_node(tmp_path, assembled, harness)
    assert res["dirtyAfterSubmit"] is True
    assert res["dirtyEventsAfterSubmit"][-1] is True
    assert False not in res["dirtyEventsAfterSubmit"]
    assert res["dirtyAfterClearingA"] is False
    assert res["dirtyAfterSaveBResolve"] is True
    assert res["dirtyEventsOnSaveBResolve"] == [True]
    assert res["dirtyAfterRemoteEditAndClearA"] is False
    assert res["dirtyAfterFailAndErase"] is True
    assert False not in res["dirtyEventsAfterFail"]
    assert res["dirtyAfterUnrelatedRemote"] is True
    assert res["dirtyAfterRemoteClearsFailure"] is False
    assert res["dirtyAfterNonViewDecidedCheckbox"] is True
    assert res["dirtyAfterSameRemotePreservesViews"] is True
    assert res["checkboxPersistedOnReopen"] is True
    assert res["dirtyAfterRemoteClearsStaleViews"] is False


def test_rendered_javascript_parses_cleanly_with_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed in test environment")
    rendered = render_template("review-gallery", get_sample_data("review-gallery"))
    scripts = _extract_inline_scripts(rendered)
    assert len(scripts) == 1
    js_path = tmp_path / "review_gallery.js"
    js_path.write_text(scripts[0], encoding="utf-8")
    proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_cli_template_subcommands_bom_stdin_and_utf8_roundtrip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_main(["template", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(t["name"] == "review-gallery" for t in listed["templates"])

    assert cli_main(["template", "schema", "review-gallery"]) == 0
    schema = json.loads(capsys.readouterr().out)
    assert "properties" in schema

    assert cli_main(["template", "sample", "review-gallery"]) == 0
    sample_obj = json.loads(capsys.readouterr().out)
    assert len(sample_obj["items"]) == 2

    # UTF-8 BOM file input
    bom_file = tmp_path / "spec_bom.json"
    bom_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(sample_obj, ensure_ascii=False).encode("utf-8"))
    out_html = tmp_path / "out.html"
    assert cli_main(["template", "render", "review-gallery", "--data-file", str(bom_file), "-o", str(out_html), "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ok"] is True
    assert "Sample Multi-View Review Gallery" in out_html.read_text(encoding="utf-8")

    # Stdin '-' input
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(sample_obj)))
    assert cli_main(["template", "render", "review-gallery", "--data-file", "-"]) == 0
    stdin_html = capsys.readouterr().out
    assert "Sample Multi-View Review Gallery" in stdin_html

    # Subprocess roundtrip with PYTHONUTF8=0 (guards against cp1252 Windows stdout corruption)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    p_sample = subprocess.run(
        [sys.executable, "-m", "local_artifacts.mcp_client.cli", "template", "sample", "review-gallery"],
        capture_output=True,
        env=env,
        check=False,
    )
    assert p_sample.returncode == 0, p_sample.stderr.decode("utf-8", errors="replace")
    sub_spec = tmp_path / "sub_spec.json"
    sub_spec.write_bytes(p_sample.stdout)
    p_render = subprocess.run(
        [sys.executable, "-m", "local_artifacts.mcp_client.cli", "template", "render", "review-gallery", "--data-file", str(sub_spec)],
        capture_output=True,
        env=env,
        check=False,
    )
    assert p_render.returncode == 0, p_render.stderr.decode("utf-8", errors="replace")
    assert "Sample Multi-View Review Gallery" in p_render.stdout.decode("utf-8")


def test_cli_publish_and_update_template_flags(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(json.dumps(get_sample_data("review-gallery")), encoding="utf-8")

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None
    mock_client.publish_with_media.return_value = {"artifact_id": "art_1", "url": "https://x/a/art_1", "version": 1}
    mock_client.update_with_media.return_value = {"artifact_id": "art_1", "url": "https://x/a/art_1", "version": 2}
    mock_cfg = MagicMock(client_id="ws-test")

    with patch("local_artifacts.mcp_client.cli._load_client", return_value=(mock_cfg, mock_client)):
        # publish --template --template-data succeeds
        rc = cli_main(
            ["publish", "--title", "T", "--template", "review-gallery", "--template-data", str(spec_file), "--no-await-input", "--json"]
        )
        assert rc == 0
        req = mock_client.publish_with_media.call_args.args[0]
        assert "Sample Multi-View Review Gallery" in req.html

        # publish --template --template-sample succeeds
        rc = cli_main(
            ["publish", "--title", "Demo", "--template", "review-gallery", "--template-sample", "--no-await-input", "--json"]
        )
        assert rc == 0

        # publish --template without data or --template-sample fails cleanly
        rc = cli_main(["publish", "--title", "T", "--template", "review-gallery", "--no-await-input", "--json"])
        assert rc == 1
        err = json.loads(capsys.readouterr().err)
        assert "--template-data" in err["error"]["message"]

        # update --template without --template-data refuses to clobber live artifact with sample
        rc = cli_main(["update", "art_1", "--template", "review-gallery", "--json"])
        assert rc == 1
        err = json.loads(capsys.readouterr().err)
        assert "--template-data" in err["error"]["message"]

        # update --template with --template-data succeeds
        rc = cli_main(["update", "art_1", "--template", "review-gallery", "--template-data", str(spec_file), "--json"])
        assert rc == 0
        upd_req = mock_client.update_with_media.call_args.args[1]
        assert "Sample Multi-View Review Gallery" in upd_req.html

        # Conflicting --html and --template rejected
        rc = cli_main(["publish", "--title", "T", "--html", "<p>x</p>", "--template", "review-gallery", "--template-sample", "--no-await-input", "--json"])
        assert rc == 1


def test_skill_bundle_contains_template_reference() -> None:
    bundle = _load_skill_bundle("antigravity")
    ref_text = bundle["authoring-reference.md"].decode("utf-8")
    assert "review-gallery" in ref_text
    assert "local-artifacts template" in ref_text


def test_runtime_round2_regressions(tmp_path: Path) -> None:
    """Cover Round 2/3 audit cases: selective reconfirmation cleanup preserving concurrent edits,
    cleanup error vs submit success, canonical sorted-key nested submit_meta, symmetric review_revision,
    extension/bare-ID media snapshots, pending-submit modal lock, onBeforeReload promise,
    draft preservation across sibling patches + focused textarea reset on dropped decision,
    and malformed view entries."""
    aid = "art_abcdef0123456789abcdef01"
    mid_ext = "med_4444444444444444"
    mid_bare = "med_5555555555555555"
    spec: dict[str, Any] = {
        "title": "Round 2/3 Regression Gallery",
        "items": [
            {
                "id": "rev-item",
                "title": "Revised Asset",
                "status": "REVIEW",
                "review_revision": "rev-2",
                "thumbnail": {"src": f"/media/{aid}/{mid_ext}.png"},
                "views": [
                    {"label": "Front", "view_key": "front", "src": f"/media/{aid}/{mid_ext}.png"},
                    {"label": "Back", "view_key": "back", "src": mid_bare},
                ],
                "submit_meta": {"nested": {"z": 1, "a": [2, 3]}},
            },
            {
                "id": "live-item",
                "title": "Active Asset",
                "status": "REVIEW",
                "thumbnail": {"crop": {"src": f"/media/{aid}/{mid_ext}.png", "col": 0, "row": 0, "cols": 2, "rows": 2}},
                "views": [
                    {"label": "Front", "view_key": "front", "src": f"/media/{aid}/{mid_ext}.png"},
                ],
                "submit_meta": {"nested": {"b": 1, "a": 2}},
            },
            {
                "id": "removed-rev-item",
                "title": "No Longer Versioned",
                "status": "REVIEW",
                "thumbnail": {"src": mid_bare},
            },
            {
                "id": "newly-versioned-item",
                "title": "Newly Versioned",
                "status": "REVIEW",
                "review_revision": "rev-1",
                "thumbnail": {"src": mid_bare},
            },
        ],
    }
    rendered = render_review_gallery(spec)
    assembled = assemble_srcdoc(
        rendered,
        public_origin="https://artifacts.example.test",
        artifact_id=aid,
        version=3,
        frame_nonce="c" * 64,
        host_nonce="d" * 64,
        media_token="9999999999.tok1",
    )

    harness = """
function canonicalSort(obj) {
  if (obj === null || typeof obj !== "object") return obj;
  if (Array.isArray(obj)) return obj.map(canonicalSort);
  const out = {};
  Object.keys(obj).sort().forEach(k => { out[k] = canonicalSort(obj[k]); });
  return out;
}

// Simulate canonical sort_keys=True persistence as done by local-artifacts server
let serverState = canonicalSort({
  decisions: {
    "rev-item": { item_id: "rev-item", decision: "APPROVED", review_revision: "rev-1", nested: { a: [2, 3], z: 1 }, views: [], note: "old rev" },
    "removed-rev-item": { item_id: "removed-rev-item", decision: "APPROVED", review_revision: "old-rev", views: [], note: "rev removed" },
    "newly-versioned-item": { item_id: "newly-versioned-item", decision: "APPROVED", views: [], note: "was unversioned" },
    "live-item": { item_id: "live-item", decision: "REDO_ALL", nested: { a: 2, b: 1 }, views: [{ toString: "invalid" }], note: "sorted nested survives" }
  }
});
let saveCalls = [];
let dirtyHistory = [];
let currentDirty = false;
let resolveSlowSave = null;
let slowNextSave = false;
let failNextSave = false;
let resolveSubmit = null;
let submitMode = "reconfirm_concurrent";
let onMediaCb = null;
let onStateCb = null;
let onBeforeReloadCb = null;

window.ArtifactBridge = {
  getState: () => JSON.parse(JSON.stringify(serverState)),
  saveState: (st) => {
    const sorted = canonicalSort(JSON.parse(JSON.stringify(st)));
    saveCalls.push(sorted);
    if (failNextSave) {
      failNextSave = false;
      return Promise.reject(new Error("cleanup offline"));
    }
    if (slowNextSave) {
      slowNextSave = false;
      return new Promise((res) => {
        resolveSlowSave = () => {
          serverState = sorted;
          res({ stateRevision: saveCalls.length });
        };
      });
    }
    serverState = sorted;
    return Promise.resolve({ stateRevision: saveCalls.length });
  },
  submit: (action, payload, opts) => {
    return new Promise((res) => {
      resolveSubmit = () => {
        if (submitMode === "reconfirm_concurrent") {
          // Host reconfirmation returns both the unchanged submitted record AND a concurrent new pick on rev-item
          serverState = canonicalSort({
            decisions: {
              "live-item": { item_id: "live-item", decision: "REDO_ALL", nested: { a: 2, b: 1 }, views: [], note: "sorted nested survives" },
              "rev-item": { item_id: "rev-item", decision: "APPROVED", review_revision: "rev-2", nested: { a: [2, 3], z: 1 }, views: [], note: "concurrent session pick" }
            }
          });
        } else if (submitMode === "reconfirm_cleanup_fail") {
          serverState = canonicalSort({
            decisions: {
              "rev-item": { item_id: "rev-item", decision: "APPROVED", review_revision: "rev-2", nested: { a: [2, 3], z: 1 }, views: [], note: "concurrent session pick" }
            }
          });
          failNextSave = true;
        }
        res({ ok: true });
      };
    });
  },
  mediaUrl: (u) => {
    const clean = String(u).split("?")[0];
    if (clean.startsWith("http")) return clean + "?mt=tok2";
    if (clean.startsWith("/media/")) return "https://artifacts.example.test" + clean + "?mt=tok2";
    return "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/" + clean + "?mt=tok2";
  },
  setDirty: (d) => { currentDirty = Boolean(d); dirtyHistory.push(currentDirty); },
  notify: () => {},
  ready: () => {},
  onMediaChanged: (fn) => { onMediaCb = fn; },
  onStateChanged: (fn) => { onStateCb = fn; },
  onHostMessage: () => {},
  onBeforeReload: (fn) => { onBeforeReloadCb = fn; },
};

eval(window.__gallerySource);

// 1. Both rev-item (changed rev) and removed-rev-item (removed rev) invalidated; live-item survived with sorted nested submit_meta!
const queuedAtBoot = __ids["rg-sb-txt"].textContent;

// 2. Media snapshot with extensionless canonical src updates BOTH extension-bearing path AND bare med_id
const cardRev = __ids["rg-grid"].children[0];
await cardRev.click();
onMediaCb({
  action: "sync",
  media: [
    { media_id: "med_4444444444444444", src: "/media/art_abcdef0123456789abcdef01/med_4444444444444444", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_4444444444444444?mt=tok2" },
    { media_id: "med_5555555555555555", src: "/media/art_abcdef0123456789abcdef01/med_5555555555555555", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_5555555555555555?mt=tok2" }
  ]
});
const afterSyncImgs = __ids["rg-modal-content"].querySelectorAll("img").map(i => i.getAttribute("src"));
onMediaCb({ action: "deleted", media: [] });
const afterEmptyImgs = __ids["rg-modal-content"].querySelectorAll("img").map(i => i.getAttribute("src"));
onMediaCb({
  action: "sync",
  media: [
    { media_id: "med_4444444444444444", src: "/media/art_abcdef0123456789abcdef01/med_4444444444444444", url: "https://artifacts.example.test/media/art_abcdef0123456789abcdef01/med_4444444444444444?mt=tok3" }
  ]
});
const afterRestoreImgs = __ids["rg-modal-content"].querySelectorAll("img").map(i => i.getAttribute("src"));
await __ids["rg-modal-close"].click();

// 3. Submit pending -> modal opened while pending disables controls; selective reconfirmation cleanup
// prunes submitted live-item while PRESERVING concurrent rev-item pick!
const submitPromise = __ids["rg-sb-go"].click();
await new Promise(r => setTimeout(r, 10));
await cardRev.click();
const pendingTextareaDisabled = __ids["rg-modal-content"].querySelector("textarea").disabled;
const pendingCheckboxDisabled = __ids["rg-modal-content"].querySelector('input[type="checkbox"]').disabled;
await __ids["rg-modal-close"].click();
resolveSubmit();
await submitPromise;
const remainingAfterSelectiveCleanup = Object.keys(serverState.decisions || {});
const dirtyAfterSelectiveCleanup = currentDirty;

// 4. Successful submit followed by failed cleanup save reports success + Clear All guidance (NOT "Submit failed")
submitMode = "reconfirm_cleanup_fail";
const submitPromise2 = __ids["rg-sb-go"].click();
await new Promise(r => setTimeout(r, 10));
resolveSubmit();
await submitPromise2;
const cleanupFailBanner = __ids["rg-agent-reply"].textContent;
const stillQueuedAfterCleanupFail = __ids["rg-sb-txt"].textContent;
const dirtyAfterCleanupFail = currentDirty;

// 5a. Dropping item B does NOT reset focused note being typed on item A!
const cardLive = __ids["rg-grid"].children[1];
await cardLive.click();
const liveNote = __ids["rg-modal-content"].querySelector("textarea");
liveNote.focus();
liveNote.value = "typing on live-item";
await liveNote.dispatchEvent("input");
onStateCb({ state: {} }); // drops rev-item (NOT live-item)
const otherModalNoteSurvivedUnrelatedDrop = liveNote.value;
await __ids["rg-modal-close"].click();

// 5b. Focused textarea DOES reset when its OWN queued decision is remotely dropped,
//     AND an unsent local draft note survives an unrelated sibling patch even after close/reopen!
await cardRev.click();
const revApprove0 = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await revApprove0.click();
const noteEl = __ids["rg-modal-content"].querySelector("textarea");
noteEl.focus();
noteEl.value = "queued rev note";
await noteEl.dispatchEvent("input");
onStateCb({ state: {} }); // drops rev-item's OWN queued decision while focused
const focusedTextareaAfterDrop = noteEl.value;
noteEl.value = "unsent local draft";
await noteEl.dispatchEvent("input");
onStateCb({ state: { agent_notes: "unrelated sibling patch" } });
await __ids["rg-modal-close"].click();
await cardRev.click();
const unsentDraftAfterReopen = __ids["rg-modal-content"].querySelector("textarea").value;

// 6. onBeforeReload returns a Promise that waits for an already-in-flight save
const approveBtn = __ids["rg-modal-content"].querySelectorAll("button.rg-rbtn")[0];
await approveBtn.click();
slowNextSave = true;
const noteEl2 = __ids["rg-modal-content"].querySelector("textarea");
noteEl2.value = "in-flight note";
await noteEl2.dispatchEvent("input");
await noteEl2.dispatchEvent("blur");
let reloadResolved = false;
const reloadPromise = onBeforeReloadCb();
const reloadReturnedThenable = Boolean(reloadPromise && typeof reloadPromise.then === "function");
reloadPromise.then(() => { reloadResolved = true; });
await new Promise(r => setTimeout(r, 10));
const waitedBeforeSaveSettled = !reloadResolved;
resolveSlowSave();
await reloadPromise;
const settledAfterSave = reloadResolved;

return {
  queuedAtBoot,
  afterSyncImgs,
  afterEmptyImgs,
  afterRestoreImgs,
  pendingTextareaDisabled,
  pendingCheckboxDisabled,
  remainingAfterSelectiveCleanup,
  dirtyAfterSelectiveCleanup,
  cleanupFailBanner,
  stillQueuedAfterCleanupFail,
  dirtyAfterCleanupFail,
  otherModalNoteSurvivedUnrelatedDrop,
  focusedTextareaAfterDrop,
  unsentDraftAfterReopen,
  reloadReturnedThenable,
  waitedBeforeSaveSettled,
  settledAfterSave,
};
"""
    res = _run_gallery_runtime_in_node(tmp_path, assembled, harness)
    assert res["queuedAtBoot"] == "1 decision queued"
    assert res["afterSyncImgs"][0].endswith(f"/{mid_ext}?mt=tok2")
    assert res["afterSyncImgs"][1].endswith(f"/{mid_bare}?mt=tok2")
    assert res["afterEmptyImgs"] == [None, None]
    assert res["afterRestoreImgs"][0].endswith(f"/{mid_ext}?mt=tok2")
    assert res["afterRestoreImgs"][1] is None
    assert res["pendingTextareaDisabled"] is True
    assert res["pendingCheckboxDisabled"] is True
    assert res["remainingAfterSelectiveCleanup"] == ["rev-item"]
    assert res["dirtyAfterSelectiveCleanup"] is False
    assert res["cleanupFailBanner"].startswith("Submitted 1 decision(s), but clearing saved draft failed (")
    assert "Clear All" in res["cleanupFailBanner"]
    assert "Submit failed" not in res["cleanupFailBanner"]
    assert res["stillQueuedAfterCleanupFail"] == "1 decision queued"
    assert res["dirtyAfterCleanupFail"] is True
    assert res["otherModalNoteSurvivedUnrelatedDrop"] == "typing on live-item"
    assert res["focusedTextareaAfterDrop"] == ""
    assert res["unsentDraftAfterReopen"] == "unsent local draft"
    assert res["reloadReturnedThenable"] is True
    assert res["waitedBeforeSaveSettled"] is True
    assert res["settledAfterSave"] is True


def test_cli_alias_preflight_and_windows_stdin_utf8_bom(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    alias_spec = {
        "title": "Alias Gallery — 日本語 “Quotes”",
        "items": [
            {
                "id": "a1",
                "title": "Cropped Item",
                "thumbnail": {"crop": {"alias": "sheet_01", "col": 0, "row": 0, "cols": 2, "rows": 2}},
            }
        ],
    }
    spec_file = tmp_path / "alias_spec.json"
    spec_file.write_text(json.dumps(alias_spec, ensure_ascii=False), encoding="utf-8")
    sheet_file = tmp_path / "sheet_01.png"
    sheet_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    # Title containing literal 'data-ref-key="alias:fake"' must NOT trigger a false alias error
    decoy_spec = get_sample_data("review-gallery")
    decoy_spec["title"] = 'Decoy data-ref-key="alias:fake" title'
    decoy_file = tmp_path / "decoy_spec.json"
    decoy_file.write_text(json.dumps(decoy_spec), encoding="utf-8")

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None
    mock_client.publish_with_media.return_value = {"artifact_id": "art_1", "url": "https://x/a/art_1", "version": 1}
    mock_client.update_with_media.return_value = {"artifact_id": "art_1", "url": "https://x/a/art_1", "version": 2}
    mock_cfg = MagicMock(client_id="ws-test")

    with patch("local_artifacts.mcp_client.cli._load_client", return_value=(mock_cfg, mock_client)):
        # Missing --media for alias 'sheet_01' fails fast on BOTH publish and update
        rc_pub = cli_main(
            [
                "publish",
                "--title",
                "T",
                "--template",
                "review-gallery",
                "--template-data",
                str(spec_file),
                "--no-await-input",
                "--json",
            ]
        )
        assert rc_pub == 1
        assert "sheet_01" in json.loads(capsys.readouterr().err)["error"]["message"]

        rc_upd = cli_main(
            ["update", "art_1", "--template", "review-gallery", "--template-data", str(spec_file), "--json"]
        )
        assert rc_upd == 1
        assert "sheet_01" in json.loads(capsys.readouterr().err)["error"]["message"]

        # Supplying matching --media passes preflight
        rc_ok = cli_main(
            [
                "update",
                "art_1",
                "--template",
                "review-gallery",
                "--template-data",
                str(spec_file),
                "--media",
                f"sheet_01={sheet_file}",
                "--json",
            ]
        )
        assert rc_ok == 0

        # Literal data-ref-key text inside title does not cause false positive
        rc_decoy = cli_main(
            [
                "publish",
                "--title",
                "Decoy",
                "--template",
                "review-gallery",
                "--template-data",
                str(decoy_file),
                "--no-await-input",
                "--json",
            ]
        )
        assert rc_decoy == 0

    # Subprocess piped stdin with PYTHONUTF8=0, UTF-8 BOM, em-dash, curly quotes, and Japanese
    env = dict(os.environ)
    env["PYTHONUTF8"] = "0"
    bom_payload = b"\xef\xbb\xbf" + json.dumps(alias_spec, ensure_ascii=False).encode("utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "local_artifacts.mcp_client.cli", "template", "render", "review-gallery", "--data-file", "-"],
        input=bom_payload,
        capture_output=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    rendered = proc.stdout.decode("utf-8")
    assert "Alias Gallery — 日本語 “Quotes”" in rendered
