"""Deterministic tests for static asset cache-busting and host viewer sync/concurrency."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from local_artifacts.server import browser_assets

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "src" / "local_artifacts" / "server" / "static"
TEMPLATES_DIR = REPO_ROOT / "src" / "local_artifacts" / "server" / "templates"


def _run_node_json(script: str) -> Any:
    node = shutil.which("node")
    if not node:
        pytest.skip("node executable not available")
    proc = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"Node script failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_asset_version_hash_and_template_cache_busting() -> None:
    expected = hashlib.sha256()
    assets = sorted(
        (p for p in STATIC_DIR.rglob("*") if p.is_file() and p.suffix.lower() in {".css", ".js", ".mjs"}),
        key=lambda p: p.relative_to(STATIC_DIR).as_posix(),
    )
    assert any(p.name == "host-viewer-sync.js" for p in assets)
    for asset in assets:
        expected.update(asset.relative_to(STATIC_DIR).as_posix().encode("utf-8"))
        expected.update(b"\0")
        expected.update(asset.read_bytes())
        expected.update(b"\0")
    expected_v = expected.hexdigest()[:10]
    assert expected_v == browser_assets.ASSET_V
    assert re.fullmatch(r"[0-9a-f]{10}", browser_assets.ASSET_V)

    artifact_tpl = (TEMPLATES_DIR / "artifact.html").read_text(encoding="utf-8")
    rendered_artifact = browser_assets._render_template(
        artifact_tpl,
        {
            "ARTIFACT_TITLE": "Test",
            "HOST_CONFIG_JSON": "{}",
            "THEME": "dark",
            "ASSET_V": browser_assets.ASSET_V,
        },
    )
    assert f'/static/host.css?v={expected_v}' in rendered_artifact
    assert f'/static/host-common.js?v={expected_v}' in rendered_artifact
    assert f'/static/host-lightbox.js?v={expected_v}' in rendered_artifact
    assert f'/static/host-viewer-sync.js?v={expected_v}' in rendered_artifact
    assert f'/static/host-viewer.js?v={expected_v}' in rendered_artifact
    assert rendered_artifact.index("host-viewer-sync.js") < rendered_artifact.index("host-viewer.js")
    assert "{{ASSET_V}}" not in rendered_artifact

    hub_tpl = (TEMPLATES_DIR / "hub.html").read_text(encoding="utf-8")
    rendered_hub = browser_assets._render_template(
        hub_tpl,
        {
            "USER_LABEL": "tester",
            "HOST_CONFIG_JSON": "{}",
            "THEME": "dark",
            "ASSET_V": browser_assets.ASSET_V,
        },
    )
    assert f'/static/host.css?v={expected_v}' in rendered_hub
    assert f'/static/host-common.js?v={expected_v}' in rendered_hub
    assert f'/static/host-hub.js?v={expected_v}' in rendered_hub
    assert "{{ASSET_V}}" not in rendered_hub

    viewer_js = (STATIC_DIR / "host-viewer.js").read_text(encoding="utf-8")
    assert (
        'postMessage(msg, "*"); // nosemgrep: '
        "javascript.browser.security.wildcard-postmessage-configuration.wildcard-postmessage-configuration"
    ) in viewer_js
    nloc = sum(
        1 for line in viewer_js.splitlines() if line.strip() and not line.strip().startswith("//")
    )
    assert nloc < 920, f"host-viewer.js NLOC {nloc} must stay strictly < 920"


def test_sync_pure_helpers_and_envelope_validation() -> None:
    sync_path = str(STATIC_DIR / "host-viewer-sync.js").replace("\\", "/")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(sync_path)}, "utf8");
const ctx = {{ window: {{}}, Date, TextEncoder, setTimeout, clearTimeout }};
ctx.window = ctx;
vm.runInNewContext(code, ctx, {{ filename: "host-viewer-sync.js" }});
const S = ctx.LAViewerSync;

const m1 = {{ media_id: "med_1", sha256: "aaa" }};
const m2 = {{ media_id: "med_2", sha256: "bbb" }};
const m1b = {{ media_id: "med_1", sha256: "ccc" }};

assert.strictEqual(S.computeMediaSignature([]), "");
assert.strictEqual(S.computeMediaSignature([m1, m2]), "med_1:aaa,med_2:bbb");

const eq = (a, b) => assert.deepStrictEqual(JSON.parse(JSON.stringify(a)), b);
eq(S.diffMediaSnapshot([m1], [m1], {{ action: "uploaded", mediaId: "med_1" }}),
  {{ changed: false, action: "sync", mediaId: null }});
eq(S.diffMediaSnapshot([m1], [m1, m2], {{ action: "uploaded", mediaId: "med_2" }}),
  {{ changed: true, action: "uploaded", mediaId: "med_2" }});
eq(S.diffMediaSnapshot([m1, m2], [m1], {{ action: "deleted", mediaId: "med_2" }}),
  {{ changed: true, action: "deleted", mediaId: "med_2" }});
eq(S.diffMediaSnapshot([m1], [m2], {{ action: "uploaded", mediaId: "med_2" }}),
  {{ changed: true, action: "sync", mediaId: null }});
eq(S.diffMediaSnapshot([m1], [m1, m2], {{ action: "uploaded", mediaId: "med_other" }}),
  {{ changed: true, action: "sync", mediaId: null }});
eq(S.diffMediaSnapshot([m1], [m1b], {{ action: "uploaded", mediaId: "med_1" }}),
  {{ changed: true, action: "sync", mediaId: null }});

assert.strictEqual(S.isHostEditableElement({{ tagName: "INPUT" }}), true);
assert.strictEqual(S.isHostEditableElement({{ tagName: "textarea" }}), true);
assert.strictEqual(S.isHostEditableElement({{ tagName: "SELECT" }}), true);
assert.strictEqual(S.isHostEditableElement({{ tagName: "DIV", isContentEditable: true }}), true);
assert.strictEqual(S.isHostEditableElement({{ tagName: "IFRAME" }}), false);
assert.strictEqual(S.isHostEditableElement({{ tagName: "DIV", isContentEditable: false }}), false);
assert.strictEqual(S.isHostEditableElement(null), false);

const baseCtx = {{
  lifecycleState: "CLEAN",
  manualReloadRequired: false,
  viewingVersion: "latest",
  hasPendingSubmit: false,
  submitInFlight: false,
  isLightboxOpen: false,
  isHostEditableFocused: false,
  frameEditing: false,
  framePlayingMedia: false,
  lastHostInteractionAt: 1000,
  frameLastInteractionAt: 1000,
  hostSubmitExempt: false,
  frameSubmitExempt: false,
  now: 3000,
  quietWindowMs: 1500,
}};
assert.strictEqual(S.shouldAutoReloadFrame(baseCtx), true);
for (const override of [
  {{ lifecycleState: "DIRTY" }},
  {{ lifecycleState: "CONFLICT" }},
  {{ lifecycleState: "SAVING" }},
  {{ manualReloadRequired: true }},
  {{ viewingVersion: "1" }},
  {{ hasPendingSubmit: true }},
  {{ submitInFlight: true }},
  {{ isLightboxOpen: true }},
  {{ isHostEditableFocused: true }},
  {{ frameEditing: true }},
  {{ framePlayingMedia: true }},
  {{ lastHostInteractionAt: 2000 }},
  {{ frameLastInteractionAt: 2000 }},
]) {{
  assert.strictEqual(S.shouldAutoReloadFrame(Object.assign({{}}, baseCtx, override)), false, JSON.stringify(override));
}}
assert.strictEqual(S.shouldAutoReloadFrame(Object.assign({{}}, baseCtx, {{
  lastHostInteractionAt: 2800,
  frameLastInteractionAt: 2800,
  hostSubmitExempt: true,
  frameSubmitExempt: true,
}})), true);

let nowMs = 10000;
const rs = S.createRateState(() => nowMs);
const src = {{}};
const okEv = {{ source: src, origin: "null", data: {{ channel: "ch", nonce: "n1", reqId: "r1", type: "x" }} }};
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, source: {{}} }}, src, "ch", "n1", rs, 2, 100).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, origin: "https://x" }}, src, "ch", "n1", rs, 2, 100).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, data: {{ ...okEv.data, channel: "bad" }} }}, src, "ch", "n1", rs, 2, 100).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, data: {{ ...okEv.data, nonce: "bad" }} }}, src, "ch", "n1", rs, 2, 100).ignore, true);

assert.strictEqual(S.validateFrameEnvelope(okEv, src, "ch", "n1", rs, 2, 200).ok, true);
assert.strictEqual(S.validateFrameEnvelope(okEv, src, "ch", "n1", rs, 2, 200).ok, true);
const limited = S.validateFrameEnvelope(okEv, src, "ch", "n1", rs, 2, 200);
assert.strictEqual(limited.ok, false);
assert.strictEqual(limited.ignore, false);
assert.strictEqual(limited.respondCode, "RATE_LIMITED");
S.resetRateState(rs);
const bigEv = {{ source: src, origin: "null", data: {{ channel: "ch", nonce: "n1", reqId: "r2", payload: "a".repeat(300) }} }};
const tooBig = S.validateFrameEnvelope(bigEv, src, "ch", "n1", rs, 10, 120);
assert.strictEqual(tooBig.ok, false);
assert.strictEqual(tooBig.ignore, false);
assert.strictEqual(tooBig.respondCode, "PAYLOAD_TOO_LARGE");

assert.strictEqual(S.resolveBridgePresence("c1", {{ connected_clients: ["c1", "c2"] }}), true);
assert.strictEqual(S.resolveBridgePresence("c1", {{ connected_clients: ["c2"] }}), false);
assert.strictEqual(S.resolveBridgePresence("c1", {{ client_id: "c2", online: true }}), null);
assert.strictEqual(S.resolveBridgePresence("c1", {{ client_id: "c1", online: false }}), false);
assert.strictEqual(S.resolveBridgePresence("", {{ online: true }}), true);
console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node_json(script) == {"ok": True}


def test_sync_controller_concurrency_races() -> None:
    sync_path = str(STATIC_DIR / "host-viewer-sync.js").replace("\\", "/")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(sync_path)}, "utf8");
const ctx = {{ window: {{}}, Date, TextEncoder, Promise }};
ctx.window = ctx;
vm.runInNewContext(code, ctx, {{ filename: "host-viewer-sync.js" }});

function makeClock() {{
  let now = 0;
  let nextId = 1;
  const timers = new Map();
  return {{
    setTimeoutFn(fn, ms) {{
      const id = nextId++;
      timers.set(id, {{ at: now + ms, fn }});
      return id;
    }},
    clearTimeoutFn(id) {{ timers.delete(id); }},
    advance(ms) {{
      const target = now + ms;
      while (true) {{
        let pick = null;
        for (const [id, t] of timers.entries()) {{
          if (t.at <= target && (!pick || t.at < pick.at)) pick = {{ id, at: t.at, fn: t.fn }};
        }}
        if (!pick) break;
        now = pick.at;
        timers.delete(pick.id);
        pick.fn();
      }}
      now = target;
    }},
    pending() {{ return timers.size; }},
  }};
}}

function deferred() {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}

async function flushMicrotasks() {{
  for (let i = 0; i < 6; i++) await Promise.resolve();
}}

(async () => {{
  const clock = makeClock();
  let gen = 1;
  let mediaCalls = [];
  let metaCalls = [];
  let snapshots = [];
  let metaSnapshots = [];
  let mediaQueue = [];
  let metaQueue = [];

  const ctrl = ctx.LAViewerSync.createSyncController({{
    getGeneration: () => gen,
    fetchMedia: () => {{
      const d = deferred();
      mediaCalls.push(d);
      mediaQueue.push(d);
      return d.promise;
    }},
    fetchMeta: () => {{
      const d = deferred();
      metaCalls.push(d);
      metaQueue.push(d);
      return d.promise;
    }},
    onMediaSnapshot: (items, diff, tokenInfo) => snapshots.push({{ items, diff, tokenInfo }}),
    onMetaSnapshot: (meta) => metaSnapshots.push(meta),
    debounceMs: 1000,
    retryDelayMs: 250,
    maxRetries: 1,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  }});

  // 1. SSE upload during initial /render (before bridge.ready)
  ctrl.onNewGeneration(1);
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_1" }});
  assert.strictEqual(mediaCalls.length, 0);
  assert.strictEqual(ctrl.isDirtyMedia(), true);

  // Also test buffered media snapshot arriving before bridge.ready
  ctrl.ingestMediaSnapshot([{{ media_id: "med_1", sha256: "a1" }}], {{ mediaToken: "tok1", expiresAt: 2000 }}, {{ action: "uploaded", mediaId: "med_1" }});
  assert.strictEqual(snapshots.length, 0);

  ctrl.markFrameReady(1, [], {{ mediaToken: "tok0", expiresAt: 1000 }});
  assert.strictEqual(snapshots.length, 1);
  assert.strictEqual(snapshots[0].diff.action, "uploaded");
  assert.strictEqual(snapshots[0].diff.mediaId, "med_1");
  assert.strictEqual(snapshots[0].tokenInfo.mediaToken, "tok1");
  assert.strictEqual(mediaCalls.length, 1);
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_1", sha256: "a1" }}], media_token: "tok1", media_token_expires_at: 2000 }});
  await flushMicrotasks();
  assert.strictEqual(snapshots.length, 1); // unchanged signature & same token -> no duplicate emission

  // 2. Burst coalescing (upload + delete in one burst -> sync)
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_2" }});
  ctrl.notifyMediaChanged({{ action: "deleted", mediaId: "med_1" }});
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_3" }});
  assert.strictEqual(mediaCalls.length, 2); // only 1 in-flight
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_2", sha256: "b2" }}, {{ media_id: "med_3", sha256: "c3" }}] }});
  await flushMicrotasks();
  assert.strictEqual(mediaCalls.length, 3); // 1 coalesced follow-up fetch
  assert.strictEqual(snapshots[1].diff.action, "sync");
  assert.strictEqual(snapshots[1].diff.mediaId, null);
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_2", sha256: "b2" }}, {{ media_id: "med_3", sha256: "c3" }}], media_token: "tok2", media_token_expires_at: 5000 }});
  await flushMicrotasks();
  // Unchanged media + fresh token -> rotated=true, changed=false
  assert.strictEqual(snapshots[2].diff.changed, false);
  assert.strictEqual(snapshots[2].tokenInfo.rotated, true);
  assert.strictEqual(snapshots[2].tokenInfo.mediaToken, "tok2");

  // 3. Stale token rejected
  assert.strictEqual(ctrl.acceptTokenCandidate("tok_old", 3000), null);

  // 4. Failed /media fetch retries once and retains dirtyMedia if retry fails
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_4" }});
  const fail1 = mediaQueue.shift();
  fail1.reject(new Error("offline"));
  await flushMicrotasks();
  assert.strictEqual(ctrl.isDirtyMedia(), true);
  assert.strictEqual(mediaCalls.length, 4);
  clock.advance(249);
  assert.strictEqual(mediaCalls.length, 4);
  clock.advance(1);
  assert.strictEqual(mediaCalls.length, 5);
  mediaQueue.shift().resolve(null);
  await flushMicrotasks();
  assert.strictEqual(ctrl.isDirtyMedia(), true);
  clock.advance(1000);
  assert.strictEqual(mediaCalls.length, 5); // bounded to 1 retry!

  // 5. Wake catch-up debounces to single /meta and supersedes stale in-flight /media
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_5" }});
  const staleMedia = mediaQueue.shift();
  ctrl.scheduleWakeCatchUp();
  clock.advance(300);
  ctrl.scheduleWakeCatchUp();
  clock.advance(699);
  assert.strictEqual(metaCalls.length, 0);
  clock.advance(1);
  assert.strictEqual(metaCalls.length, 1);
  metaQueue.shift().resolve({{ artifact: {{ version: 1 }}, media: [{{ media_id: "med_5", sha256: "e5" }}] }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].items[0].media_id, "med_5");
  staleMedia.resolve({{ items: [{{ media_id: "med_old", sha256: "old" }}] }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].items[0].media_id, "med_5"); // not reverted!

  // 6. Obsolete generation fetch discarded completely
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_gen1" }});
  const oldGenFetch = mediaQueue.shift();
  const snapCountBefore = snapshots.length;
  gen = 2;
  ctrl.onNewGeneration(2);
  oldGenFetch.resolve({{ items: [{{ media_id: "med_gen1", sha256: "z" }}] }});
  await flushMicrotasks();
  assert.strictEqual(snapshots.length, snapCountBefore);

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    assert _run_node_json(script) == {"ok": True}


def test_host_common_sse_reconnect_and_hub_media_ignore() -> None:
    common_path = str(STATIC_DIR / "host-common.js").replace("\\", "/")
    hub_path = str(STATIC_DIR / "host-hub.js").replace("\\", "/")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEmitter() {{
  const map = new Map();
  return {{
    addEventListener(name, fn) {{
      if (!map.has(name)) map.set(name, []);
      map.get(name).push(fn);
    }},
    removeEventListener(name, fn) {{
      if (!map.has(name)) return;
      map.set(name, map.get(name).filter((f) => f !== fn));
    }},
    emit(name, ev) {{
      for (const fn of (map.get(name) || []).slice()) fn(ev || {{}});
    }},
  }};
}}

let now = 1000;
const sources = [];
class FakeEventSource {{
  constructor(url) {{
    this.url = url;
    this.readyState = 0;
    this.listeners = new Map();
    this.onopen = null;
    this.onerror = null;
    this.closed = false;
    sources.push(this);
  }}
  addEventListener(ev, fn) {{
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }}
  dispatch(ev, data) {{
    for (const fn of (this.listeners.get(ev) || [])) fn({{ data: JSON.stringify(data || {{}}) }});
  }}
  close() {{
    this.closed = true;
    this.readyState = 2;
  }}
}}
FakeEventSource.CONNECTING = 0;
FakeEventSource.OPEN = 1;
FakeEventSource.CLOSED = 2;

const docEmitter = makeEmitter();
const winEmitter = makeEmitter();
const document = {{
  visibilityState: "visible",
  documentElement: {{ getAttribute: () => "dark", setAttribute: () => {{}} }},
  getElementById: () => null,
  addEventListener: docEmitter.addEventListener,
  removeEventListener: docEmitter.removeEventListener,
}};
const sandbox = {{
  window: null,
  document,
  EventSource: FakeEventSource,
  Date: {{ now: () => now }},
  setInterval: () => 1,
  clearInterval: () => {{}},
  setTimeout,
  clearTimeout,
  console,
  addEventListener: winEmitter.addEventListener,
  removeEventListener: winEmitter.removeEventListener,
  location: {{ protocol: "https:", origin: "https://artifacts.example" }},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  matchMedia: () => ({{ matches: false }}),
}};
sandbox.window = sandbox;

vm.runInNewContext(fs.readFileSync({json.dumps(common_path)}, "utf8"), sandbox, {{ filename: "host-common.js" }});

const catchUps = [];
const changes = [];
const mgr = sandbox.LocalArtifactsHost.createSseManager("/api/v1/browser/stream", {{
  initialCursor: 5,
  staleHeartbeatMs: 60000,
  onCatchUp: (c) => catchUps.push(c),
  onChange: (name, data) => changes.push({{ name, data }}),
}});

const s1 = sources[0];
s1.readyState = 1;
s1.onopen();
assert.strictEqual(catchUps.length, 0); // initial open does not fire catchUp

s1.dispatch("artifact.media_changed", {{ change_seq: 6, payload: {{ action: "uploaded", media_id: "med_1" }} }});
assert.strictEqual(changes.length, 1);
assert.strictEqual(changes[0].name, "artifact.media_changed");
assert.strictEqual(mgr.getCursor(), 6);

// Subsequent native reconnect fires onCatchUp
s1.readyState = 0;
s1.onerror();
s1.readyState = 1;
s1.onopen();
assert.strictEqual(catchUps.length, 1);

// Visibility while heartbeat is within custom staleHeartbeatMs=60000 does NOT reconnect
now += 45000;
docEmitter.emit("visibilitychange");
assert.strictEqual(sources.length, 1);

// Visibility while stuck in CONNECTING after initial open DOES reconnect and deduplicates onopen catchUp
s1.readyState = 0;
docEmitter.emit("visibilitychange");
assert.strictEqual(sources.length, 2);
assert.strictEqual(catchUps.length, 2);
const s2 = sources[1];
s2.readyState = 1;
s2.onopen();
assert.strictEqual(catchUps.length, 2); // deduplicated!

// If s2 errors later and natively reconnects, catchUp fires again
s2.onerror();
s2.onopen();
assert.strictEqual(catchUps.length, 3);
mgr.close();

// Verify host-hub.js ignores artifact.media_changed
let hubFetchCount = 0;
let capturedHubHandlers = null;
const hubSandbox = {{
  window: null,
  document: {{
    getElementById: () => null,
    createElement: () => ({{ className: "", textContent: "", appendChild() {{}}, setAttribute() {{}} }}),
  }},
  LocalArtifactsHost: {{
    cfg: {{ mode: "hub", streamCursor: 0 }},
    setupThemeButton: () => {{}},
    badgeClassFor: () => "badge",
    apiFetch: () => {{
      hubFetchCount += 1;
      return Promise.resolve({{ ok: true, json: () => Promise.resolve({{ items: [], stream_cursor: 0 }}) }});
    }},
    createSseManager: (_url, handlers) => {{
      capturedHubHandlers = handlers;
      return {{ setCursor: () => {{}} }};
    }},
  }},
  console,
}};
hubSandbox.window = hubSandbox;
vm.runInNewContext(fs.readFileSync({json.dumps(hub_path)}, "utf8"), hubSandbox, {{ filename: "host-hub.js" }});
assert.strictEqual(hubFetchCount, 1);
capturedHubHandlers.onChange("artifact.media_changed", {{}});
assert.strictEqual(hubFetchCount, 1);
capturedHubHandlers.onChange("artifact.updated", {{}});
assert.strictEqual(hubFetchCount, 2);

console.log(JSON.stringify({{ ok: true }}));
"""
    assert _run_node_json(script) == {"ok": True}


