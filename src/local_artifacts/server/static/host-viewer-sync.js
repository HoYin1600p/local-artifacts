/* local-artifacts Host Viewer Sync Helpers & Reconciliation Controller (ES5) */
(function (global) {
  "use strict";

  var DEFAULT_QUIET_WINDOW_MS = 1500;
  var DEFAULT_WAKE_DEBOUNCE_MS = 1000;
  var DEFAULT_RETRY_DELAY_MS = 250;
  var DEFAULT_MAX_RETRIES = 1;
  var DEFAULT_MAX_MSG_PER_SEC = 20;
  var DEFAULT_MAX_MSG_BYTES = 262144;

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

  function validateFrameEnvelope(
    event,
    expectedSource,
    channel,
    expectedNonce,
    rateState,
    maxPerSec,
    maxBytes
  ) {
    var silentIgnore = { ok: false, ignore: true, data: null, respondCode: null, respondError: null };
    if (!event || !expectedSource || event.source !== expectedSource) {
      return silentIgnore;
    }
    if (event.origin !== "null") {
      return silentIgnore;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.channel !== channel) {
      return silentIgnore;
    }
    if (!expectedNonce || data.nonce !== expectedNonce) {
      return silentIgnore;
    }
    var limitRate = typeof maxPerSec === "number" ? maxPerSec : DEFAULT_MAX_MSG_PER_SEC;
    var limitBytes = typeof maxBytes === "number" ? maxBytes : DEFAULT_MAX_MSG_BYTES;
    var state = rateState && typeof rateState === "object" ? rateState : { timestamps: [] };
    if (!Array.isArray(state.timestamps)) {
      state.timestamps = [];
    }
    var now = typeof state.clock === "function" ? state.clock() : Date.now();
    var recent = [];
    for (var i = 0; i < state.timestamps.length; i += 1) {
      if (now - state.timestamps[i] < 1000) {
        recent.push(state.timestamps[i]);
      }
    }
    state.timestamps = recent;
    if (state.timestamps.length >= limitRate) {
      return {
        ok: false,
        ignore: false,
        data: data,
        respondCode: "RATE_LIMITED",
        respondError: "Too many postMessage calls per second",
      };
    }
    state.timestamps.push(now);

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

  function normalizeExpiresAtMs(raw) {
    if (typeof raw === "number" && isFinite(raw) && raw > 0) {
      return raw;
    }
    if (typeof raw === "string" && raw) {
      var parsed = Date.parse(raw);
      if (isFinite(parsed) && parsed > 0) {
        return parsed;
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
    var mediaAppliedSeq = 0;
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
      var nextExpires = normalizeExpiresAtMs(rawExpiresAt);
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
        expiresAtMs: nextExpires,
        rotated: rotated,
      };
    }

    function canAcceptToken(rawExpiresAt) {
      var nextExpires = normalizeExpiresAtMs(rawExpiresAt);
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
      var prevExp = normalizeExpiresAtMs(existingToken.expiresAt);
      var nextExp = normalizeExpiresAtMs(nextToken.expiresAt);
      if (nextExp > 0 && prevExp > 0 && nextExp < prevExp) {
        return existingToken;
      }
      return nextToken;
    }

    function ingestMediaSnapshot(nextItems, tokenInfo, trigger) {
      var items = Array.isArray(nextItems) ? nextItems : [];
      if (!ready) {
        var bufferedToken = pendingSnapshot ? pendingSnapshot.tokenInfo : null;
        var bufferedTrigger = pendingSnapshot ? pendingSnapshot.trigger : null;
        pendingSnapshot = {
          items: items,
          tokenInfo: mergePendingToken(bufferedToken, tokenInfo),
          trigger: coalesceTrigger(bufferedTrigger, trigger),
        };
        return;
      }
      var acceptedToken = tokenInfo && tokenInfo.mediaToken
        ? acceptTokenCandidate(tokenInfo.mediaToken, tokenInfo.expiresAt)
        : null;
      var diff = diffMediaSnapshot(lastItems, items, trigger);
      if (diff.changed) {
        lastItems = items.slice();
      }
      if (diff.changed || (acceptedToken && acceptedToken.rotated)) {
        onMediaSnapshot(items.slice(), diff, acceptedToken, trigger || null);
      }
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
      var startAppliedSeq = mediaAppliedSeq;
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
          dirtyMedia = mediaQueued;
          if (startAppliedSeq === mediaAppliedSeq) {
            var tokenInfo = payload.media_token
              ? {
                  mediaToken: String(payload.media_token),
                  expiresAt: payload.media_token_expires_at || null,
                }
              : null;
            ingestMediaSnapshot(payload.items, tokenInfo, trigger);
          }
          if (mediaQueued) {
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
      mediaAppliedSeq = 0;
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

    function markFrameReady(gen, initialItems, initialTokenInfo) {
      if (typeof gen === "number" && gen !== getGeneration()) {
        return;
      }
      generation = typeof gen === "number" ? gen : getGeneration();
      ready = true;
      lastItems = Array.isArray(initialItems) ? initialItems.slice() : [];
      if (initialTokenInfo && initialTokenInfo.mediaToken) {
        acceptTokenCandidate(initialTokenInfo.mediaToken, initialTokenInfo.expiresAt);
      }
      if (pendingSnapshot) {
        var snap = pendingSnapshot;
        pendingSnapshot = null;
        ingestMediaSnapshot(snap.items, snap.tokenInfo, snap.trigger);
      }
      if (dirtyMedia && !mediaInFlight) {
        startMediaFetch();
      }
    }

    function notifyMediaChanged(trigger) {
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
      if (wakeInFlight) {
        wakeQueued = true;
        return;
      }
      var opGen = getGeneration();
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
          wakeInFlight = false;
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
          if (meta && typeof meta === "object") {
            onMetaSnapshot(meta);
            if (Array.isArray(meta.media)) {
              dirtyMedia = false;
              mediaAppliedSeq += 1;
              var tInfo = meta.media_token
                ? {
                    mediaToken: String(meta.media_token),
                    expiresAt: meta.media_token_expires_at || null,
                  }
                : null;
              var trig = pendingTrigger;
              pendingTrigger = null;
              ingestMediaSnapshot(meta.media, tInfo, trig);
            } else if (meta.media_token) {
              var rotated = acceptTokenCandidate(
                String(meta.media_token),
                meta.media_token_expires_at || null
              );
              if (rotated && rotated.rotated && ready) {
                onMediaSnapshot(lastItems.slice(), { changed: false, action: "sync", mediaId: null }, rotated, null);
              }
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
          wakeInFlight = false;
          if (opGen !== generation || opGen !== getGeneration()) {
            return;
          }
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
      ingestMediaSnapshot: ingestMediaSnapshot,
      scheduleWakeCatchUp: scheduleWakeCatchUp,
      runWakeCatchUp: runWakeCatchUp,
      canAcceptToken: canAcceptToken,
      acceptTokenCandidate: acceptTokenCandidate,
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
    normalizeExpiresAtMs: normalizeExpiresAtMs,
    createSyncController: createSyncController,
  };
})(window);
