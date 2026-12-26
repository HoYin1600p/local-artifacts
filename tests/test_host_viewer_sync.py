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
        [node],
        input=script,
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

function makeHarness(harnessOpts) {{
  const hOpts = harnessOpts || {{}};
  const currentArtifactId = hOpts.artifactId || "art_1";
  let now = 10000;
  let nextTimer = 1;
  const timers = new Map();
  const elements = new Map();
  const posted = [];
  const sseCursorCalls = [];
  const apiCalls = [];
  const toasts = [];
  const navCalls = [];
  const openCalls = [];
  const confirmCalls = [];
  let confirmResult = true;
  let assignThrows = false;
  let lightboxOpen = false;
  let lightboxCloseCount = 0;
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
    cfg: {{ mode: "viewer", artifactId: currentArtifactId, streamCursor: 1, staleHeartbeatMs: 65000 }},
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

  const locationObj = {{
    origin: "https://artifacts.example.ts.net",
    href: "",
    assign: (url) => {{
      navCalls.push(url);
      if (assignThrows) throw new Error("assign boom");
    }},
  }};
  const navigatorObj = hOpts.userActivation === undefined
    ? undefined
    : {{ userActivation: hOpts.userActivation }};
  const sandbox = {{
    window: null,
    document,
    LocalArtifactsHost: host,
    LALightbox: {{
      create: () => ({{
        open: () => {{ lightboxOpen = true; }},
        close: () => {{ lightboxOpen = false; lightboxCloseCount += 1; }},
        isOpen: () => lightboxOpen,
        destroy: () => {{ lightboxOpen = false; }},
      }}),
    }},
    Date: {{ now: () => now, parse: Date.parse }},
    TextEncoder,
    Promise,
    console,
    location: locationObj,
    navigator: navigatorObj,
    open: (url, target, features) => {{
      openCalls.push({{ url, target, features }});
      return null;
    }},
    confirm: (msg) => {{
      confirmCalls.push(msg);
      return confirmResult;
    }},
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

  function emitWin(ev, data) {{
    for (const fn of (winListeners.get(ev) || [])) fn(data || {{}});
  }}
  return {{
    elements, posted, sseCursorCalls, apiCalls, toasts, navCalls, openCalls, confirmCalls,
    sandbox, setFetch, boot, emitDoc, emitWin, emitFrame, advance, flush, okJson, deferred,
    setConfirmResult: (v) => {{ confirmResult = v; }},
    setAssignThrows: (v) => {{ assignThrows = v; }},
    setUserActivation: (active) => {{
      sandbox.navigator = active === undefined ? undefined : {{ userActivation: {{ isActive: active }} }};
    }},
    openLightbox: () => {{ lightboxOpen = true; }},
    lightboxState: () => ({{ open: lightboxOpen, closes: lightboxCloseCount }}),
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


def test_host_viewer_navigation_and_write_settlement() -> None:
    sync_path = str(STATIC_DIR / "host-viewer-sync.js").replace("\\", "/")
    ui_path = str(STATIC_DIR / "host-viewer-ui.js").replace("\\", "/")
    viewer_path = str(STATIC_DIR / "host-viewer.js").replace("\\", "/")
    cur_id = "art_0123456789abcdef"
    other_id = "art_fedcba9876543210"
    third_id = "art_aaaaaaaaaaaaaaaa"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const CUR = {json.dumps(cur_id)};
const OTHER = {json.dumps(other_id)};
const THIRD = {json.dumps(third_id)};

// 1. normalizeArtifactId (exact untrimmed canonical regex)
const sctx = {{ window: {{}}, Date, TextEncoder, setTimeout, clearTimeout }};
sctx.window = sctx;
vm.runInNewContext(fs.readFileSync({json.dumps(sync_path)}, "utf8"), sctx, {{ filename: "host-viewer-sync.js" }});
const norm = sctx.LAViewerSync.normalizeArtifactId;
assert.strictEqual(norm(CUR), CUR);
assert.strictEqual(norm("art_" + "a".repeat(64)), "art_" + "a".repeat(64));
for (const bad of [
  "", null, undefined, 123,
  " " + CUR, CUR + " ", "\\n" + CUR,
  "art_0123456789abcde", // 15 hex chars
  "art_" + "a".repeat(65), // 65 hex chars
  "art_0123456789ABCEDF", // uppercase
  "art_1",
  "/a/" + CUR,
  CUR + "?x=1",
  CUR + "#frag",
]) {{
  assert.strictEqual(norm(bad), "", "expected reject for " + JSON.stringify(bad));
}}

function makeHarness(hOpts) {{
  const opts = hOpts || {{}};
  const currentId = opts.artifactId || CUR;
  let now = 10000;
  let nextTimer = 1;
  const timers = new Map();
  const elements = new Map();
  const posted = [];
  const apiCalls = [];
  const toasts = [];
  const navCalls = [];
  const openCalls = [];
  const confirmCalls = [];
  let confirmResult = true;
  let assignThrows = false;
  let openThrows = false;
  let lightboxOpen = false;
  let lightboxCloses = 0;
  let sseHandlers = null;
  const docListeners = new Map();
  const winListeners = new Map();
  let nextFetchHandler = null;

  function makeEl(id) {{
    const listeners = new Map();
    const el = {{
      id, hidden: id.includes("banner") || id === "mobile-menu",
      textContent: "", className: "", dataset: {{}}, checked: false, srcdoc: "",
      contentWindow: {{ postMessage: (msg) => posted.push(msg) }},
      setAttribute: () => {{}}, focus: () => {{}}, contains: () => false,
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
    title: "", visibilityState: "visible", activeElement: null,
    getElementById: (id) => elements.get(id) || null,
    addEventListener: (ev, fn) => {{
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    }},
  }};
  let uuidSeq = 1;
  const host = {{
    CHANNEL: "local-artifacts:v1", MAX_MSG_BYTES: 262144, MAX_MSG_PER_SEC: 20,
    cfg: {{ mode: "viewer", artifactId: currentId, streamCursor: 1, staleHeartbeatMs: 65000 }},
    getTheme: () => "dark", setupThemeButton: () => {{}},
    makeUuid: () => "id_" + (uuidSeq++),
    showToast: (msg, level) => toasts.push({{ msg, level }}),
    badgeClassFor: () => "badge",
    apiFetch: (url, fetchOpts) => {{ apiCalls.push({{ url, opts: fetchOpts }}); return nextFetchHandler(url, fetchOpts); }},
    createSseManager: (_url, handlers) => {{ sseHandlers = handlers; return {{ setCursor: () => {{}} }}; }},
  }};
  const sandbox = {{
    window: null, document, LocalArtifactsHost: host,
    LALightbox: {{
      create: () => ({{
        open: () => {{ lightboxOpen = true; }},
        close: () => {{ lightboxOpen = false; lightboxCloses += 1; }},
        isOpen: () => lightboxOpen,
        destroy: () => {{ lightboxOpen = false; }},
      }}),
    }},
    Date: {{ now: () => now, parse: Date.parse }},
    TextEncoder, Promise, console,
    location: {{
      origin: "https://artifacts.example.ts.net", href: "",
      assign: (url) => {{ navCalls.push(url); if (assignThrows) throw new Error("assign boom"); }},
    }},
    navigator: opts.userActivation === undefined ? undefined : {{ userActivation: opts.userActivation }},
    open: (url, target, features) => {{
      openCalls.push({{ url, target, features }});
      if (openThrows) throw new Error("open boom");
      return null;
    }},
    confirm: (msg) => {{ confirmCalls.push(msg); return confirmResult; }},
    setTimeout: (fn, ms) => {{ const id = nextTimer++; timers.set(id, {{ at: now + ms, fn }}); return id; }},
    clearTimeout: (id) => timers.delete(id),
    addEventListener: (ev, fn) => {{
      if (!winListeners.has(ev)) winListeners.set(ev, []);
      winListeners.get(ev).push(fn);
    }},
  }};
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync({json.dumps(sync_path)}, "utf8"), sandbox, {{ filename: "host-viewer-sync.js" }});
  vm.runInNewContext(fs.readFileSync({json.dumps(ui_path)}, "utf8"), sandbox, {{ filename: "host-viewer-ui.js" }});

  function boot() {{
    vm.runInNewContext(fs.readFileSync({json.dumps(viewer_path)}, "utf8"), sandbox, {{ filename: "host-viewer.js" }});
  }}
  function emitFrame(data) {{
    const frame = elements.get("artifact-frame");
    const msg = Object.assign({{ channel: "local-artifacts:v1", nonce: frame._nonce }}, data);
    for (const fn of (winListeners.get("message") || [])) {{
      fn({{ source: frame.contentWindow, origin: "null", data: msg }});
    }}
  }}
  function emitWin(ev, data) {{
    for (const fn of (winListeners.get(ev) || [])) fn(data || {{}});
  }}
  function advance(ms) {{
    const target = now + ms;
    while (true) {{
      let pick = null;
      for (const [id, t] of timers.entries()) {{
        if (t.at <= target && (!pick || t.at < pick.at)) pick = {{ id, at: t.at, fn: t.fn }};
      }}
      if (!pick) break;
      now = pick.at; timers.delete(pick.id); pick.fn();
    }}
    now = target;
  }}
  async function flush() {{ for (let i = 0; i < 40; i++) await Promise.resolve(); }}
  function okJson(obj, status) {{
    return Promise.resolve({{ ok: (status || 200) < 400, status: status || 200, json: () => Promise.resolve(obj) }});
  }}
  function deferred() {{
    let resolve, reject;
    const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
    return {{ promise, resolve, reject }};
  }}
  function responses(reqId) {{
    return posted.filter((m) => m.type === "host.response" && m.reqId === reqId);
  }}
  async function bootAndReady(pushMode) {{
    nextFetchHandler = (url) => {{
      if (url.includes("/render")) {{
        elements.get("artifact-frame")._nonce = "fn_nav";
        return okJson({{
          frame_nonce: "fn_nav", host_nonce: "hn_nav", rendered_version: 1, state_revision: 1,
          artifact: {{ artifact_id: currentId, title: "Nav", version: 1, display_badge: "active", push_mode: pushMode || "explicit_submit" }},
          media: [], stream_cursor: 2, srcdoc: "<html></html>",
        }});
      }}
      return okJson({{}});
    }};
    boot();
    await flush();
    elements.get("artifact-frame").dispatch("load");
    emitFrame({{ type: "bridge.ready" }});
    await flush();
  }}
  return {{
    elements, posted, apiCalls, toasts, navCalls, openCalls, confirmCalls, sandbox,
    setFetch: (fn) => {{ nextFetchHandler = fn; }},
    setConfirmResult: (v) => {{ confirmResult = v; }},
    setAssignThrows: (v) => {{ assignThrows = v; }},
    setOpenThrows: (v) => {{ openThrows = v; }},
    setUserActivation: (a) => {{ sandbox.navigator = a === undefined ? undefined : {{ userActivation: {{ isActive: a }} }}; }},
    openLightbox: () => {{ lightboxOpen = true; }},
    lightboxCloses: () => lightboxCloses,
    boot, bootAndReady, emitFrame, emitWin, advance, flush, okJson, deferred, responses,
    sse: () => sseHandlers,
  }};
}}

(async () => {{
  // 2. FRAME_NOT_READY, malformed reqId, string newTab, whitespace wire ID, same-artifact no-op
  const hVal = makeHarness({{ userActivation: {{ isActive: true }} }});
  hVal.setFetch((url) => {{
    if (url.includes("/render")) {{
      hVal.elements.get("artifact-frame")._nonce = "fn_v";
      return hVal.okJson({{
        frame_nonce: "fn_v", host_nonce: "hn_v", rendered_version: 1, state_revision: 0,
        artifact: {{ artifact_id: CUR, title: "V", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    return hVal.okJson({{}});
  }});
  hVal.boot();
  await hVal.flush();
  hVal.elements.get("artifact-frame").dispatch("load");
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "pre_ready", artifactId: OTHER }});
  assert.strictEqual(hVal.responses("pre_ready")[0].code, "FRAME_NOT_READY");

  hVal.emitFrame({{ type: "bridge.ready" }});
  await hVal.flush();

  const postedBeforeBad = hVal.posted.length;
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "", artifactId: OTHER }});
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: 42, artifactId: OTHER }});
  assert.strictEqual(hVal.posted.length, postedBeforeBad);
  assert.strictEqual(hVal.navCalls.length, 0);

  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "bad_tab", artifactId: OTHER, newTab: "true" }});
  assert.strictEqual(hVal.responses("bad_tab")[0].code, "INVALID_REQUEST");

  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "ws_id", artifactId: " " + OTHER }});
  assert.strictEqual(hVal.responses("ws_id")[0].code, "INVALID_ARTIFACT_ID");

  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "same", artifactId: CUR }});
  const sameRes = hVal.responses("same")[0];
  assert.strictEqual(sameRes.ok, true);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(sameRes.result)), {{
    artifactId: CUR, requested: false, navigated: false, newTab: false, sameArtifact: true,
  }});
  assert.strictEqual(hVal.navCalls.length, 0);
  assert.strictEqual(hVal.confirmCalls.length, 0);

  // 3. newTab: true with window.open returning null
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "nt_1", artifactId: OTHER, newTab: true }});
  assert.deepStrictEqual(JSON.parse(JSON.stringify(hVal.openCalls[0])), {{
    url: "/a/" + OTHER, target: "_blank", features: "noopener,noreferrer",
  }});
  const ntRes = hVal.responses("nt_1")[0];
  assert.strictEqual(ntRes.ok, true);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(ntRes.result)), {{
    artifactId: OTHER, requested: true, navigated: true, newTab: true, sameArtifact: false,
  }});

  // 4. Clean navigation: closes lightbox, suppresses toast, unconditional invalidateFrame on iframe load
  const closesBeforeNav = hVal.lightboxCloses();
  hVal.openLightbox();
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "nav_clean", artifactId: OTHER }});
  assert.strictEqual(hVal.lightboxCloses(), closesBeforeNav + 1);
  assert.strictEqual(hVal.navCalls[0], "/a/" + OTHER);
  assert.strictEqual(hVal.responses("nav_clean")[0].ok, true);
  // Second nav while navigationCommitInFlight -> NAVIGATION_IN_PROGRESS
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "nav_dup", artifactId: THIRD }});
  assert.strictEqual(hVal.responses("nav_dup")[0].code, "NAVIGATION_IN_PROGRESS");
  // iframe load during hostNavigating suppresses warning toast & STILL invalidates frame
  const disposeBefore = hVal.posted.filter((m) => m.type === "host.dispose").length;
  hVal.elements.get("artifact-frame").dispatch("load");
  assert.strictEqual(hVal.posted.filter((m) => m.type === "host.dispose").length, disposeBefore + 1);
  assert.strictEqual(hVal.toasts.filter((t) => t.msg.includes("unexpectedly")).length, 0);
  assert.strictEqual(hVal.elements.get("update-banner").hidden, true);
  // Bridge disconnected by invalidateFrame: further messages ignored
  const postedAfterInv = hVal.posted.length;
  hVal.emitFrame({{ type: "bridge.open_artifact", reqId: "after_inv", artifactId: THIRD }});
  assert.strictEqual(hVal.posted.length, postedAfterInv);

  // 5. location.assign and window.open synchronous throw recovery (single NAVIGATION_FAILED response)
  const hThrow = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hThrow.bootAndReady();
  hThrow.setOpenThrows(true);
  hThrow.emitFrame({{ type: "bridge.open_artifact", reqId: "open_throw", artifactId: OTHER, newTab: true }});
  const openThrowResps = hThrow.responses("open_throw");
  assert.strictEqual(openThrowResps.length, 1);
  assert.strictEqual(openThrowResps[0].ok, false);
  assert.strictEqual(openThrowResps[0].code, "NAVIGATION_FAILED");
  hThrow.setOpenThrows(false);
  hThrow.setAssignThrows(true);
  hThrow.emitFrame({{ type: "bridge.open_artifact", reqId: "nav_throw", artifactId: OTHER }});
  const throwResps = hThrow.responses("nav_throw");
  assert.strictEqual(throwResps.length, 1);
  assert.strictEqual(throwResps[0].ok, false);
  assert.strictEqual(throwResps[0].code, "NAVIGATION_FAILED");
  hThrow.setAssignThrows(false);
  hThrow.emitFrame({{ type: "bridge.open_artifact", reqId: "nav_retry", artifactId: THIRD }});
  assert.strictEqual(hThrow.responses("nav_retry")[0].ok, true);
  assert.strictEqual(hThrow.navCalls[1], "/a/" + THIRD);

  // 6. pageshow(persisted:true) resets navigationCommitInFlight & clears recovery timer
  const hBf = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hBf.bootAndReady();
  hBf.emitFrame({{ type: "bridge.open_artifact", reqId: "bf_1", artifactId: OTHER }});
  assert.strictEqual(hBf.responses("bf_1")[0].ok, true);
  hBf.emitWin("pageshow", {{ persisted: true }});
  hBf.emitFrame({{ type: "bridge.open_artifact", reqId: "bf_2", artifactId: THIRD }});
  assert.strictEqual(hBf.responses("bf_2")[0].ok, true);
  assert.strictEqual(hBf.navCalls[1], "/a/" + THIRD);
  // 4000ms recovery timer also clears navigationCommitInFlight if navigation is abandoned
  hBf.emitFrame({{ type: "bridge.open_artifact", reqId: "bf_locked", artifactId: OTHER }});
  assert.strictEqual(hBf.responses("bf_locked")[0].code, "NAVIGATION_IN_PROGRESS");
  hBf.advance(4000);
  hBf.emitFrame({{ type: "bridge.open_artifact", reqId: "bf_after_timer", artifactId: OTHER }});
  assert.strictEqual(hBf.responses("bf_after_timer")[0].ok, true);

  // 7. Host userActivation.isActive === false requires confirm (and force:true is ignored!)
  const hAct = makeHarness({{ userActivation: {{ isActive: false }} }});
  await hAct.bootAndReady();
  hAct.setConfirmResult(false);
  hAct.emitFrame({{ type: "bridge.open_artifact", reqId: "act_no", artifactId: OTHER, force: true }});
  assert.strictEqual(hAct.confirmCalls.length, 1);
  assert.strictEqual(hAct.responses("act_no")[0].code, "USER_CANCELLED");
  assert.strictEqual(hAct.navCalls.length, 0);
  hAct.emitFrame({{ type: "bridge.open_artifact", reqId: "act_nt_no", artifactId: OTHER, newTab: true, force: true }});
  assert.strictEqual(hAct.confirmCalls.length, 2);
  assert.strictEqual(hAct.responses("act_nt_no")[0].code, "USER_CANCELLED");
  assert.strictEqual(hAct.openCalls.length, 0);
  hAct.setConfirmResult(true);
  hAct.emitFrame({{ type: "bridge.open_artifact", reqId: "act_yes", artifactId: OTHER }});
  assert.strictEqual(hAct.responses("act_yes")[0].ok, true);
  assert.strictEqual(hAct.navCalls.length, 1);

  // 8. Unsaved work: DIRTY, duplicate bridge.ready, overlapping save + intervening edit, failed write + later success
  const hSave = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hSave.bootAndReady("debounced_live");
  const saveQueue = [];
  let submitDef = null;
  hSave.setFetch((url) => {{
    if (url.includes("/events")) {{ submitDef = hSave.deferred(); return submitDef.promise; }}
    if (url.includes("/state")) {{ const d = hSave.deferred(); saveQueue.push(d); return d.promise; }}
    return hSave.okJson({{}});
  }});

  hSave.emitFrame({{ type: "bridge.dirty", dirty: true }});
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "DIRTY");
  // Duplicate bridge.ready while DIRTY MUST NOT reset to CLEAN
  hSave.emitFrame({{ type: "bridge.ready" }});
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "DIRTY");
  // force: true ignored while DIRTY
  hSave.setConfirmResult(false);
  hSave.emitFrame({{ type: "bridge.open_artifact", reqId: "dirty_nav", artifactId: OTHER, force: true }});
  assert.strictEqual(hSave.responses("dirty_nav")[0].code, "USER_CANCELLED");
  assert.ok(hSave.confirmCalls[hSave.confirmCalls.length - 1].includes("unsaved"));

  // Overlapping save with intervening edit -> stays DIRTY after save succeeds
  hSave.emitFrame({{ type: "bridge.save_state", reqId: "s1", merge: true, data: {{ a: 1 }} }});
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "SAVING");
  hSave.emitFrame({{ type: "bridge.dirty", dirty: true }}); // intervening edit!
  saveQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 2 }}) }});
  await hSave.flush();
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hSave.emitFrame({{ type: "bridge.open_artifact", reqId: "post_ov_nav", artifactId: OTHER }});
  assert.strictEqual(hSave.responses("post_ov_nav")[0].code, "USER_CANCELLED");

  // Failed write sets writeFailed + DIRTY; later save covering latest dirtySeq clears it
  hSave.emitFrame({{ type: "bridge.save_state", reqId: "s2", merge: true, data: {{ a: 2 }} }});
  saveQueue.shift().resolve({{ ok: false, status: 500, json: () => Promise.resolve({{ error: {{ message: "err" }} }}) }});
  await hSave.flush();
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hSave.emitFrame({{ type: "bridge.save_state", reqId: "s3", merge: false, data: {{ a: 3 }} }});
  saveQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 3 }}) }});
  await hSave.flush();
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Explicit dirty persists across partial merge:true save; full merge:false or dirty:false clears it
  const hDirty = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hDirty.bootAndReady("debounced_live");
  const dirtySaveQ = [];
  hDirty.setFetch((url) => {{
    if (url.includes("/state")) {{ const d = hDirty.deferred(); dirtySaveQ.push(d); return d.promise; }}
    return hDirty.okJson({{}});
  }});
  hDirty.setConfirmResult(false);
  hDirty.emitFrame({{ type: "bridge.dirty", dirty: true, dirtySeq: 10 }});
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_part", merge: true, data: {{ note: "partial" }}, dirtySeq: 10 }});
  dirtySaveQ.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 4 }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hDirty.emitFrame({{ type: "bridge.open_artifact", reqId: "part_nav", artifactId: OTHER }});
  assert.strictEqual(hDirty.responses("part_nav")[0].code, "USER_CANCELLED");
  // Full save with stale dirtySeq=10 after intervening dirtySeq=11 stays DIRTY
  hDirty.emitFrame({{ type: "bridge.dirty", dirty: true, dirtySeq: 11 }});
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_stale_full", merge: false, data: {{ a: 3 }}, dirtySeq: 10 }});
  dirtySaveQ.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 5 }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");
  // Full save matching dirtySeq=11 clears DIRTY -> CLEAN
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_full_ok", merge: false, data: {{ a: 3 }}, dirtySeq: 11 }});
  dirtySaveQ.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 6 }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Failed merge:true save sets DIRTY; unrelated merge:true success stays DIRTY until full save
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_mf", merge: true, data: {{ a: 1 }} }});
  dirtySaveQ.shift().resolve({{ ok: false, status: 500, json: () => Promise.resolve({{ error: {{ message: "boom" }} }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_m_other", merge: true, data: {{ b: 2 }} }});
  dirtySaveQ.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 7 }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");
  hDirty.emitFrame({{ type: "bridge.save_state", reqId: "s_full_clear", merge: false, data: {{ a: 1, b: 2 }} }});
  dirtySaveQ.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 8 }}) }});
  await hDirty.flush();
  assert.strictEqual(hDirty.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Standalone submit enters SAVING & blocks navigation without confirm
  hSave.emitFrame({{ type: "bridge.submit", reqId: "sub_only", action: "send", state: {{ a: 3 }} }});
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "SAVING");
  const confirmsBeforeSub = hSave.confirmCalls.length;
  hSave.emitFrame({{ type: "bridge.open_artifact", reqId: "sub_nav", artifactId: OTHER }});
  assert.strictEqual(hSave.confirmCalls.length, confirmsBeforeSub + 1);
  assert.strictEqual(hSave.responses("sub_nav")[0].code, "USER_CANCELLED");
  submitDef.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 4, event_id: "e1" }}) }});
  await hSave.flush();
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Duplicate bridge.ready while CONFLICT MUST NOT reset to CLEAN
  hSave.emitFrame({{ type: "bridge.save_state", reqId: "s_conf", merge: true, data: {{ a: 4 }} }});
  saveQueue.shift().resolve({{ ok: false, status: 409, json: () => Promise.resolve({{ error: {{ message: "conflict" }} }}) }});
  await hSave.flush();
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "CONFLICT");
  hSave.emitFrame({{ type: "bridge.ready" }});
  assert.strictEqual(hSave.elements.get("artifact-lifecycle").textContent, "CONFLICT");

  // pendingSubmit (confirm banner open) counts as unsaved work even when CLEAN
  const hPend = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hPend.bootAndReady("explicit_submit");
  hPend.setConfirmResult(false);
  hPend.emitFrame({{ type: "bridge.submit", reqId: "pend_sub", action: "approve", state: {{}} }});
  assert.strictEqual(hPend.elements.get("artifact-lifecycle").textContent, "CLEAN");
  assert.strictEqual(hPend.elements.get("confirm-banner").hidden, false);
  hPend.emitFrame({{ type: "bridge.open_artifact", reqId: "pend_nav", artifactId: OTHER }});
  assert.strictEqual(hPend.responses("pend_nav")[0].code, "USER_CANCELLED");
  assert.ok(hPend.confirmCalls[0].includes("unsaved"));

  // 9. Pre-ready BOOTING dirty counters, SAVING preservation, and CONFLICT preservation
  const hBoot = makeHarness({{ userActivation: {{ isActive: true }} }});
  const bootSaveQueue = [];
  hBoot.setFetch((url) => {{
    if (url.includes("/render")) {{
      hBoot.elements.get("artifact-frame")._nonce = "fn_b";
      return hBoot.okJson({{
        frame_nonce: "fn_b", host_nonce: "hn_b", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: CUR, title: "B", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state")) {{ const d = hBoot.deferred(); bootSaveQueue.push(d); return d.promise; }}
    return hBoot.okJson({{}});
  }});
  hBoot.boot();
  await hBoot.flush();
  hBoot.elements.get("artifact-frame").dispatch("load");
  assert.strictEqual(hBoot.elements.get("artifact-lifecycle").textContent, "BOOTING");
  hBoot.emitFrame({{ type: "bridge.dirty", dirty: true }});
  assert.strictEqual(hBoot.elements.get("artifact-lifecycle").textContent, "BOOTING");
  hBoot.emitFrame({{ type: "bridge.dirty", dirty: false }});
  assert.strictEqual(hBoot.elements.get("artifact-lifecycle").textContent, "BOOTING");
  hBoot.emitFrame({{ type: "bridge.ready" }});
  await hBoot.flush();
  assert.strictEqual(hBoot.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // Dirty left true during BOOTING resolves to DIRTY on bridge.ready
  const hBootDirty = makeHarness({{ userActivation: {{ isActive: true }} }});
  hBootDirty.setFetch((url) => {{
    if (url.includes("/render")) {{
      hBootDirty.elements.get("artifact-frame")._nonce = "fn_bd";
      return hBootDirty.okJson({{
        frame_nonce: "fn_bd", host_nonce: "hn_bd", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: CUR, title: "BD", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    return hBootDirty.okJson({{}});
  }});
  hBootDirty.boot();
  await hBootDirty.flush();
  hBootDirty.elements.get("artifact-frame").dispatch("load");
  hBootDirty.emitFrame({{ type: "bridge.dirty", dirty: true }});
  assert.strictEqual(hBootDirty.elements.get("artifact-lifecycle").textContent, "BOOTING");
  hBootDirty.emitFrame({{ type: "bridge.ready" }});
  await hBootDirty.flush();
  assert.strictEqual(hBootDirty.elements.get("artifact-lifecycle").textContent, "DIRTY");

  // saveState started before first bridge.ready -> SAVING preserved across bridge.ready
  const hPreSave = makeHarness({{ userActivation: {{ isActive: true }} }});
  const preSaveQueue = [];
  hPreSave.setFetch((url) => {{
    if (url.includes("/render")) {{
      hPreSave.elements.get("artifact-frame")._nonce = "fn_ps";
      return hPreSave.okJson({{
        frame_nonce: "fn_ps", host_nonce: "hn_ps", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: CUR, title: "PS", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state")) {{ const d = hPreSave.deferred(); preSaveQueue.push(d); return d.promise; }}
    return hPreSave.okJson({{}});
  }});
  hPreSave.boot();
  await hPreSave.flush();
  hPreSave.elements.get("artifact-frame").dispatch("load");
  hPreSave.emitFrame({{ type: "bridge.save_state", reqId: "pre_s1", merge: true, data: {{ x: 1 }} }});
  assert.strictEqual(hPreSave.elements.get("artifact-lifecycle").textContent, "SAVING");
  hPreSave.emitFrame({{ type: "bridge.ready" }});
  await hPreSave.flush();
  assert.strictEqual(hPreSave.elements.get("artifact-lifecycle").textContent, "SAVING");
  preSaveQueue.shift().resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 2 }}) }});
  await hPreSave.flush();
  assert.strictEqual(hPreSave.elements.get("artifact-lifecycle").textContent, "CLEAN");

  // CONFLICT hit before first bridge.ready -> CONFLICT preserved across bridge.ready
  const hPreConf = makeHarness({{ userActivation: {{ isActive: true }} }});
  hPreConf.setFetch((url) => {{
    if (url.includes("/render")) {{
      hPreConf.elements.get("artifact-frame")._nonce = "fn_pc";
      return hPreConf.okJson({{
        frame_nonce: "fn_pc", host_nonce: "hn_pc", rendered_version: 1, state_revision: 1,
        artifact: {{ artifact_id: CUR, title: "PC", version: 1, display_badge: "active" }},
        media: [], stream_cursor: 1, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state")) {{
      return hPreConf.okJson({{ error: {{ message: "conflict" }} }}, 409);
    }}
    return hPreConf.okJson({{}});
  }});
  hPreConf.boot();
  await hPreConf.flush();
  hPreConf.elements.get("artifact-frame").dispatch("load");
  hPreConf.emitFrame({{ type: "bridge.save_state", reqId: "pre_c1", merge: true, data: {{ x: 1 }} }});
  await hPreConf.flush();
  assert.strictEqual(hPreConf.elements.get("artifact-lifecycle").textContent, "CONFLICT");
  hPreConf.emitFrame({{ type: "bridge.ready" }});
  await hPreConf.flush();
  assert.strictEqual(hPreConf.elements.get("artifact-lifecycle").textContent, "CONFLICT");

  // 10. 409 during onBeforeReload -> fresh frame resets cleanly (before and after invalidateFrame)
  const hRldA = makeHarness({{ userActivation: {{ isActive: true }} }});
  let rldAVer = 1;
  const rldASaveQ = [];
  hRldA.setFetch((url) => {{
    if (url.includes("/render")) {{
      const ver = rldAVer++;
      hRldA.elements.get("artifact-frame")._nonce = "fn_ra_" + ver;
      return hRldA.okJson({{
        frame_nonce: "fn_ra_" + ver, host_nonce: "hn_ra_" + ver, rendered_version: ver, state_revision: ver,
        artifact: {{ artifact_id: CUR, title: "RA", version: ver, display_badge: "active" }},
        media: [], stream_cursor: ver, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state")) {{ const d = hRldA.deferred(); rldASaveQ.push(d); return d.promise; }}
    return hRldA.okJson({{}});
  }});
  hRldA.boot();
  await hRldA.flush();
  hRldA.elements.get("artifact-frame").dispatch("load");
  hRldA.emitFrame({{ type: "bridge.ready" }});
  await hRldA.flush();
  // (a) Start reload, hit 409 DURING onBeforeReload (before invalidateFrame runs), then ACK reload
  hRldA.elements.get("btn-reload-update").dispatch("click");
  const rldAMsg = hRldA.posted.filter((m) => m.type === "host.before_reload").slice(-1)[0];
  hRldA.emitFrame({{ type: "bridge.save_state", reqId: "ra_409", merge: true, data: {{ k: 1 }} }});
  rldASaveQ.shift().resolve({{ ok: false, status: 409, json: () => Promise.resolve({{ error: {{ message: "conflict" }} }}) }});
  await hRldA.flush();
  assert.strictEqual(hRldA.elements.get("artifact-lifecycle").textContent, "CONFLICT");
  assert.strictEqual(hRldA.elements.get("conflict-banner").hidden, false);
  hRldA.emitFrame({{ type: "bridge.before_reload_ack", reqId: rldAMsg.reqId }});
  await hRldA.flush();
  hRldA.elements.get("artifact-frame").dispatch("load");
  hRldA.emitFrame({{ type: "bridge.ready" }});
  await hRldA.flush();
  assert.strictEqual(hRldA.elements.get("artifact-lifecycle").textContent, "CLEAN");
  assert.strictEqual(hRldA.elements.get("conflict-banner").hidden, true);
  hRldA.emitFrame({{ type: "bridge.open_artifact", reqId: "ra_nav", artifactId: OTHER }});
  assert.strictEqual(hRldA.confirmCalls.length, 0);
  assert.strictEqual(hRldA.responses("ra_nav")[0].ok, true);

  // (b) Slow 409 from old frame settles AFTER invalidateFrame / new frame render -> ignored!
  const hRldB = makeHarness({{ userActivation: {{ isActive: true }} }});
  let rldBVer = 1;
  const rldBSaveQ = [];
  hRldB.setFetch((url) => {{
    if (url.includes("/render")) {{
      const ver = rldBVer++;
      hRldB.elements.get("artifact-frame")._nonce = "fn_rb_" + ver;
      return hRldB.okJson({{
        frame_nonce: "fn_rb_" + ver, host_nonce: "hn_rb_" + ver, rendered_version: ver, state_revision: ver,
        artifact: {{ artifact_id: CUR, title: "RB", version: ver, display_badge: "active" }},
        media: [], stream_cursor: ver, srcdoc: "<html></html>",
      }});
    }}
    if (url.includes("/state")) {{ const d = hRldB.deferred(); rldBSaveQ.push(d); return d.promise; }}
    return hRldB.okJson({{}});
  }});
  hRldB.boot();
  await hRldB.flush();
  hRldB.elements.get("artifact-frame").dispatch("load");
  hRldB.emitFrame({{ type: "bridge.ready" }});
  await hRldB.flush();
  hRldB.elements.get("btn-reload-update").dispatch("click");
  const rldBMsg = hRldB.posted.filter((m) => m.type === "host.before_reload").slice(-1)[0];
  hRldB.emitFrame({{ type: "bridge.save_state", reqId: "rb_slow_409", merge: true, data: {{ k: 1 }} }});
  const slow409 = rldBSaveQ.shift();
  hRldB.emitFrame({{ type: "bridge.before_reload_ack", reqId: rldBMsg.reqId }});
  await hRldB.flush();
  hRldB.elements.get("artifact-frame").dispatch("load");
  hRldB.emitFrame({{ type: "bridge.ready" }});
  await hRldB.flush();
  slow409.resolve({{ ok: false, status: 409, json: () => Promise.resolve({{ error: {{ message: "stale conflict" }} }}) }});
  await hRldB.flush();
  assert.strictEqual(hRldB.elements.get("artifact-lifecycle").textContent, "CLEAN");
  assert.strictEqual(hRldB.elements.get("conflict-banner").hidden, true);
  hRldB.emitFrame({{ type: "bridge.open_artifact", reqId: "rb_nav", artifactId: OTHER }});
  assert.strictEqual(hRldB.confirmCalls.length, 0);
  assert.strictEqual(hRldB.responses("rb_nav")[0].ok, true);

  // Unexpected iframe load during in-flight submit resets out of SAVING and still shows submit error toast
  const hUnexp = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hUnexp.bootAndReady("debounced_live");
  const unexpSubDef = hUnexp.deferred();
  hUnexp.setFetch((url) => url.includes("/events") ? unexpSubDef.promise : hUnexp.okJson({{}}));
  hUnexp.emitFrame({{ type: "bridge.submit", reqId: "u_sub", action: "send", state: {{}} }});
  assert.strictEqual(hUnexp.elements.get("artifact-lifecycle").textContent, "SAVING");
  hUnexp.elements.get("artifact-frame").dispatch("load");
  assert.strictEqual(hUnexp.elements.get("artifact-lifecycle").textContent, "DIRTY");
  const toastsBeforeErr = hUnexp.toasts.length;
  unexpSubDef.resolve({{ ok: false, status: 500, json: () => Promise.resolve({{ error: {{ message: "server failed" }} }}) }});
  await hUnexp.flush();
  assert.ok(hUnexp.toasts.length > toastsBeforeErr);
  assert.ok(hUnexp.toasts.some((t) => String(t.msg || t.message || t).includes("server failed")));

  // Unexpected iframe load during in-flight submit that SUCCEEDS still shows "Sent to agent." toast
  const hUnexpOk = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hUnexpOk.bootAndReady("debounced_live");
  const unexpOkDef = hUnexpOk.deferred();
  hUnexpOk.setFetch((url) => url.includes("/events") ? unexpOkDef.promise : hUnexpOk.okJson({{}}));
  hUnexpOk.emitFrame({{ type: "bridge.submit", reqId: "u_sub_ok", action: "send", state: {{}} }});
  hUnexpOk.elements.get("artifact-frame").dispatch("load");
  assert.strictEqual(hUnexpOk.elements.get("artifact-lifecycle").textContent, "DIRTY");
  const toastsBeforeOk = hUnexpOk.toasts.length;
  unexpOkDef.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 2, event_id: "e_ok" }}) }});
  await hUnexpOk.flush();
  assert.ok(hUnexpOk.toasts.length > toastsBeforeOk);
  assert.ok(hUnexpOk.toasts.some((t) => String(t.msg || t.message || t).includes("Sent to agent.")));

  // Manual reload during in-flight submit still surfaces completion toast
  const hManSub = makeHarness({{ userActivation: {{ isActive: true }} }});
  await hManSub.bootAndReady("debounced_live");
  const manSubDef = hManSub.deferred();
  hManSub.setFetch((url) => url.includes("/events") ? manSubDef.promise : hManSub.okJson({{
    frame_nonce: "fn_m2", host_nonce: "hn_m2", rendered_version: 2, state_revision: 1,
    artifact: {{ artifact_id: CUR, title: "Demo", version: 2, display_badge: "active", push_mode: "debounced_live" }},
    media: [], stream_cursor: 2, srcdoc: "<html></html>",
  }}));
  hManSub.emitFrame({{ type: "bridge.submit", reqId: "man_sub", action: "send", state: {{}} }});
  hManSub.elements.get("btn-reload-update").dispatch("click");
  await hManSub.flush();
  const toastsBeforeMan = hManSub.toasts.length;
  manSubDef.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ state_revision: 2, event_id: "e_man" }}) }});
  await hManSub.flush();
  assert.ok(hManSub.toasts.length > toastsBeforeMan);
  assert.ok(hManSub.toasts.some((t) => String(t.msg || t.message || t).includes("Sent to agent.")));

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    assert _run_node_json(script) == {"ok": True}


def test_connected_sdk_and_host_same_tick_submit_then_open_artifact() -> None:
    activity_path = str(STATIC_DIR / "sdk" / "artifact-bridge-activity.js").replace("\\", "/")
    sdk_path = str(STATIC_DIR / "sdk" / "artifact-bridge.js").replace("\\", "/")
    sync_path = str(STATIC_DIR / "host-viewer-sync.js").replace("\\", "/")
    ui_path = str(STATIC_DIR / "host-viewer-ui.js").replace("\\", "/")
    viewer_path = str(STATIC_DIR / "host-viewer.js").replace("\\", "/")
    cur_id = "art_0123456789abcdef"
    other_id = "art_fedcba9876543210"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const CUR = {json.dumps(cur_id)};
const OTHER = {json.dumps(other_id)};
const HOST_ORIGIN = "https://artifacts.example.ts.net";

const hostWinListeners = new Map();
const hostDocListeners = new Map();
const sdkWinListeners = new Map();
const sdkDocListeners = new Map();
const hostElements = new Map();
const hostConfirmCalls = [];
const hostNavCalls = [];
const wireOrder = [];
let hostConfirmResult = false;
let sdkCtx = null;
let hostCtx = null;

function makeHostEl(id) {{
  const listeners = new Map();
  const el = {{
    id, hidden: id.includes("banner") || id === "mobile-menu",
    textContent: "", className: "", dataset: {{}}, checked: false, srcdoc: "",
    contentWindow: {{
      postMessage: (msg) => {{
        if (!sdkCtx) return;
        for (const fn of (sdkWinListeners.get("message") || [])) {{
          fn({{ source: sdkCtx.parent, origin: HOST_ORIGIN, data: JSON.parse(JSON.stringify(msg)) }});
        }}
      }},
    }},
    setAttribute: () => {{}}, focus: () => {{}}, contains: () => false,
    addEventListener: (ev, fn) => {{
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    }},
    dispatch: (ev, data) => {{
      for (const fn of (listeners.get(ev) || [])) fn(data || {{}});
    }},
  }};
  hostElements.set(id, el);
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
].forEach(makeHostEl);

let uuidSeq = 1;
const hostDoc = {{
  title: "", visibilityState: "visible", activeElement: null,
  getElementById: (id) => hostElements.get(id) || null,
  addEventListener: (ev, fn) => {{
    if (!hostDocListeners.has(ev)) hostDocListeners.set(ev, []);
    hostDocListeners.get(ev).push(fn);
  }},
}};
hostCtx = {{
  window: null, document: hostDoc,
  Date: {{ now: () => 10000, parse: Date.parse }},
  TextEncoder, Promise, console,
  location: {{ origin: HOST_ORIGIN, href: "", assign: (url) => hostNavCalls.push(url) }},
  navigator: {{ userActivation: {{ isActive: true }} }},
  open: () => null,
  confirm: (msg) => {{ hostConfirmCalls.push(msg); return hostConfirmResult; }},
  setTimeout: () => 1, clearTimeout: () => {{}},
  addEventListener: (ev, fn) => {{
    if (!hostWinListeners.has(ev)) hostWinListeners.set(ev, []);
    hostWinListeners.get(ev).push(fn);
  }},
  LocalArtifactsHost: {{
    CHANNEL: "local-artifacts:v1", MAX_MSG_BYTES: 262144, MAX_MSG_PER_SEC: 20,
    cfg: {{ mode: "viewer", artifactId: CUR, streamCursor: 1, staleHeartbeatMs: 65000 }},
    getTheme: () => "dark", setupThemeButton: () => {{}},
    makeUuid: () => "h_" + (uuidSeq++),
    showToast: () => {{}}, badgeClassFor: () => "badge",
    apiFetch: (url) => {{
      if (url.includes("/render")) {{
        return Promise.resolve({{
          ok: true, status: 200,
          json: () => Promise.resolve({{
            frame_nonce: "fn_conn", host_nonce: "hn_conn", rendered_version: 1, state_revision: 1,
            artifact: {{ artifact_id: CUR, title: "Conn", version: 1, display_badge: "active", push_mode: "explicit_submit" }},
            media: [], stream_cursor: 1, srcdoc: "<html></html>",
          }}),
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{}}) }});
    }},
    createSseManager: () => ({{ setCursor: () => {{}} }}),
  }},
}};
hostCtx.window = hostCtx;
vm.runInNewContext(fs.readFileSync({json.dumps(sync_path)}, "utf8"), hostCtx, {{ filename: "host-viewer-sync.js" }});
vm.runInNewContext(fs.readFileSync({json.dumps(ui_path)}, "utf8"), hostCtx, {{ filename: "host-viewer-ui.js" }});
vm.runInNewContext(fs.readFileSync({json.dumps(viewer_path)}, "utf8"), hostCtx, {{ filename: "host-viewer.js" }});

const frameWin = hostElements.get("artifact-frame").contentWindow;
const bootstrapEl = {{
  textContent: JSON.stringify({{
    frameNonce: "fn_conn",
    hostNonce: "hn_conn",
    parentOrigin: HOST_ORIGIN,
    meta: {{ artifactId: CUR, version: 1, title: "Conn", pushMode: "explicit_submit", sdkVersion: "1.2.0" }},
  }}),
  parentNode: {{ removeChild: () => {{}} }},
}};
const sdkDoc = {{
  readyState: "complete",
  activeElement: null,
  documentElement: {{ setAttribute: () => {{}} }},
  body: {{}},
  querySelector: (sel) => sel.includes("la-bootstrap") ? bootstrapEl : null,
  addEventListener: (ev, fn) => {{
    if (!sdkDocListeners.has(ev)) sdkDocListeners.set(ev, []);
    sdkDocListeners.get(ev).push(fn);
  }},
  removeEventListener: () => {{}},
}};
sdkCtx = {{
  window: null, document: sdkDoc, parent: null,
  Date: {{ now: () => 10000 }},
  Promise, console, setTimeout: () => 1, clearTimeout: () => {{}},
  navigator: {{ userActivation: {{ isActive: true }} }},
  addEventListener: (ev, fn) => {{
    if (!sdkWinListeners.has(ev)) sdkWinListeners.set(ev, []);
    sdkWinListeners.get(ev).push(fn);
  }},
  removeEventListener: () => {{}},
}};
sdkCtx.parent = {{
  postMessage: (msg) => {{
    wireOrder.push(msg.type);
    for (const fn of (hostWinListeners.get("message") || [])) {{
      fn({{ source: frameWin, origin: "null", data: JSON.parse(JSON.stringify(msg)) }});
    }}
  }},
}};
sdkCtx.window = sdkCtx;

(async () => {{
  for (let i = 0; i < 40; i++) await Promise.resolve();
  hostElements.get("artifact-frame").dispatch("load");
  vm.runInNewContext(fs.readFileSync({json.dumps(activity_path)}, "utf8"), sdkCtx, {{ filename: "artifact-bridge-activity.js" }});
  vm.runInNewContext(fs.readFileSync({json.dumps(sdk_path)}, "utf8"), sdkCtx, {{ filename: "artifact-bridge.js" }});
  for (let i = 0; i < 40; i++) await Promise.resolve();

  assert.strictEqual(hostElements.get("artifact-lifecycle").textContent, "CLEAN");

  // Fire a trusted click inside SDK iframe
  for (const fn of (sdkDocListeners.get("click") || [])) {{
    fn({{ isTrusted: true, target: {{ nodeType: 1, tagName: "BUTTON", getAttribute: () => null, hasAttribute: () => false, parentNode: null }} }});
  }}

  // Call submit() and openArtifact() in the exact same synchronous tick
  const subPromise = sdkCtx.ArtifactBridge.submit("send", {{ ok: true }});
  const openPromise = sdkCtx.ArtifactBridge.openArtifact(OTHER);
  let openErr = null;
  openPromise.catch((e) => {{ openErr = e; }});
  subPromise.catch(() => {{}});
  for (let i = 0; i < 40; i++) await Promise.resolve();

  const submitIdx = wireOrder.indexOf("bridge.submit");
  const openIdx = wireOrder.indexOf("bridge.open_artifact");
  assert.ok(submitIdx !== -1, "expected bridge.submit on wire");
  assert.ok(openIdx !== -1, "expected bridge.open_artifact on wire");
  assert.ok(submitIdx < openIdx, "bridge.submit must arrive strictly before bridge.open_artifact: " + JSON.stringify(wireOrder));
  assert.strictEqual(hostElements.get("confirm-banner").hidden, false);
  assert.strictEqual(hostConfirmCalls.length, 1);
  assert.strictEqual(hostConfirmCalls[0], "You have unsaved changes. Leave this artifact?");
  assert.strictEqual(hostNavCalls.length, 0);
  assert.ok(openErr && openErr.code === "USER_CANCELLED");

  console.log(JSON.stringify({{ ok: true }}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    assert _run_node_json(script) == {"ok": True}
