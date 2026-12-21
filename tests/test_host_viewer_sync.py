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
    assert any(p.name == "host-viewer-ui.js" for p in assets)
    for asset in assets:
        expected.update(asset.relative_to(STATIC_DIR).as_posix().encode("utf-8"))
        expected.update(b"\0")
        expected.update(asset.read_bytes())
        expected.update(b"\0")
    expected_v = expected.hexdigest()[:10]
    assert expected_v == browser_assets.ASSET_V
    assert re.fullmatch(r"[0-9a-f]{10}", browser_assets.ASSET_V)
    assert not hasattr(browser_assets, "_get_asset_version")
    assert browser_assets._stale_heartbeat_ms(15.0) == 35000
    assert browser_assets._stale_heartbeat_ms(30.0) == 65000
    assert browser_assets._stale_heartbeat_ms(1.0) == 10000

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
    assert f'/static/host-viewer-ui.js?v={expected_v}' in rendered_artifact
    assert f'/static/host-viewer.js?v={expected_v}' in rendered_artifact
    assert rendered_artifact.index("host-viewer-sync.js") < rendered_artifact.index("host-viewer-ui.js")
    assert rendered_artifact.index("host-viewer-ui.js") < rendered_artifact.index("host-viewer.js")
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
    assert nloc < 900, f"host-viewer.js NLOC {nloc} must stay strictly < 900"

    viewer_ui_js = (STATIC_DIR / "host-viewer-ui.js").read_text(encoding="utf-8")
    ui_nloc = sum(
        1 for line in viewer_ui_js.splitlines() if line.strip() and not line.strip().startswith("//")
    )
    assert ui_nloc < 450, f"host-viewer-ui.js NLOC {ui_nloc} must stay strictly < 450"
    assert ui_nloc < 900, f"host-viewer-ui.js NLOC {ui_nloc} must stay strictly < 900"

    node = shutil.which("node")
    if node:
        for js_file in sorted(STATIC_DIR.rglob("*.js")):
            proc = subprocess.run(
                [node, "--check", str(js_file)],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            assert proc.returncode == 0, (
                f"node --check failed for {js_file}:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )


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
assert.strictEqual(S.normalizeExpiresAtSec(1700000000), 1700000000);
assert.strictEqual(S.normalizeExpiresAtSec("1700000005"), 1700000005);
assert.strictEqual(S.normalizeExpiresAtSec("2026-01-01T00:00:00Z"), Math.floor(Date.parse("2026-01-01T00:00:00Z") / 1000));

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
const opts = (extra) => Object.assign({{
  expectedSource: src,
  channel: "ch",
  expectedNonce: "n1",
  rateState: rs,
  maxPerSec: 2,
  maxBytes: 200,
}}, extra || {{}});
const okEv = {{ source: src, origin: "null", data: {{ channel: "ch", nonce: "n1", reqId: "r1", type: "x" }} }};
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, source: {{}} }}, opts()).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, origin: "https://x" }}, opts()).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, data: {{ ...okEv.data, channel: "bad" }} }}, opts()).ignore, true);
assert.strictEqual(S.validateFrameEnvelope({{ ...okEv, data: {{ ...okEv.data, nonce: "bad" }} }}, opts()).ignore, true);

assert.strictEqual(S.validateFrameEnvelope(okEv, opts()).ok, true);
assert.strictEqual(S.validateFrameEnvelope(okEv, opts()).ok, true);
const limited = S.validateFrameEnvelope(okEv, opts());
assert.strictEqual(limited.ok, false);
assert.strictEqual(limited.ignore, false);
assert.strictEqual(limited.respondCode, "RATE_LIMITED");
// Exempt activity_reply bypasses rate limit
const replyEv = {{ source: src, origin: "null", data: {{ channel: "ch", nonce: "n1", reqId: "probe_1", type: "bridge.activity_reply", playingMedia: true }} }};
assert.strictEqual(S.validateFrameEnvelope(replyEv, opts({{ exemptActivityReqId: "probe_1" }})).ok, true);
// Mismatched reqId is still rate limited
assert.strictEqual(S.validateFrameEnvelope(replyEv, opts({{ exemptActivityReqId: "probe_other" }})).respondCode, "RATE_LIMITED");
// Oversized exempt reply is still rejected
const bigReply = {{ source: src, origin: "null", data: {{ channel: "ch", nonce: "n1", reqId: "probe_1", type: "bridge.activity_reply", payload: "a".repeat(300) }} }};
assert.strictEqual(S.validateFrameEnvelope(bigReply, opts({{ maxPerSec: 10, maxBytes: 120, exemptActivityReqId: "probe_1" }})).respondCode, "PAYLOAD_TOO_LARGE");

S.resetRateState(rs);
assert.strictEqual(S.validateFrameEnvelope(okEv, opts()).ok, true);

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
  }};
}}

function deferred() {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}}

async function flushMicrotasks() {{
  for (let i = 0; i < 12; i++) await Promise.resolve();
}}

