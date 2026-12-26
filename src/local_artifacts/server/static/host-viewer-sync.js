/* local-artifacts Host Viewer Sync Helpers & Reconciliation Controller (ES5) */
(function (global) {
  "use strict";

  var DEFAULT_QUIET_WINDOW_MS = 1500;
  var DEFAULT_WAKE_DEBOUNCE_MS = 1000;
  var DEFAULT_RETRY_DELAY_MS = 250;
  var DEFAULT_MAX_RETRIES = 1;
  var DEFAULT_MAX_MSG_PER_SEC = 20;
  var DEFAULT_MAX_MSG_BYTES = 262144;
  var NUMERIC_EXP_RE = /^\d+(?:\.\d+)?$/;
  var ARTIFACT_ID_RE = /^art_[0-9a-f]{16,64}$/;

  function normalizeArtifactId(raw) {
    return typeof raw === "string" && ARTIFACT_ID_RE.test(raw) ? raw : "";
  }

  function computeMediaSignature(items) {
    if (!Array.isArray(items) || items.length === 0) {
      return "";
    }
    var parts = [];
    for (var i = 0; i < items.length; i += 1) {
      var item = items[i];
      if (item && typeof item === "object") {
        parts.push(String(item.media_id || "") + ":" + String(item.sha256 || ""));
      }
    }
    return parts.join(",");
  }

  function indexMediaItems(items) {
    var map = Object.create(null);
    var list = Array.isArray(items) ? items : [];
    for (var i = 0; i < list.length; i += 1) {
      var item = list[i];
      if (item && typeof item === "object" && item.media_id) {
        map[String(item.media_id)] = String(item.sha256 || "");
      }
    }
    return map;
  }

  function diffMediaSnapshot(prevItems, nextItems, trigger) {
    var prevList = Array.isArray(prevItems) ? prevItems : [];
    var nextList = Array.isArray(nextItems) ? nextItems : [];
    if (computeMediaSignature(prevList) === computeMediaSignature(nextList)) {
      return { changed: false, action: "sync", mediaId: null };
    }
    var prevMap = indexMediaItems(prevList);
    var nextMap = indexMediaItems(nextList);
    var added = [];
    var removed = [];
    var modified = [];
    var id;
    for (id in nextMap) {
      if (!(id in prevMap)) {
        added.push(id);
      } else if (prevMap[id] !== nextMap[id]) {
        modified.push(id);
      }
    }
    for (id in prevMap) {
      if (!(id in nextMap)) {
        removed.push(id);
      }
    }
    var trigAction = trigger && typeof trigger.action === "string" ? trigger.action : "";
    var trigId = trigger && trigger.mediaId ? String(trigger.mediaId) : "";
    if (
      trigAction === "uploaded" &&
      added.length === 1 &&
      removed.length === 0 &&
      modified.length === 0 &&
      (!trigId || added[0] === trigId)
    ) {
      return { changed: true, action: "uploaded", mediaId: added[0] };
    }
    if (
      trigAction === "deleted" &&
      removed.length === 1 &&
      added.length === 0 &&
      modified.length === 0 &&
      (!trigId || removed[0] === trigId)
    ) {
      return { changed: true, action: "deleted", mediaId: removed[0] };
    }
    return { changed: true, action: "sync", mediaId: null };
  }

  function coalesceTrigger(existing, incoming) {
    if (!incoming || !incoming.action) {
      return existing || { action: "sync", mediaId: null };
    }
    if (!existing) {
      return {
        action: String(incoming.action),
        mediaId: incoming.mediaId ? String(incoming.mediaId) : null,
      };
    }
    if (
      existing.action === incoming.action &&
      existing.mediaId &&
      incoming.mediaId &&
      existing.mediaId === String(incoming.mediaId)
    ) {
      return existing;
    }
    return { action: "sync", mediaId: null };
  }

  function isHostEditableElement(el) {
    if (!el || typeof el !== "object") {
      return false;
    }
    var tag = el.tagName ? String(el.tagName).toUpperCase() : "";
    if (tag === "IFRAME") {
      return false;
    }
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
      return true;
    }
    return el.isContentEditable === true;
  }

  function isReloadContextBlocked(ctx) {
    return (
      ctx.lifecycleState !== "CLEAN" ||
      Boolean(ctx.manualReloadRequired) ||
      ctx.viewingVersion !== "latest" ||
      Boolean(ctx.hasPendingSubmit) ||
      Boolean(ctx.submitInFlight) ||
      Boolean(ctx.isLightboxOpen) ||
      Boolean(ctx.isHostEditableFocused) ||
      Boolean(ctx.frameEditing) ||
      Boolean(ctx.framePlayingMedia)
    );
  }

  function computeAgeMs(ageField, tsField, now) {
    if (typeof ageField === "number" && isFinite(ageField)) {
      return ageField;
    }
    if (typeof tsField === "number" && tsField > 0) {
      return now - tsField;
    }
    return Infinity;
  }

  function isQuietWindowMet(ctx) {
    var now = typeof ctx.now === "number" ? ctx.now : Date.now();
    var quiet = typeof ctx.quietWindowMs === "number" ? ctx.quietWindowMs : DEFAULT_QUIET_WINDOW_MS;
    var hostAge = computeAgeMs(ctx.lastHostInteractionAgeMs, ctx.lastHostInteractionAt, now);
    if (!ctx.hostSubmitExempt && hostAge < quiet) {
      return false;
    }
    var frameAge = computeAgeMs(ctx.frameLastInteractionAgeMs, ctx.frameLastInteractionAt, now);
    if (!ctx.frameSubmitExempt && frameAge < quiet) {
      return false;
    }
    return true;
  }

  function shouldAutoReloadFrame(ctx) {
    if (!ctx || typeof ctx !== "object" || isReloadContextBlocked(ctx)) {
      return false;
    }
    return isQuietWindowMet(ctx);
  }

  function utf8ByteLength(str) {
    if (typeof TextEncoder === "function") {
      return new TextEncoder().encode(str).length;
    }
    var bytes = 0;
    for (var i = 0; i < str.length; i += 1) {
      var code = str.charCodeAt(i);
      if (code < 0x80) {
        bytes += 1;
      } else if (code < 0x800) {
        bytes += 2;
      } else if (code >= 0xd800 && code <= 0xdbff && i + 1 < str.length) {
        bytes += 4;
        i += 1;
      } else {
        bytes += 3;
      }
    }
    return bytes;
  }

  function createRateState(clockFn) {
    return {
      timestamps: [],
      clock: typeof clockFn === "function" ? clockFn : null,
    };
  }

  function resetRateState(rateState) {
    if (rateState && typeof rateState === "object") {
      rateState.timestamps = [];
    }
  }

  function checkRateLimit(state, maxPerSec) {
    var bucket = state && typeof state === "object" ? state : { timestamps: [] };
    if (!Array.isArray(bucket.timestamps)) {
      bucket.timestamps = [];
    }
    var now = typeof bucket.clock === "function" ? bucket.clock() : Date.now();
    var recent = [];
    for (var i = 0; i < bucket.timestamps.length; i += 1) {
      if (now - bucket.timestamps[i] < 1000) {
        recent.push(bucket.timestamps[i]);
      }
    }
    bucket.timestamps = recent;
    if (bucket.timestamps.length >= maxPerSec) {
      return false;
    }
    bucket.timestamps.push(now);
    return true;
  }

  function validateFrameEnvelope(event, opts) {
    var cfg = opts && typeof opts === "object" ? opts : {};
    var silentIgnore = { ok: false, ignore: true, data: null, respondCode: null, respondError: null };
    if (!event || !cfg.expectedSource || event.source !== cfg.expectedSource) {
      return silentIgnore;
    }
    if (event.origin !== "null") {
      return silentIgnore;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.channel !== cfg.channel) {
      return silentIgnore;
    }
    if (!cfg.expectedNonce || data.nonce !== cfg.expectedNonce) {
      return silentIgnore;
    }
    var limitBytes = typeof cfg.maxBytes === "number" ? cfg.maxBytes : DEFAULT_MAX_MSG_BYTES;
    var encodedSize = 0;
    try {
      encodedSize = utf8ByteLength(JSON.stringify(data));
    } catch (_err) {
      return silentIgnore;
    }
    if (encodedSize > limitBytes) {
      return {
        ok: false,
        ignore: false,
        data: data,
        respondCode: "PAYLOAD_TOO_LARGE",
        respondError: "Message exceeds 256 KiB limit",
      };
    }
    var isExemptReply = Boolean(
      cfg.exemptActivityReqId &&
        data.type === "bridge.activity_reply" &&
        data.reqId === cfg.exemptActivityReqId
    );
    var limitRate = typeof cfg.maxPerSec === "number" ? cfg.maxPerSec : DEFAULT_MAX_MSG_PER_SEC;
    if (!isExemptReply && !checkRateLimit(cfg.rateState, limitRate)) {
      return {
        ok: false,
        ignore: false,
        data: data,
        respondCode: "RATE_LIMITED",
        respondError: "Too many postMessage calls per second",
      };
    }
    return { ok: true, ignore: false, data: data, respondCode: null, respondError: null };
  }

  function resolveBridgePresence(originClientId, data) {
    if (!data || typeof data !== "object") {
      return null;
    }
    if (originClientId && Array.isArray(data.connected_clients)) {
      return data.connected_clients.indexOf(originClientId) !== -1;
    }
    if (originClientId && data.client_id) {
      if (data.client_id !== originClientId) {
        return null;
      }
      return Boolean(data.online);
    }
    if (typeof data.online === "boolean") {
      return data.online;
    }
    return null;
  }

  function normalizeExpiresAtSec(raw) {
    if (typeof raw === "number" && isFinite(raw) && raw > 0) {
      return raw;
    }
    if (typeof raw === "string" && raw) {
      if (NUMERIC_EXP_RE.test(raw)) {
        return Number(raw);
      }
      var parsed = Date.parse(raw);
      if (isFinite(parsed) && parsed > 0) {
        return Math.floor(parsed / 1000);
      }
    }
    return 0;
  }

  function createSyncController(opts) {
    var options = opts && typeof opts === "object" ? opts : {};
    var fetchMediaFn = options.fetchMedia;
    var fetchMetaFn = options.fetchMeta;
    var getGeneration = options.getGeneration || function () { return 0; };
    var onMediaSnapshot = options.onMediaSnapshot || function () {};
    var onMetaSnapshot = options.onMetaSnapshot || function () {};
    var debounceMs = typeof options.debounceMs === "number" ? options.debounceMs : DEFAULT_WAKE_DEBOUNCE_MS;
    var retryDelayMs = typeof options.retryDelayMs === "number" ? options.retryDelayMs : DEFAULT_RETRY_DELAY_MS;
    var maxRetries = typeof options.maxRetries === "number" ? options.maxRetries : DEFAULT_MAX_RETRIES;
    var setTimer = options.setTimeoutFn || global.setTimeout;
    var clearTimer = options.clearTimeoutFn || global.clearTimeout;

    var generation = getGeneration();
    var ready = false;
    var lastItems = [];
    var lastMediaToken = "";
    var mediaTokenExpiresAt = 0;
    var requestSeq = 0;
    var mediaInvalidationSeq = 0;
    var lastAppliedMediaReqSeq = 0;
    var lastAppliedStreamCursor = 0;
    var lastAppliedMetaReqSeq = 0;
    var lastAppliedMetaStreamCursor = 0;
    var dirtyMedia = false;
    var pendingTrigger = null;
    var pendingSnapshot = null;
    var mediaInFlight = false;
    var mediaQueued = false;
    var retryCount = 0;
    var retryTimer = null;
    var wakeTimer = null;
    var wakeInFlight = false;
    var wakeQueued = false;

    function nextRequestSeq() {
      requestSeq += 1;
      return requestSeq;
    }

    function cancelRetryTimer() {
      if (retryTimer !== null) {
        clearTimer(retryTimer);
        retryTimer = null;
      }
    }

    function cancelWakeTimer() {
      if (wakeTimer !== null) {
        clearTimer(wakeTimer);
        wakeTimer = null;
      }
    }

    function acceptTokenCandidate(token, rawExpiresAt) {
      if (!token || typeof token !== "string") {
        return null;
      }
      var nextExpires = normalizeExpiresAtSec(rawExpiresAt);
      if (nextExpires > 0 && mediaTokenExpiresAt > 0 && nextExpires < mediaTokenExpiresAt) {
        return null;
      }
      var rotated = token !== lastMediaToken || nextExpires > mediaTokenExpiresAt;
      lastMediaToken = token;
      if (nextExpires > mediaTokenExpiresAt) {
        mediaTokenExpiresAt = nextExpires;
      }
      return {
        mediaToken: token,
        expiresAt: nextExpires > 0 ? nextExpires : (rawExpiresAt || null),
        expiresAtSec: nextExpires,
        rotated: rotated,
      };
    }

    function canAcceptToken(rawExpiresAt) {
      var nextExpires = normalizeExpiresAtSec(rawExpiresAt);
      if (nextExpires > 0 && mediaTokenExpiresAt > 0 && nextExpires < mediaTokenExpiresAt) {
        return false;
      }
      return true;
    }

    function mergePendingToken(existingToken, nextToken) {
      if (!nextToken || !nextToken.mediaToken) {
        return existingToken || null;
      }
      if (!existingToken || !existingToken.mediaToken) {
        return nextToken;
      }
      var prevExp = normalizeExpiresAtSec(existingToken.expiresAt);
      var nextExp = normalizeExpiresAtSec(nextToken.expiresAt);
      if (nextExp > 0 && prevExp > 0 && nextExp < prevExp) {
        return existingToken;
      }
      return nextToken;
    }

    function isSnapshotStale(meta) {
      if (!meta || typeof meta !== "object") {
        return false;
      }
      var cursor = typeof meta.streamCursor === "number" ? meta.streamCursor : 0;
      if (cursor > 0 && lastAppliedStreamCursor > 0) {
        if (cursor < lastAppliedStreamCursor) {
          return true;
        }
        if (cursor > lastAppliedStreamCursor) {
          return false;
        }
      }
      var req = typeof meta.reqSeq === "number" ? meta.reqSeq : 0;
      if (req > 0 && lastAppliedMediaReqSeq > 0 && req < lastAppliedMediaReqSeq) {
        return true;
      }
      return false;
    }

    function ingestMediaSnapshot(nextItems, tokenInfo, trigger, meta) {
      var items = Array.isArray(nextItems) ? nextItems : [];
      var info = meta && typeof meta === "object" ? meta : {};
      var req = typeof info.reqSeq === "number" ? info.reqSeq : 0;
      var cursor = typeof info.streamCursor === "number" ? info.streamCursor : 0;
      var acceptedToken = tokenInfo && tokenInfo.mediaToken
        ? acceptTokenCandidate(tokenInfo.mediaToken, tokenInfo.expiresAt)
        : null;

      if (!ready) {
        var bufferedToken = pendingSnapshot ? pendingSnapshot.tokenInfo : null;
        var bufferedTrigger = pendingSnapshot ? pendingSnapshot.trigger : null;
        var prevReq = pendingSnapshot ? pendingSnapshot.reqSeq : 0;
        var prevCursor = pendingSnapshot ? pendingSnapshot.streamCursor : 0;
        var olderThanBuffered =
          (cursor > 0 && prevCursor > 0 && cursor < prevCursor) ||
          (req > 0 && prevReq > 0 && req < prevReq);
        if (olderThanBuffered) {
          if (pendingSnapshot && acceptedToken) {
            pendingSnapshot.tokenInfo = mergePendingToken(bufferedToken, tokenInfo);
          }
          return false;
        }
        pendingSnapshot = {
          items: items,
          tokenInfo: mergePendingToken(bufferedToken, tokenInfo),
          trigger: coalesceTrigger(bufferedTrigger, trigger),
          reqSeq: req,
          streamCursor: cursor,
        };
        return true;
      }

      if (isSnapshotStale(info)) {
        if (acceptedToken && acceptedToken.rotated) {
          onMediaSnapshot(lastItems.slice(), { changed: false, action: "sync", mediaId: null }, acceptedToken, null);
        }
        return false;
      }

      if (req > lastAppliedMediaReqSeq) {
        lastAppliedMediaReqSeq = req;
      }
      if (cursor > lastAppliedStreamCursor) {
        lastAppliedStreamCursor = cursor;
      }
      var diff = diffMediaSnapshot(lastItems, items, trigger);
      if (diff.changed) {
        lastItems = items.slice();
      }
      if (diff.changed || (acceptedToken && acceptedToken.rotated)) {
        onMediaSnapshot(items.slice(), diff, acceptedToken, trigger || null);
      }
      return true;
    }

    function isMetaSnapshotStale(reqSeq, cursor) {
      if (cursor > 0 && lastAppliedMetaStreamCursor > 0) {
        if (cursor < lastAppliedMetaStreamCursor) {
          return true;
        }
        if (cursor > lastAppliedMetaStreamCursor) {
          return false;
        }
      }
      if (reqSeq > 0 && lastAppliedMetaReqSeq > 0 && reqSeq < lastAppliedMetaReqSeq) {
        return true;
      }
      return false;
    }

    function applyMetaSnapshot(meta, startReqSeq, startInvSeq) {
      if (!meta || typeof meta !== "object") {
        return false;
      }
      var opGen = generation;
      var reqSeq = typeof startReqSeq === "number" ? startReqSeq : nextRequestSeq();
      var hasInvWatermark = typeof startInvSeq === "number";
      var cursor = typeof meta.stream_cursor === "number" ? meta.stream_cursor : 0;
      var metaApplied = false;

      if (!isMetaSnapshotStale(reqSeq, cursor)) {
        if (reqSeq > lastAppliedMetaReqSeq) {
          lastAppliedMetaReqSeq = reqSeq;
        }
        if (cursor > lastAppliedMetaStreamCursor) {
          lastAppliedMetaStreamCursor = cursor;
        }
        metaApplied = true;
        onMetaSnapshot(meta);
        if (opGen !== generation || opGen !== getGeneration()) {
          return true;
        }
      }

      var tInfo = meta.media_token
        ? {
            mediaToken: String(meta.media_token),
            expiresAt: meta.media_token_expires_at || null,
          }
        : null;

      if (Array.isArray(meta.media)) {
        var canClearDirty = hasInvWatermark && mediaInvalidationSeq === startInvSeq;
        var trig = canClearDirty ? pendingTrigger : null;
        var applied = ingestMediaSnapshot(meta.media, tInfo, trig, {
          reqSeq: reqSeq,
          streamCursor: cursor,
        });
        if (applied && canClearDirty) {
          dirtyMedia = false;
          pendingTrigger = null;
        }
      } else if (tInfo) {
        var rotated = acceptTokenCandidate(tInfo.mediaToken, tInfo.expiresAt);
        if (rotated && rotated.rotated && ready) {
          onMediaSnapshot(lastItems.slice(), { changed: false, action: "sync", mediaId: null }, rotated, null);
        }
      }
      return metaApplied;
    }

    function scheduleRetry(opGen) {
      if (retryCount >= maxRetries || retryTimer !== null) {
        return;
      }
      retryCount += 1;
      retryTimer = setTimer(function () {
        retryTimer = null;
        if (opGen !== generation || opGen !== getGeneration()) {
          return;
        }
        if (dirtyMedia && !mediaInFlight) {
          startMediaFetch();
        }
      }, retryDelayMs);
    }

    function startMediaFetch() {
      if (typeof fetchMediaFn !== "function") {
        return;
      }
      if (mediaInFlight) {
        mediaQueued = true;
        return;
      }
      cancelRetryTimer();
      var opGen = generation;
      var reqSeq = nextRequestSeq();
      var startInvSeq = mediaInvalidationSeq;
      var trigger = pendingTrigger;
      pendingTrigger = null;
      mediaInFlight = true;
      mediaQueued = false;

      var promise;
      try {
        promise = Promise.resolve(fetchMediaFn());
      } catch (_syncErr) {
        promise = Promise.reject(_syncErr);
      }

      promise.then(
        function (payload) {
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
          mediaInFlight = false;
          if (!payload || !Array.isArray(payload.items)) {
            dirtyMedia = true;
            pendingTrigger = coalesceTrigger(pendingTrigger, trigger);
            scheduleRetry(opGen);
            return;
          }
          retryCount = 0;
          var tokenInfo = payload.media_token
            ? {
                mediaToken: String(payload.media_token),
                expiresAt: payload.media_token_expires_at || null,
              }
            : null;
          var cursor = typeof payload.stream_cursor === "number" ? payload.stream_cursor : 0;
          ingestMediaSnapshot(payload.items, tokenInfo, trigger, {
            reqSeq: reqSeq,
            streamCursor: cursor,
          });
          var newInvalidationArrived = mediaInvalidationSeq > startInvSeq;
          dirtyMedia = mediaQueued || newInvalidationArrived;
          if (dirtyMedia) {
            mediaQueued = false;
            startMediaFetch();
          }
        },
        function () {
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
          mediaInFlight = false;
          dirtyMedia = true;
          pendingTrigger = coalesceTrigger(pendingTrigger, trigger);
          scheduleRetry(opGen);
        }
      );
    }

    function onNewGeneration(nextGen) {
      generation = typeof nextGen === "number" ? nextGen : getGeneration();
      ready = false;
      lastItems = [];
      lastMediaToken = "";
      mediaTokenExpiresAt = 0;
      mediaInvalidationSeq = 0;
      lastAppliedMediaReqSeq = 0;
      lastAppliedStreamCursor = 0;
      lastAppliedMetaReqSeq = 0;
      lastAppliedMetaStreamCursor = 0;
      dirtyMedia = false;
      pendingTrigger = null;
      pendingSnapshot = null;
      mediaInFlight = false;
      mediaQueued = false;
      retryCount = 0;
      wakeInFlight = false;
      wakeQueued = false;
      cancelRetryTimer();
    }

    function markFrameReady(gen, initialItems, initialTokenInfo, renderInfo) {
      if (typeof gen === "number" && gen !== getGeneration()) {
        return;
      }
      generation = typeof gen === "number" ? gen : getGeneration();
      ready = true;
      lastItems = Array.isArray(initialItems) ? initialItems.slice() : [];
      var rInfo = renderInfo && typeof renderInfo === "object" ? renderInfo : {};
      var rReq = typeof rInfo.startReqSeq === "number" ? rInfo.startReqSeq : 0;
      var rCursor = typeof rInfo.streamCursor === "number" ? rInfo.streamCursor : 0;
      if (rReq > lastAppliedMediaReqSeq) {
        lastAppliedMediaReqSeq = rReq;
      }
      if (rCursor > lastAppliedStreamCursor) {
        lastAppliedStreamCursor = rCursor;
      }
      if (rReq > lastAppliedMetaReqSeq) {
        lastAppliedMetaReqSeq = rReq;
      }
      if (rCursor > lastAppliedMetaStreamCursor) {
        lastAppliedMetaStreamCursor = rCursor;
      }
      if (initialTokenInfo && initialTokenInfo.mediaToken) {
        acceptTokenCandidate(initialTokenInfo.mediaToken, initialTokenInfo.expiresAt);
      }
      if (pendingSnapshot) {
        var snap = pendingSnapshot;
        pendingSnapshot = null;
        var olderThanRender =
          (snap.streamCursor > 0 && rCursor > 0 && snap.streamCursor < rCursor) ||
          (snap.reqSeq > 0 && rReq > 0 && snap.reqSeq < rReq);
        if (!olderThanRender) {
          ingestMediaSnapshot(snap.items, snap.tokenInfo, snap.trigger, {
            reqSeq: snap.reqSeq,
            streamCursor: snap.streamCursor,
          });
        } else if (snap.tokenInfo && snap.tokenInfo.mediaToken) {
          var tok = acceptTokenCandidate(snap.tokenInfo.mediaToken, snap.tokenInfo.expiresAt);
          if (tok && tok.rotated) {
            onMediaSnapshot(lastItems.slice(), { changed: false, action: "sync", mediaId: null }, tok, null);
          }
        }
      }
      if (dirtyMedia && !mediaInFlight) {
        startMediaFetch();
      }
    }

    function notifyMediaChanged(trigger) {
      mediaInvalidationSeq += 1;
      dirtyMedia = true;
      pendingTrigger = coalesceTrigger(pendingTrigger, trigger);
      if (!ready) {
        return;
      }
      startMediaFetch();
    }

    function runWakeCatchUp() {
      wakeTimer = null;
      if (typeof fetchMetaFn !== "function") {
        return;
      }
      // Callers must always pair getGeneration() increments with onNewGeneration()
      // so wakeInFlight/wakeQueued reset cleanly across iframe reloads.
      if (wakeInFlight) {
        wakeQueued = true;
        return;
      }
      var opGen = getGeneration();
      var startReqSeq = nextRequestSeq();
      var startInvSeq = mediaInvalidationSeq;
      wakeInFlight = true;
      wakeQueued = false;
      var promise;
      try {
        promise = Promise.resolve(fetchMetaFn());
      } catch (_syncErr) {
        promise = Promise.reject(_syncErr);
      }
      promise.then(
        function (meta) {
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
          wakeInFlight = false;
          if (meta && typeof meta === "object") {
            applyMetaSnapshot(meta, startReqSeq, startInvSeq);
            if (opGen !== generation || opGen !== getGeneration()) {
              return;
            }
          }
          if (dirtyMedia && ready && !mediaInFlight) {
            startMediaFetch();
          }
          if (wakeQueued) {
            wakeQueued = false;
            runWakeCatchUp();
          }
        },
        function () {
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
          wakeInFlight = false;
          if (wakeQueued) {
            wakeQueued = false;
            runWakeCatchUp();
          }
        }
      );
    }

    function scheduleWakeCatchUp() {
      if (wakeTimer !== null) {
        return;
      }
      wakeTimer = setTimer(runWakeCatchUp, debounceMs);
    }

    return {
      onNewGeneration: onNewGeneration,
      markFrameReady: markFrameReady,
      notifyMediaChanged: notifyMediaChanged,
      refreshMedia: startMediaFetch,
      nextRequestSeq: nextRequestSeq,
      applyMetaSnapshot: applyMetaSnapshot,
      ingestMediaSnapshot: ingestMediaSnapshot,
      scheduleWakeCatchUp: scheduleWakeCatchUp,
      runWakeCatchUp: runWakeCatchUp,
      canAcceptToken: canAcceptToken,
      acceptTokenCandidate: acceptTokenCandidate,
      getMediaToken: function () { return lastMediaToken; },
      getMediaTokenExpiresAt: function () { return mediaTokenExpiresAt; },
      isDirtyMedia: function () { return dirtyMedia; },
      dispose: function () {
        cancelRetryTimer();
        cancelWakeTimer();
      },
    };
  }

  global.LAViewerSync = {
    computeMediaSignature: computeMediaSignature,
    diffMediaSnapshot: diffMediaSnapshot,
    isHostEditableElement: isHostEditableElement,
    shouldAutoReloadFrame: shouldAutoReloadFrame,
    validateFrameEnvelope: validateFrameEnvelope,
    createRateState: createRateState,
    resetRateState: resetRateState,
    resolveBridgePresence: resolveBridgePresence,
    normalizeArtifactId: normalizeArtifactId,
    normalizeExpiresAtSec: normalizeExpiresAtSec,
    createSyncController: createSyncController,
  };
})(window);