def test_host_viewer_integration_races() -> None:
    sync_path = str(STATIC_DIR / "host-viewer-sync.js").replace("\\", "/")
    viewer_path = str(STATIC_DIR / "host-viewer.js").replace("\\", "/")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeHarness() {{
  let now = 10000;
  let nextTimer = 1;
  const timers = new Map();
  const elements = new Map();
  const posted = [];
  const sseCursorCalls = [];
  const apiCalls = [];
  const toasts = [];
  let sseHandlers = null;
  const docListeners = new Map();
  const winListeners = new Map();
  let nextFetchHandler = null;

  function makeEl(id) {{
    const listeners = new Map();
    const el = {{
      id,
      hidden: id.includes("banner") || id === "mobile-menu",
      textContent: "",
      className: "",
      dataset: {{}},
      checked: false,
      srcdoc: "",
      contentWindow: {{ postMessage: (msg) => posted.push(msg) }},
      setAttribute: () => {{}},
      focus: () => {{}},
      contains: () => false,
      addEventListener: (ev, fn) => {{
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      }},
      dispatch: (ev, data) => {{
        for (const fn of (listeners.get(ev) || [])) fn(data || {{}});
      }},
    }};
    elements.set(id, el);
    return el;
  }}

  const ids = [
    "artifact-frame", "artifact-title", "artifact-status", "artifact-lifecycle",
    "push-mode-badge", "bridge-badge", "version-badge", "reply-banner", "reply-text",
    "btn-dismiss-reply", "update-banner", "update-text", "btn-reload-update",
    "conflict-banner", "btn-conflict-reload", "render-error-banner", "render-error-text",
    "btn-render-retry", "confirm-banner", "confirm-text", "btn-confirm-send",
    "btn-confirm-cancel", "auto-confirm-toggle", "retry-banner", "btn-retry-delivery",
    "btn-archive", "btn-delete", "btn-more-menu", "mobile-menu", "btn-archive-mobile",
    "btn-delete-mobile", "viewer-conn",
  ];
  ids.forEach(makeEl);

  const document = {{
    title: "",
    visibilityState: "visible",
    activeElement: null,
    getElementById: (id) => elements.get(id) || null,
    addEventListener: (ev, fn) => {{
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    }},
  }};

  let uuidSeq = 1;
  const host = {{
    CHANNEL: "local-artifacts:v1",
    MAX_MSG_BYTES: 262144,
    MAX_MSG_PER_SEC: 20,
    cfg: {{ mode: "viewer", artifactId: "art_1", streamCursor: 1 }},
    getTheme: () => "dark",
    setupThemeButton: () => {{}},
    makeUuid: () => "id_" + (uuidSeq++),
    showToast: (msg, level) => toasts.push({{ msg, level }}),
    badgeClassFor: () => "badge",
    apiFetch: (url, opts) => {{
      apiCalls.push({{ url, opts }});
      return nextFetchHandler(url, opts);
    }},
    createSseManager: (_url, handlers) => {{
      sseHandlers = handlers;
      return {{ setCursor: (c) => sseCursorCalls.push(c) }};
    }},
  }};

  const sandbox = {{
    window: null,
    document,
    LocalArtifactsHost: host,
    Date: {{ now: () => now, parse: Date.parse }},
    TextEncoder,
    Promise,
    console,
    location: {{ origin: "https://artifacts.example", href: "" }},
    confirm: () => true,
    setTimeout: (fn, ms) => {{
      const id = nextTimer++;
      timers.set(id, {{ at: now + ms, fn }});
      return id;
    }},
    clearTimeout: (id) => timers.delete(id),
    addEventListener: (ev, fn) => {{
      if (!winListeners.has(ev)) winListeners.set(ev, []);
      winListeners.get(ev).push(fn);
    }},
  }};
  sandbox.window = sandbox;

  vm.runInNewContext(fs.readFileSync({json.dumps(sync_path)}, "utf8"), sandbox, {{ filename: "host-viewer-sync.js" }});

  function setFetch(fn) {{ nextFetchHandler = fn; }}
  function boot() {{
    vm.runInNewContext(fs.readFileSync({json.dumps(viewer_path)}, "utf8"), sandbox, {{ filename: "host-viewer.js" }});
  }}
  function emitDoc(ev, data) {{
    for (const fn of (docListeners.get(ev) || [])) fn(data || {{}});
  }}
  function emitFrame(data) {{
    const frame = elements.get("artifact-frame");
    const msg = Object.assign({{ channel: "local-artifacts:v1", nonce: frame._nonce }}, data);
    for (const fn of (winListeners.get("message") || [])) {{
      fn({{ source: frame.contentWindow, origin: "null", data: msg }});
    }}
  }}
  function advance(ms) {{
    const target = now + ms;
    while (true) {{
      let pick = null;
      for (const [id, t] of timers.entries()) {{
        if (t.at <= target && (!pick || t.at < pick.at)) pick = {{ id, at: t.at, fn: t.fn }};
      }}
      if (!pick) break;
      now = pick.at;
      timers.delete(pick.id);
      pick.fn();
    }}
    now = target;
  }}
  async function flush() {{
    for (let i = 0; i < 40; i++) await Promise.resolve();
  }}
  function okJson(obj, status) {{
    return Promise.resolve({{ ok: (status || 200) < 400, status: status || 200, json: () => Promise.resolve(obj) }});
  }}
  function deferred() {{
    let resolve, reject;
    const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
    return {{ promise, resolve, reject }};
  }}

  return {{
    elements, posted, sseCursorCalls, apiCalls, toasts, setFetch, boot, emitDoc, emitFrame, advance, flush, okJson, deferred,
    sse: () => sseHandlers,
    setNow: (t) => {{ now = t; }},
    getNow: () => now,
  }};
}}