(async () => {{
  const clock = makeClock();
  let gen = 1;
  let mediaCalls = [];
  let metaCalls = [];
  let snapshots = [];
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
    debounceMs: 1000,
    retryDelayMs: 250,
    maxRetries: 1,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  }});

  // 1. SSE upload during initial /render (before bridge.ready) + pre-render buffered /meta older than /render
  ctrl.onNewGeneration(1);
  const preMetaReq = ctrl.nextRequestSeq();
  const renderReq = ctrl.nextRequestSeq();
  ctrl.applyMetaSnapshot({{ media: [{{ media_id: "med_stale", sha256: "00" }}], stream_cursor: 5 }}, preMetaReq);
  ctrl.markFrameReady(1, [{{ media_id: "med_render", sha256: "11" }}], {{ mediaToken: "tok0", expiresAt: 1000 }}, {{ startReqSeq: renderReq, streamCursor: 10 }});
  assert.strictEqual(snapshots.length, 0); // older buffered /meta must NOT overwrite /render lastItems!

  // 2. Reverse media race: /meta starts first, /media starts later & resolves first -> newer item preserved!
  ctrl.scheduleWakeCatchUp();
  clock.advance(1000);
  const slowMeta1 = metaQueue.shift();
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_2" }});
  const newerMedia1 = mediaQueue.shift();
  newerMedia1.resolve({{ items: [{{ media_id: "med_render", sha256: "11" }}, {{ media_id: "med_2", sha256: "22" }}], stream_cursor: 12 }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].items.length, 2);
  slowMeta1.resolve({{ media: [{{ media_id: "med_render", sha256: "11" }}], stream_cursor: 10 }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].items.length, 2); // NOT reverted!

  // 3. Reverse media race: /meta starts first, /media starts later, /meta resolves FIRST -> dirtyMedia stays true & newer /media applied!
  ctrl.scheduleWakeCatchUp();
  clock.advance(1000);
  const fastStaleMeta = metaQueue.shift();
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_3" }});
  const laterMedia = mediaQueue.shift();
  fastStaleMeta.resolve({{ media: [{{ media_id: "med_render", sha256: "11" }}], stream_cursor: 12 }});
  await flushMicrotasks();
  assert.strictEqual(ctrl.isDirtyMedia(), true); // MUST NOT clear dirtyMedia!
  laterMedia.resolve({{ items: [{{ media_id: "med_render", sha256: "11" }}, {{ media_id: "med_3", sha256: "33" }}], stream_cursor: 13 }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].items.some((x) => x.media_id === "med_3"), true);
  assert.strictEqual(ctrl.isDirtyMedia(), false);

  // 4. Slow refreshMetadata() (applyMetaSnapshot without invSeq) resolving after newer /media -> discarded!
  const slowRefreshSeq = ctrl.nextRequestSeq();
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_4" }});
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_4", sha256: "44" }}], stream_cursor: 14 }});
  await flushMicrotasks();
  const countBeforeSlow = snapshots.length;
  ctrl.applyMetaSnapshot({{ media: [{{ media_id: "med_old", sha256: "00" }}], stream_cursor: 11 }}, slowRefreshSeq);
  assert.strictEqual(snapshots.length, countBeforeSlow);

  // 5. Burst coalescing (upload + delete -> sync) & token rotation
  const callsBeforeBurst = mediaCalls.length;
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_a" }});
  ctrl.notifyMediaChanged({{ action: "deleted", mediaId: "med_4" }});
  assert.strictEqual(mediaCalls.length, callsBeforeBurst + 1);
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_a", sha256: "aa" }}], stream_cursor: 15 }});
  await flushMicrotasks();
  assert.strictEqual(mediaCalls.length, callsBeforeBurst + 2);
  assert.strictEqual(snapshots[snapshots.length - 1].diff.action, "sync");
  mediaQueue.shift().resolve({{ items: [{{ media_id: "med_a", sha256: "aa" }}], media_token: "tok_new", media_token_expires_at: 5000, stream_cursor: 15 }});
  await flushMicrotasks();
  assert.strictEqual(snapshots[snapshots.length - 1].diff.changed, false);
  assert.strictEqual(snapshots[snapshots.length - 1].tokenInfo.rotated, true);
  assert.strictEqual(ctrl.acceptTokenCandidate("tok_old", 2000), null);
  assert.strictEqual(ctrl.getMediaToken(), "tok_new");
  assert.strictEqual(ctrl.getMediaTokenExpiresAt(), 5000);

  // 6. Failed /media fetch retries once and retains dirtyMedia
  const callsBeforeFail = mediaCalls.length;
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_f" }});
  mediaQueue.shift().reject(new Error("offline"));
  await flushMicrotasks();
  assert.strictEqual(ctrl.isDirtyMedia(), true);
  clock.advance(250);
  assert.strictEqual(mediaCalls.length, callsBeforeFail + 2);
  mediaQueue.shift().resolve(null);
  await flushMicrotasks();
  assert.strictEqual(ctrl.isDirtyMedia(), true);
  clock.advance(1000);
  assert.strictEqual(mediaCalls.length, callsBeforeFail + 2);

  // 7. Obsolete generation fetch discarded
  ctrl.notifyMediaChanged({{ action: "uploaded", mediaId: "med_g1" }});
  const oldGenFetch = mediaQueue.shift();
  const snapBeforeGen2 = snapshots.length;
  gen = 2;
  ctrl.onNewGeneration(2);
  oldGenFetch.resolve({{ items: [{{ media_id: "med_g1", sha256: "z" }}] }});
  await flushMicrotasks();
  assert.strictEqual(snapshots.length, snapBeforeGen2);

  // 8. Obsolete wake promise settling (resolve AND reject) after onNewGeneration() MUST NOT clear newer wakeInFlight!
  let metaSeen = [];
  const wakeCtrl = ctx.LAViewerSync.createSyncController({{
    getGeneration: () => gen,
    fetchMedia: () => Promise.resolve(null),
    fetchMeta: () => {{
      const d = deferred();
      metaQueue.push(d);
      return d.promise;
    }},
    onMetaSnapshot: (m) => metaSeen.push(m),
    debounceMs: 100,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  }});
  gen = 10;
  wakeCtrl.onNewGeneration(10);
  wakeCtrl.runWakeCatchUp();
  const gen10Wake = metaQueue.shift();
  gen = 11;
  wakeCtrl.onNewGeneration(11);
  wakeCtrl.runWakeCatchUp();
  const gen11Wake = metaQueue.shift();
  const callsAfterGen11Start = metaQueue.length;
  // Settle obsolete Gen 10 wake (resolve) -> MUST NOT clear Gen 11 wakeInFlight!
  gen10Wake.resolve({{ stream_cursor: 999, artifact: {{ title: "stale-gen10" }} }});
  await flushMicrotasks();
  assert.strictEqual(metaSeen.length, 0);
  // Triggering another wake in Gen 11 while gen11Wake is still pending MUST queue, NOT fire a duplicate fetchMeta!
  wakeCtrl.runWakeCatchUp();
  assert.strictEqual(metaQueue.length, callsAfterGen11Start);
  // Settle Gen 11 wake -> applies Gen 11 meta AND immediately runs the single queued follow-up wake!
  gen11Wake.resolve({{ stream_cursor: 20, artifact: {{ title: "gen11-ok" }} }});
  await flushMicrotasks();
  assert.strictEqual(metaSeen.length, 1);
  assert.strictEqual(metaSeen[0].artifact.title, "gen11-ok");
  assert.strictEqual(metaQueue.length, callsAfterGen11Start + 1);
  const gen11Queued = metaQueue.shift();
  gen11Queued.resolve({{ stream_cursor: 21, artifact: {{ title: "gen11-queued" }} }});
  await flushMicrotasks();
  assert.strictEqual(metaSeen.length, 2);

  // Also verify obsolete wake REJECTION after generation bump leaves newer wakeInFlight intact!
  wakeCtrl.runWakeCatchUp();
  const gen11WakeRejectTest = metaQueue.shift();
  gen = 12;
  wakeCtrl.onNewGeneration(12);
  wakeCtrl.runWakeCatchUp();
  const gen12Wake = metaQueue.shift();
  gen11WakeRejectTest.reject(new Error("obsolete-fail"));
  await flushMicrotasks();
  wakeCtrl.runWakeCatchUp();
  assert.strictEqual(metaQueue.length, 0); // queued, NOT duplicated!
  gen12Wake.resolve({{ stream_cursor: 30, artifact: {{ title: "gen12-ok" }} }});
  await flushMicrotasks();
  assert.strictEqual(metaSeen[2].artifact.title, "gen12-ok");
  const gen12Queued = metaQueue.shift();
  gen12Queued.resolve({{ stream_cursor: 31, artifact: {{ title: "gen12-queued" }} }});
  await flushMicrotasks();

  // 9. Ordered /meta application: stale cursor & same-cursor older reqSeq rejected; newer cursor accepted
  const staleOk = wakeCtrl.applyMetaSnapshot({{ stream_cursor: 25, artifact: {{ title: "old-cursor" }} }}, wakeCtrl.nextRequestSeq());
  assert.strictEqual(staleOk, false);
  assert.strictEqual(metaSeen.length, 4);
  const sameCursorHighSeq = wakeCtrl.nextRequestSeq();
  const sameCursorLowSeq = sameCursorHighSeq - 1;
  assert.strictEqual(wakeCtrl.applyMetaSnapshot({{ stream_cursor: 31, artifact: {{ title: "high-seq" }} }}, sameCursorHighSeq), true);
  assert.strictEqual(wakeCtrl.applyMetaSnapshot({{ stream_cursor: 31, artifact: {{ title: "low-seq" }} }}, sameCursorLowSeq), false);
  assert.strictEqual(metaSeen[metaSeen.length - 1].artifact.title, "high-seq");
  assert.strictEqual(wakeCtrl.applyMetaSnapshot({{ stream_cursor: 40, artifact: {{ title: "newer-cursor" }} }}, 1), true);
  assert.strictEqual(metaSeen[metaSeen.length - 1].artifact.title, "newer-cursor");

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
  close() {{ this.closed = true; this.readyState = 2; }}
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
assert.strictEqual(catchUps.length, 0);

s1.dispatch("artifact.media_changed", {{ change_seq: 6, payload: {{ action: "uploaded", media_id: "med_1" }} }});
assert.strictEqual(changes.length, 1);
assert.strictEqual(changes[0].name, "artifact.media_changed");
assert.strictEqual(mgr.getCursor(), 6);

s1.readyState = 0;
s1.onerror();
s1.readyState = 1;
s1.onopen();
assert.strictEqual(catchUps.length, 1);

now += 45000;
docEmitter.emit("visibilitychange");
assert.strictEqual(sources.length, 1);

s1.readyState = 0;
docEmitter.emit("visibilitychange");
assert.strictEqual(sources.length, 2);
assert.strictEqual(catchUps.length, 2);
const s2 = sources[1];
s2.readyState = 1;
s2.onopen();
assert.strictEqual(catchUps.length, 2);

s2.onerror();
s2.onopen();
assert.strictEqual(catchUps.length, 3);
mgr.close();

let hubFetchCount = 0;
let capturedHubHandlers = null;
const hubSandbox = {{
  window: null,
  document: {{
    getElementById: () => null,
    createElement: () => ({{ className: "", textContent: "", appendChild() {{}}, setAttribute() {{}} }}),
  }},
  LocalArtifactsHost: {{
    cfg: {{ mode: "hub", streamCursor: 0, staleHeartbeatMs: 65000 }},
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
assert.strictEqual(capturedHubHandlers.staleHeartbeatMs, 65000);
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
    ui_path = str(STATIC_DIR / "host-viewer-ui.js").replace("\\", "/")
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

  [
    "artifact-frame", "artifact-title", "artifact-status", "artifact-lifecycle",
    "push-mode-badge", "bridge-badge", "version-badge", "reply-banner", "reply-text",
    "btn-dismiss-reply", "update-banner", "update-text", "btn-reload-update",
    "conflict-banner", "btn-conflict-reload", "render-error-banner", "render-error-text",
    "btn-render-retry", "confirm-banner", "confirm-text", "btn-confirm-send",
    "btn-confirm-cancel", "auto-confirm-toggle", "retry-banner", "btn-retry-delivery",
    "btn-archive", "btn-delete", "btn-more-menu", "mobile-menu", "btn-archive-mobile",
    "btn-delete-mobile", "viewer-conn",
  ].forEach(makeEl);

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
    cfg: {{ mode: "viewer", artifactId: "art_1", streamCursor: 1, staleHeartbeatMs: 65000 }},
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
  vm.runInNewContext(fs.readFileSync({json.dumps(ui_path)}, "utf8"), sandbox, {{ filename: "host-viewer-ui.js" }});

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
    elements, posted, sseCursorCalls, apiCalls, toasts, sandbox, setFetch, boot, emitDoc, emitFrame, advance, flush, okJson, deferred,
    sse: () => sseHandlers,
  }};
}}