(async () => {{
  const h = makeHarness();
  let renderVersion = 1;
  let renderStatus = 200;
  let pendingSubmitDeferred = null;
  let pendingSaveDeferred = null;
  let stateResp = {{ artifact_version: 1, state_revision: 5, state: {{ ok: true }} }};
  let metaResp = {{ artifact: {{ artifact_id: "art_1", title: "T", version: 1, display_badge: "active", push_mode: "debounced_live" }}, media: [], media_token: "mt_new", media_token_expires_at: 50000, stream_cursor: 99 }};
  let mediaResp = {{ items: [], media_token: "mt_new", media_token_expires_at: 50000, stream_cursor: 100 }};
  let tokenResp = {{ media_token: "mt_stale", media_token_expires_at: 1000 }};

  h.setFetch((url, opts) => {{
    if (url.includes("/render")) {{
      if (renderStatus !== 200) return h.okJson({{ error: {{ message: "boom" }} }}, renderStatus);
      const nonce = "fn_" + renderVersion;
      h.elements.get("artifact-frame")._nonce = nonce;
      return h.okJson({{
        frame_nonce: nonce,
        host_nonce: "hn_" + renderVersion,
        rendered_version: renderVersion,
        state_revision: 2,
        artifact: {{ artifact_id: "art_1", title: "T", version: renderVersion, display_badge: "active", push_mode: "debounced_live" }},
        media: [],
        stream_cursor: 10 + renderVersion,
        srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/media-token")) return h.okJson(tokenResp);
    if (url.includes("/media")) return h.okJson(mediaResp);
    if (url.includes("/meta")) return h.okJson(metaResp);
    if (url.includes("/events")) {{
      pendingSubmitDeferred = h.deferred();
      return pendingSubmitDeferred.promise;
    }}
    if (url.includes("/state") && opts.method === "GET") return h.okJson(stateResp);
    if (url.includes("/state")) {{
      pendingSaveDeferred = h.deferred();
      return pendingSaveDeferred.promise;
    }}
    return h.okJson({{}});
  }});

  h.boot();
  await h.flush();
  const cursorCallsAfterRender = h.sseCursorCalls.length;
  assert.strictEqual(cursorCallsAfterRender, 1); // only /render sets cursor
  h.emitFrame({{ type: "bridge.ready" }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // 1. P0-1: /media and /meta NEVER call viewerSse.setCursor
  h.sse().onChange("artifact.media_changed", {{ payload: {{ action: "uploaded", media_id: "m1" }} }});
  await h.flush();
  assert.strictEqual(h.sseCursorCalls.length, cursorCallsAfterRender);
  // Unchanged media + fresh token sends host.media_token and NO spurious host.media_updated
  const tokenMsgs = h.posted.filter((m) => m.type === "host.media_token");
  const mediaMsgs = h.posted.filter((m) => m.type === "host.media_updated");
  assert.strictEqual(tokenMsgs.length, 1);
  assert.strictEqual(tokenMsgs[0].mediaToken, "mt_new");
  assert.strictEqual(tokenMsgs[0].ok, true);
  assert.strictEqual(mediaMsgs.length, 0);

  // Stale media token from refresh_token is NOT forwarded
  h.emitFrame({{ type: "media.refresh_token", reqId: "mt_req_1" }});
  await h.flush();
  assert.strictEqual(h.posted.filter((m) => m.type === "host.media_token").length, 1);

  // 2. Wake catch-up /meta does NOT call setCursor
  h.sse().onCatchUp();
  h.advance(1000);
  await h.flush();
  assert.strictEqual(h.sseCursorCalls.length, cursorCallsAfterRender);

  // 3. Deferred v2 -> save success -> v3 keeps manual latch; failed /render preserves latch
  h.emitFrame({{ type: "bridge.dirty", dirty: true }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "DIRTY");
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 2 }} }});
  assert.strictEqual(h.elements.get("update-banner").hidden, false);
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "DIRTY"); // never overwrites DIRTY

  // Save in flight; bridge.dirty(false) MUST NOT clear SAVING
  h.emitFrame({{ type: "bridge.save_state", reqId: "s1", merge: true, data: {{ a: 1 }}, expectedRevision: 2 }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "SAVING");
  h.emitFrame({{ type: "bridge.dirty", dirty: false }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "SAVING");
  const save1 = pendingSaveDeferred;
  save1.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 6, state: {{ a: 1 }} }}) }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Delayed save with older revision MUST NOT regress currentRevision (6)
  h.emitFrame({{ type: "bridge.save_state", reqId: "s2", merge: true, data: {{ b: 2 }}, expectedRevision: 6 }});
  pendingSaveDeferred.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 4, state: {{ b: 2 }} }}) }});
  await h.flush();
  const s2Resp = h.posted.filter((m) => m.type === "host.response" && m.reqId === "s2")[0];
  assert.strictEqual(s2Resp.stateRevision, 6);

  // v3 arrives while CLEAN -> manual latch still held -> NO auto-reload!
  const renderCountBeforeV3 = h.apiCalls.filter((c) => c.url.includes("/render")).length;
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 3 }} }});
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, renderCountBeforeV3);
  assert.ok(h.elements.get("update-text").textContent.includes("v3"));

  // Failed manual reload preserves manual latch and banner
  renderStatus = 500;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  assert.strictEqual(h.elements.get("update-banner").hidden, false);

  // Successful manual reload installing v3 clears latch
  renderStatus = 200;
  renderVersion = 3;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  assert.strictEqual(h.elements.get("update-banner").hidden, true);

  // 4. CONFLICT preserved when update arrives & bridge.dirty(false) never clears CONFLICT
  h.emitFrame({{ type: "bridge.save_state", reqId: "s3", merge: true, data: {{ c: 3 }}, expectedRevision: 2 }});
  pendingSaveDeferred.resolve({{ ok: false, status: 409, json: () => Promise.resolve({{ error: {{ code: "STATE_CONFLICT", message: "stale" }} }}) }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CONFLICT");
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 4 }} }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CONFLICT");
  h.emitFrame({{ type: "bridge.dirty", dirty: false }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CONFLICT");

  // 5. v4 /state withheld while v3 is loaded (routes to update banner, no host.state_updated)
  const statePostsBefore = h.posted.filter((m) => m.type === "host.state_updated").length;
  stateResp = {{ artifact_version: 4, state_revision: 10, state: {{ v: 4 }} }};
  h.sse().onChange("artifact.state_changed", {{ payload: {{ state_revision: 10 }} }});
  await h.flush();
  assert.strictEqual(h.posted.filter((m) => m.type === "host.state_updated").length, statePostsBefore);
  assert.ok(h.elements.get("update-text").textContent.includes("v4"));

  // Reload to v4 to test submit & pre-reload query_activity
  renderVersion = 4;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  h.advance(2000);

  // 6. Agent update before submit HTTP completes + newer user interaction -> stays protected!
  h.emitFrame({{ type: "bridge.submit", reqId: "sub1", action: "approve", state: {{ ok: true }} }});
  const submit1 = pendingSubmitDeferred;
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 5 }} }});
  const rendersDuringSubmit = h.apiCalls.filter((c) => c.url.includes("/render")).length;
  h.emitDoc("pointerdown", {{ target: {{}} }}); // newer interaction during submit!
  submit1.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 3, event_id: "e1" }}) }});
  await h.flush();
  h.advance(200);
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, rendersDuringSubmit);
  assert.ok(h.elements.get("update-text").textContent.includes("v5"));

  // Reload to v5 and test clean auto-reload with host.query_activity reply (busy vs safe vs timeout)
  renderVersion = 5;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  h.advance(2000);

  // 7a. query_activity replies editing:true -> defers to manualReloadRequired
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 6 }} }});
  const q1 = h.posted.filter((m) => m.type === "host.query_activity").slice(-1)[0];
  assert.ok(q1 && q1.reqId);
  h.emitFrame({{ type: "bridge.activity_reply", reqId: q1.reqId, editing: true, playingMedia: false, lastInteractionAgeMs: 5000 }});
  assert.strictEqual(h.elements.get("update-banner").hidden, false);
  assert.ok(h.elements.get("update-text").textContent.includes("v6"));

  // Reload to v6
  renderVersion = 6;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  h.advance(2000);

  // 7b. query_activity times out after 150ms with safe cached flags -> auto-reloads
  const rendersBeforeTimeout = h.apiCalls.filter((c) => c.url.includes("/render")).length;
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 7 }} }});
  h.advance(149);
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, rendersBeforeTimeout);
  h.advance(1);
  await h.flush();
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, rendersBeforeTimeout + 1);

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    assert _run_node_json(script) == {"ok": True}