(async () => {{
  const h = makeHarness();
  let renderVersion = 1;
  let renderStatus = 200;
  let pendingSubmitDeferred = null;
  let saveQueue = [];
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
      const d = h.deferred();
      saveQueue.push(d);
      return d.promise;
    }}
    return h.okJson({{}});
  }});

  h.boot();
  await h.flush();
  assert.strictEqual(h.sse().staleHeartbeatMs, 65000);
  const cursorCallsAfterRender = h.sseCursorCalls.length;
  assert.strictEqual(cursorCallsAfterRender, 1);

  // Boot-window: artifact.state_changed before bridge.ready MUST NOT post host.state_updated yet
  h.sse().onChange("artifact.state_changed", {{ payload: {{ state_revision: 5 }} }});
  await h.flush();
  assert.strictEqual(h.posted.filter((m) => m.type === "host.state_updated").length, 0);

  // Boot-window: artifact.updated arriving during BOOTING MUST NOT latch manualReloadRequired!
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 2 }} }});
  assert.strictEqual(h.elements.get("update-banner").hidden, true);

  // Now bridge.ready fires: re-evaluates boot update v2 via query_activity (let's reply editing:true to stay on v1 cleanly)
  h.emitFrame({{ type: "bridge.ready" }});
  await h.flush();
  const bootProbe = h.posted.filter((m) => m.type === "host.query_activity").slice(-1)[0];
  assert.ok(bootProbe);
  h.emitFrame({{ type: "bridge.activity_reply", reqId: bootProbe.reqId, editing: true, playingMedia: false, lastInteractionAgeMs: 5000 }});
  assert.strictEqual(h.elements.get("update-banner").hidden, false);
  assert.strictEqual(h.posted.filter((m) => m.type === "host.state_updated").length, 1); // deferred state delivered after ready!

  // Reload to v1 cleanly (reset manual latch by reloading with renderVersion=2)
  renderVersion = 2;
  metaResp.artifact.version = 2;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // 1. P0-1: /media and /meta NEVER call viewerSse.setCursor; unchanged media + fresh token rotates without host.media_updated
  h.sse().onChange("artifact.media_changed", {{ payload: {{ action: "uploaded", media_id: "m1" }} }});
  await h.flush();
  assert.strictEqual(h.sseCursorCalls.length, cursorCallsAfterRender + 1); // only the second /render
  const tokenMsgs = h.posted.filter((m) => m.type === "host.media_token");
  assert.strictEqual(tokenMsgs.length, 1);
  assert.strictEqual(tokenMsgs[0].mediaToken, "mt_new");
  assert.strictEqual(h.posted.filter((m) => m.type === "host.media_updated").length, 0);

  // 2. Stale media token from refresh_token MUST reply immediately with authoritative token (no 30s hang!)
  h.emitFrame({{ type: "media.refresh_token", reqId: "mt_req_stale" }});
  await h.flush();
  const staleReply = h.posted.filter((m) => m.type === "host.media_token" && m.reqId === "mt_req_stale")[0];
  assert.ok(staleReply);
  assert.strictEqual(staleReply.ok, true);
  assert.strictEqual(staleReply.mediaToken, "mt_new");
  assert.strictEqual(staleReply.expiresAt, 50000);

  // 3. Wake catch-up reconciles draft_state / state_revision from /meta!
  metaResp.draft_state = {{ fromMeta: true }};
  metaResp.state_revision = 8;
  h.sse().onCatchUp();
  h.advance(1000);
  await h.flush();
  const metaStatePost = h.posted.filter((m) => m.type === "host.state_updated").slice(-1)[0];
  assert.strictEqual(metaStatePost.state.fromMeta, true);
  assert.strictEqual(metaStatePost.stateRevision, 8);

  // 4. Overlapping saves keep SAVING until BOTH settle; delayed older revision never regresses
  h.emitFrame({{ type: "bridge.save_state", reqId: "ov1", merge: true, data: {{ a: 1 }}, expectedRevision: 8 }});
  h.emitFrame({{ type: "bridge.save_state", reqId: "ov2", merge: true, data: {{ b: 2 }}, expectedRevision: 8 }});
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "SAVING");
  saveQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 9, state: {{ a: 1 }} }}) }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "SAVING"); // second save still pending!
  saveQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 7, state: {{ b: 2 }} }}) }});
  await h.flush();
  assert.strictEqual(h.elements.get("artifact-lifecycle").textContent, "CLEAN");
  assert.strictEqual(h.posted.filter((m) => m.type === "host.response" && m.reqId === "ov2")[0].stateRevision, 9);

  // 5. Post-submit exemption: agent artifact.updated arriving 400ms AFTER submit HTTP 200 auto-reloads cleanly!
  h.advance(2000);
  h.emitDoc("pointerdown", {{ target: {{}} }}); // simulates user's submit click
  h.emitFrame({{ type: "bridge.submit", reqId: "sub_post", action: "send", state: {{ ok: true }} }});
  pendingSubmitDeferred.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 10, event_id: "e_post" }}) }});
  await h.flush();
  const rendersBeforePost = h.apiCalls.filter((c) => c.url.includes("/render")).length;
  h.advance(400);
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 3 }} }});
  const postProbe = h.posted.filter((m) => m.type === "host.query_activity").slice(-1)[0];
  assert.ok(postProbe);
  h.emitFrame({{ type: "bridge.activity_reply", reqId: postProbe.reqId, editing: false, playingMedia: false, lastInteractionAgeMs: 4000 }});
  await h.flush();
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, rendersBeforePost + 1);

  // 6. Exhausted 20 msg/s rate limit + host.query_activity -> exempt bridge.activity_reply {{ playingMedia: true }} honored!
  renderVersion = 3;
  metaResp.artifact.version = 3;
  h.elements.get("btn-reload-update").dispatch("click");
  await h.flush();
  h.emitFrame({{ type: "bridge.ready" }});
  h.advance(2000);
  for (let i = 0; i < 20; i++) {{
    h.emitFrame({{ type: "bridge.notify", message: "burst_" + i, level: "info" }});
  }}
  const rendersBeforeBurst = h.apiCalls.filter((c) => c.url.includes("/render")).length;
  h.sse().onChange("artifact.updated", {{ payload: {{ version: 4 }} }});
  const rateProbe = h.posted.filter((m) => m.type === "host.query_activity").slice(-1)[0];
  assert.ok(rateProbe);
  h.emitFrame({{ type: "bridge.activity_reply", reqId: rateProbe.reqId, editing: false, playingMedia: true, lastInteractionAgeMs: 5000 }});
  h.advance(200);
  assert.strictEqual(h.apiCalls.filter((c) => c.url.includes("/render")).length, rendersBeforeBurst);
  assert.strictEqual(h.elements.get("update-banner").hidden, false);
  assert.ok(h.elements.get("update-text").textContent.includes("v4"));

  // 7. Non-bearer mode refreshMediaToken (media_token: "") replies immediately (no 30s hang!)
  const hNone = makeHarness();
  hNone.setFetch((url) => {{
    if (url.includes("/render")) {{
      hNone.elements.get("artifact-frame")._nonce = "fn_n";
      return hNone.okJson({{
        frame_nonce: "fn_n", host_nonce: "hn_n", rendered_version: 1, state_revision: 0,
        artifact: {{ artifact_id: "art_1", title: "T", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/media-token")) return hNone.okJson({{ media_token: "", media_token_expires_at: null }});
    return hNone.okJson({{}});
  }});
  hNone.boot();
  await hNone.flush();
  hNone.emitFrame({{ type: "bridge.ready" }});
  hNone.emitFrame({{ type: "media.refresh_token", reqId: "mt_empty" }});
  await hNone.flush();
  const emptyReply = hNone.posted.filter((m) => m.type === "host.media_token" && m.reqId === "mt_empty")[0];
  assert.ok(emptyReply);
  assert.strictEqual(emptyReply.ok, true);
  assert.strictEqual(emptyReply.mediaToken, "");

  // 8. Reverse-order /meta responses (direct refreshMetadata AND wake catch-up) NEVER overwrite newer chrome UI
  const hMeta = makeHarness();
  let metaDeferredQueue = [];
  hMeta.setFetch((url) => {{
    if (url.includes("/render")) {{
      hMeta.elements.get("artifact-frame")._nonce = "fn_m";
      return hMeta.okJson({{
        frame_nonce: "fn_m", host_nonce: "hn_m", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: "art_1", title: "T", version: 1, display_badge: "active", push_mode: "explicit_submit", lifecycle_status: "active" }},
        media: [], stream_cursor: 10, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/meta")) {{
      const d = hMeta.deferred();
      metaDeferredQueue.push(d);
      return d.promise;
    }}
    return hMeta.okJson({{}});
  }});
  hMeta.boot();
  await hMeta.flush();
  hMeta.elements.get("artifact-frame").dispatch("load");
  hMeta.emitFrame({{ type: "bridge.ready" }});
  await hMeta.flush();

  // Direct refreshMetadata #1 (stale) starts before #2 (newer); #2 resolves FIRST
  hMeta.sse().onChange("artifact.status_changed", {{}});
  hMeta.sse().onChange("artifact.archived", {{}});
  assert.strictEqual(metaDeferredQueue.length, 2);
  const metaSlow = metaDeferredQueue.shift();
  const metaNew = metaDeferredQueue.shift();
  const cursorCallsBeforeMeta = hMeta.sseCursorCalls.length;
  metaNew.resolve({{
    ok: true, status: 200,
    json: () => Promise.resolve({{
      stream_cursor: 25,
      artifact: {{ artifact_id: "art_1", title: "New", version: 1, display_badge: "archived", push_mode: "debounced_live", lifecycle_status: "archived", last_agent_reply: "New reply" }},
      latest_delivery: {{ delivery_id: "d2", status: "delivered" }},
      media: [],
    }}),
  }});
  await hMeta.flush();
  assert.strictEqual(hMeta.elements.get("btn-archive").textContent, "Unarchive");
  assert.strictEqual(hMeta.elements.get("btn-archive-mobile").textContent, "Unarchive");
  assert.ok(hMeta.elements.get("push-mode-badge").textContent.includes("Live auto-sync"));
  assert.strictEqual(hMeta.elements.get("reply-text").textContent, "New reply");
  assert.strictEqual(hMeta.elements.get("retry-banner").hidden, true);

  // Now slow/stale meta #1 resolves -> MUST NOT overwrite any newer chrome field or advance SSE cursor!
  metaSlow.resolve({{
    ok: true, status: 200,
    json: () => Promise.resolve({{
      stream_cursor: 15,
      artifact: {{ artifact_id: "art_1", title: "Old", version: 1, display_badge: "active", push_mode: "explicit_submit", lifecycle_status: "active", last_agent_reply: "Old reply" }},
      latest_delivery: {{ delivery_id: "d1", status: "dead_letter" }},
      media: [],
    }}),
  }});
  await hMeta.flush();
  assert.strictEqual(hMeta.elements.get("btn-archive").textContent, "Unarchive");
  assert.strictEqual(hMeta.elements.get("btn-archive-mobile").textContent, "Unarchive");
  assert.ok(hMeta.elements.get("push-mode-badge").textContent.includes("Live auto-sync"));
  assert.strictEqual(hMeta.elements.get("reply-text").textContent, "New reply");
  assert.strictEqual(hMeta.elements.get("retry-banner").hidden, true);
  assert.strictEqual(hMeta.sseCursorCalls.length, cursorCallsBeforeMeta);

  // Wake catch-up resolving with stale cursor 18 MUST NOT overwrite cursor 25 UI either
  hMeta.sse().onCatchUp();
  hMeta.advance(1000);
  const wakeStale = metaDeferredQueue.shift();
  wakeStale.resolve({{
    ok: true, status: 200,
    json: () => Promise.resolve({{
      stream_cursor: 18,
      artifact: {{ artifact_id: "art_1", title: "StaleWake", version: 1, display_badge: "active", push_mode: "explicit_submit", lifecycle_status: "active", last_agent_reply: "Wake old" }},
      latest_delivery: {{ delivery_id: "d0", status: "uncertain" }},
      media: [],
    }}),
  }});
  await hMeta.flush();
  assert.strictEqual(hMeta.elements.get("btn-archive").textContent, "Unarchive");
  assert.strictEqual(hMeta.elements.get("reply-text").textContent, "New reply");
  assert.strictEqual(hMeta.elements.get("retry-banner").hidden, true);

  // Unhandled real SSE event names MUST trigger /meta refresh
  for (const evName of ["artifact.published", "artifact.status_changed", "artifact.archived", "delivery.status"]) {{
    const before = hMeta.apiCalls.filter((c) => c.url.includes("/meta")).length;
    hMeta.sse().onChange(evName, {{}});
    assert.strictEqual(hMeta.apiCalls.filter((c) => c.url.includes("/meta")).length, before + 1, evName);
    metaDeferredQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ stream_cursor: 25 }}) }});
    await hMeta.flush();
  }}

  // Inherited prototype keys MUST be safely ignored on both bridge and SSE dispatch tables
  const metaCallsBeforeProto = hMeta.apiCalls.filter((c) => c.url.includes("/meta")).length;
  const postedBeforeProto = hMeta.posted.length;
  for (const badKey of ["toString", "constructor", "__proto__", "valueOf"]) {{
    hMeta.emitFrame({{ type: badKey, reqId: "bad_" + badKey }});
    hMeta.sse().onChange(badKey, {{}});
  }}
  await hMeta.flush();
  assert.strictEqual(hMeta.apiCalls.filter((c) => c.url.includes("/meta")).length, metaCallsBeforeProto);
  assert.strictEqual(hMeta.posted.length, postedBeforeProto);

  // 9. Request-ID-correlated bridge.before_reload_ack
  const hAck = makeHarness();
  let ackRenderCount = 0;
  hAck.setFetch((url) => {{
    if (url.includes("/render")) {{
      ackRenderCount += 1;
      hAck.elements.get("artifact-frame")._nonce = "fn_a_" + ackRenderCount;
      return hAck.okJson({{
        frame_nonce: "fn_a_" + ackRenderCount, host_nonce: "hn_a_" + ackRenderCount,
        rendered_version: ackRenderCount, state_revision: 1,
        artifact: {{ artifact_id: "art_1", title: "T", version: ackRenderCount, display_badge: "active" }},
        media: [], stream_cursor: 10 + ackRenderCount, srcdoc: "<html></html>",
      }});
    }}
    return hAck.okJson({{}});
  }});
  hAck.boot();
  await hAck.flush();
  hAck.elements.get("artifact-frame").dispatch("load"); // marks frameBootstrapped = true
  hAck.emitFrame({{ type: "bridge.ready" }});
  await hAck.flush();
  assert.strictEqual(ackRenderCount, 1);

  // Start overlapping reloads #1 and #2
  hAck.elements.get("btn-reload-update").dispatch("click");
  const reload1Msg = hAck.posted.filter((m) => m.type === "host.before_reload").slice(-1)[0];
  assert.ok(reload1Msg && reload1Msg.reqId);
  hAck.elements.get("btn-reload-update").dispatch("click");
  const reload2Msg = hAck.posted.filter((m) => m.type === "host.before_reload").slice(-1)[0];
  assert.ok(reload2Msg && reload2Msg.reqId && reload2Msg.reqId !== reload1Msg.reqId);

  // Earlier ACK (reload #1) and empty reqId MUST NOT release reload #2!
  hAck.emitFrame({{ type: "bridge.before_reload_ack", reqId: reload1Msg.reqId }});
  hAck.emitFrame({{ type: "bridge.before_reload_ack", reqId: "" }});
  await hAck.flush();
  assert.strictEqual(ackRenderCount, 1);

  // Matching ACK (reload #2) releases reload #2 immediately!
  hAck.emitFrame({{ type: "bridge.before_reload_ack", reqId: reload2Msg.reqId }});
  await hAck.flush();
  assert.strictEqual(ackRenderCount, 2);

  // 10. Confirmation revision drift + mobile actions + unexpected iframe load
  const hMob = makeHarness();
  let mobStateResp = {{ artifact_version: 1, state_revision: 3, state: {{ count: 3 }} }};
  let lastEventBody = null;
  let lastArchiveBody = null;
  let mobArchived = false;
  let deleteCalled = false;
  hMob.setFetch((url, opts) => {{
    if (url.includes("/render")) {{
      hMob.elements.get("artifact-frame")._nonce = "fn_mob";
      return hMob.okJson({{
        frame_nonce: "fn_mob", host_nonce: "hn_mob", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: "art_1", title: "T", version: 1, display_badge: "active", push_mode: "explicit_submit", lifecycle_status: "active" }},
        media: [], stream_cursor: 5, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state") && opts.method === "GET") return hMob.okJson(mobStateResp);
    if (url.includes("/events")) {{
      lastEventBody = JSON.parse(opts.body);
      return hMob.okJson({{ state_revision: 4, event_id: "ev_1" }});
    }}
    if (url.includes("/archive")) {{
      lastArchiveBody = JSON.parse(opts.body);
      mobArchived = Boolean(lastArchiveBody.archived);
      return hMob.okJson({{ ok: true }});
    }}
    if (opts && opts.method === "DELETE") {{
      deleteCalled = true;
      return hMob.okJson({{ ok: true }});
    }}
    if (url.includes("/meta")) {{
      return hMob.okJson({{
        stream_cursor: mobArchived ? 7 : 6,
        artifact: {{
          artifact_id: "art_1", title: "T", version: 1,
          display_badge: mobArchived ? "archived" : "active",
          push_mode: "explicit_submit",
          lifecycle_status: mobArchived ? "archived" : "active",
        }},
      }});
    }}
    return hMob.okJson({{}});
  }});
  hMob.boot();
  await hMob.flush();
  hMob.elements.get("artifact-frame").dispatch("load"); // first legitimate load
  hMob.emitFrame({{ type: "bridge.ready" }});
  await hMob.flush();

  // Open submit confirmation at rev 1, then drift server state to rev 3
  hMob.emitFrame({{ type: "bridge.submit", reqId: "sub_drift", action: "approve", state: {{ count: 1 }}, expectedRevision: 1 }});
  assert.strictEqual(hMob.elements.get("confirm-banner").hidden, false);
  hMob.sse().onChange("artifact.state_changed", {{ payload: {{ state_revision: 3 }} }});
  await hMob.flush();
  // First Confirm send detects drift, refreshes state, keeps banner open, does NOT POST /events
  hMob.elements.get("btn-confirm-send").dispatch("click");
  await hMob.flush();
  assert.strictEqual(lastEventBody, null);
  assert.strictEqual(hMob.elements.get("confirm-banner").hidden, false);
  assert.ok(hMob.elements.get("confirm-text").textContent.includes("rev 1"));
  // Second Confirm send submits refreshed revision 3 and refreshed state
  hMob.elements.get("btn-confirm-send").dispatch("click");
  await hMob.flush();
  assert.ok(lastEventBody);
  assert.strictEqual(lastEventBody.expected_revision, 3);
  assert.deepStrictEqual(lastEventBody.state, {{ count: 3 }});
  assert.strictEqual(hMob.elements.get("confirm-banner").hidden, true);

  // Mobile menu toggle + outside click + mobile archive + mobile delete
  hMob.elements.get("btn-more-menu").dispatch("click", {{ stopPropagation: () => {{}} }});
  assert.strictEqual(hMob.elements.get("mobile-menu").hidden, false);
  hMob.emitDoc("pointerdown", {{ target: {{}} }});
  assert.strictEqual(hMob.elements.get("mobile-menu").hidden, true);
  hMob.elements.get("btn-more-menu").dispatch("click", {{ stopPropagation: () => {{}} }});
  hMob.elements.get("btn-archive-mobile").dispatch("click");
  await hMob.flush();
  assert.strictEqual(hMob.elements.get("mobile-menu").hidden, true);
  assert.deepStrictEqual(lastArchiveBody, {{ archived: true }});
  assert.strictEqual(hMob.elements.get("btn-archive-mobile").textContent, "Unarchive");

  // Unexpected second iframe load disconnects bridge and latches manual reload banner
  hMob.elements.get("artifact-frame").dispatch("load");
  assert.strictEqual(hMob.elements.get("update-banner").hidden, false);
  assert.ok(hMob.elements.get("update-text").textContent.includes("unexpectedly"));

  hMob.elements.get("btn-more-menu").dispatch("click", {{ stopPropagation: () => {{}} }});
  hMob.elements.get("btn-delete-mobile").dispatch("click");
  await hMob.flush();
  assert.strictEqual(hMob.elements.get("mobile-menu").hidden, true);
  assert.strictEqual(deleteCalled, true);
  assert.strictEqual(hMob.sandbox.location.href, "/");

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    assert _run_node_json(script) == {"ok": True}
