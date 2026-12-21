/* local-artifacts ArtifactBridge SDK v1.1.0 (runs inside sandboxed srcdoc iframe) */
(function () {
  "use strict";

  var CHANNEL = "local-artifacts:v1";
  var bootstrapEl = document.querySelector('script#la-bootstrap[type="application/json"]');
  var bootstrap = {};
  if (bootstrapEl) {
    try {
      bootstrap = JSON.parse(bootstrapEl.textContent || "{}");
    } catch (_err) {
      bootstrap = {};
    }
    if (bootstrapEl.parentNode) {
      bootstrapEl.parentNode.removeChild(bootstrapEl);
    }
  }

  // Keep nonces and media capability token strictly inside private closure scope.
  var frameNonce = String(bootstrap.frameNonce || "");
  var hostNonce = String(bootstrap.hostNonce || "");
  var parentOrigin = String(bootstrap.parentOrigin || "");
  var mediaToken = String(bootstrap.mediaToken || "");
  var mediaTokenExpiresAt =
    typeof bootstrap.mediaTokenExpiresAt === "number" &&
    isFinite(bootstrap.mediaTokenExpiresAt) &&
    bootstrap.mediaTokenExpiresAt > 0
      ? bootstrap.mediaTokenExpiresAt
      : 0;
  var rawMeta = bootstrap.meta && typeof bootstrap.meta === "object" ? bootstrap.meta : {};

  var LIGHTBOX_MAX_PAYLOAD_BYTES = 200 * 1024;
  var MEDIA_TARGET_RE = /^med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mov|mp3|wav|ogg))?$/i;

  var meta = Object.freeze({
    artifactId: String(rawMeta.artifactId || ""),
    version: Number(rawMeta.version || 1),
    title: String(rawMeta.title || ""),
    pushMode: String(rawMeta.pushMode || "explicit_submit"),
    debounceMs: Number(rawMeta.debounceMs || 2000),
    stateSchemaVersion: Number(rawMeta.stateSchemaVersion || 1),
    sdkVersion: String(rawMeta.sdkVersion || "1.1.0"),
    theme: rawMeta.theme === "light" ? "light" : "dark",
  });

  function deepClone(value) {
    if (value === null || typeof value !== "object") {
      return value;
    }
    if (typeof structuredClone === "function") {
      try {
        return structuredClone(value);
      } catch (_err) {
        // Fallback below for non-cloneable edge objects.
      }
    }
    try {
      return JSON.parse(JSON.stringify(value));
    } catch (_err2) {
      return {};
    }
  }

  function createMemoryStorage() {
    var store = Object.create(null);
    return {
      get length() {
        return Object.keys(store).length;
      },
      key: function (index) {
        var keys = Object.keys(store);
        return index >= 0 && index < keys.length ? keys[index] : null;
      },
      getItem: function (key) {
        var k = String(key);
        return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
      },
      setItem: function (key, value) {
        store[String(key)] = String(value);
      },
      removeItem: function (key) {
        delete store[String(key)];
      },
      clear: function () {
        store = Object.create(null);
      },
    };
  }

  function ensureStorage(propName) {
    var ok = false;
    try {
      var ref = window[propName];
      if (ref && typeof ref.getItem === "function") {
        ref.getItem("__la_probe__");
        ok = true;
      }
    } catch (_err) {
      ok = false;
    }
    if (!ok) {
      try {
        Object.defineProperty(window, propName, {
          value: createMemoryStorage(),
          configurable: true,
          enumerable: true,
          writable: false,
        });
      } catch (_err2) {
        // Ignore if environment forbids redefining the property.
      }
    }
  }

  ensureStorage("localStorage");
  ensureStorage("sessionStorage");

  var currentState =
    bootstrap.state && typeof bootstrap.state === "object" ? deepClone(bootstrap.state) : {};
  var stateRevision = Number(rawMeta.stateRevision || 0);
  var disposed = false;
  var readySent = false;
  var submitInFlight = false;
  var lastSubmitAtMs = 0;
  var conflictAborted = false;
  var conflictError = null;
  var reqCounter = 0;
  var pending = new Map();
  var saveChain = Promise.resolve();

  var hostMessageHandlers = new Set();
  var stateChangedHandlers = new Set();
  var mediaChangedHandlers = new Set();
  var beforeReloadHandlers = new Set();

  var currentMedia = [];
  var ACTIVITY_THROTTLE_MS = 1000;
  var NON_EDITABLE_INPUT_TYPES = {
    button: true,
    submit: true,
    reset: true,
    checkbox: true,
    radio: true,
    image: true,
    hidden: true,
  };
  var activeMediaEls = new Set();
  var mediaObserver = null;
  var lastInteractionAt = 0;
  var lastActivityEmitAt = 0;
  var activityThrottleTimer = null;
  var activityTrailingPending = false;
  var focusoutTimer = null;
  var lastReportedEditing = false;
  var lastReportedPlaying = false;
  var windowFocused = true;
  if (document && typeof document.hasFocus === "function") {
    try {
      windowFocused = Boolean(document.hasFocus());
    } catch (_errFocus) {
      windowFocused = true;
    }
  }

  function nextReqId() {
    reqCounter += 1;
    return "req_" + reqCounter + "_" + Date.now();
  }

  function buildNullProtoMessage(fields) {
    var obj = Object.create(null);
    if (fields && typeof fields === "object") {
      Object.keys(fields).forEach(function (k) {
        obj[k] = fields[k];
      });
    }
    return obj;
  }

  function postToHost(type, payload) {
    if (disposed || !parentOrigin || !window.parent || window.parent === window) {
      return;
    }
    // Use a null-prototype object so author Object.prototype setters (e.g. "nonce")
    // cannot intercept frameNonce before postMessage.
    var msg = buildNullProtoMessage(payload);
    msg.channel = CHANNEL;
    msg.nonce = frameNonce;
    msg.type = type;
    window.parent.postMessage(msg, parentOrigin);
  }

  function requestHost(type, payload, timeoutMs) {
    if (disposed) {
      return Promise.reject(new Error("ArtifactBridge disposed"));
    }
    var reqId = nextReqId();
    var limit = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : 30000;
    return new Promise(function (resolve, reject) {
      var timer = setTimeout(function () {
        pending.delete(reqId);
        reject(new Error("Bridge request timed out: " + type));
      }, limit);
      pending.set(reqId, { resolve: resolve, reject: reject, timer: timer });
      var reqPayload = buildNullProtoMessage(payload);
      reqPayload.reqId = reqId;
      postToHost(type, reqPayload);
    });
  }

  function stopMediaObserver() {
    if (mediaObserver) {
      try {
        mediaObserver.disconnect();
      } catch (_err) {
        // Ignore observer disconnect errors during teardown.
      }
      mediaObserver = null;
    }
  }

  function rejectAllPending(reason) {
    if (disposed) {
      return;
    }
    disposed = true;
    stopMediaObserver();
    if (activityThrottleTimer !== null) {
      clearTimeout(activityThrottleTimer);
      activityThrottleTimer = null;
    }
    if (focusoutTimer !== null) {
      clearTimeout(focusoutTimer);
      focusoutTimer = null;
    }
    activityTrailingPending = false;
    var err = new Error(reason || "Bridge disposed");
    pending.forEach(function (entry) {
      clearTimeout(entry.timer);
      entry.reject(err);
    });
    pending.clear();
  }

  function invokeHandlers(set, arg) {
    var results = [];
    set.forEach(function (fn) {
      try {
        results.push(fn(deepClone(arg)));
      } catch (_err) {
        // Isolate subscriber errors so remaining handlers still fire.
      }
    });
    return results;
  }

  function applyTheme(theme) {
    if (theme === "light" || theme === "dark") {
      document.documentElement.setAttribute("data-theme", theme);
    }
  }

  function isConflictError(err) {
    return Boolean(
      err && (err.code === "STATE_CONFLICT" || err.code === "VERSION_CONFLICT")
    );
  }

  applyTheme(meta.theme);

  window.addEventListener("message", function (event) {
    if (disposed) {
      return;
    }
    if (event.source !== window.parent) {
      return;
    }
    if (!parentOrigin || event.origin !== parentOrigin) {
      return;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.channel !== CHANNEL) {
      return;
    }
    if (!hostNonce || data.hostNonce !== hostNonce) {
      return;
    }

    var type = String(data.type || "");
    if (type === "host.response") {
      var entry = pending.get(data.reqId);
      if (!entry) {
        return;
      }
      pending.delete(data.reqId);
      clearTimeout(entry.timer);
      if (data.ok) {
        var hasRespRev = typeof data.stateRevision === "number" && isFinite(data.stateRevision);
        var isRespCurrentOrNewer = !hasRespRev || data.stateRevision >= stateRevision;
        if (hasRespRev && data.stateRevision > stateRevision) {
          stateRevision = data.stateRevision;
        }
        if (isRespCurrentOrNewer && data.state && typeof data.state === "object") {
          currentState = deepClone(data.state);
        }
        entry.resolve(data.result || { stateRevision: stateRevision });
      } else {
        var e = new Error(String(data.error || "Host rejected request"));
        if (data.code) {
          e.code = String(data.code);
        }
        entry.reject(e);
      }
      return;
    }

    if (type === "host.state_updated") {
      var hasUpdateRev = typeof data.stateRevision === "number" && isFinite(data.stateRevision);
      if (hasUpdateRev && data.stateRevision < stateRevision) {
        return;
      }
      if (data.state && typeof data.state === "object") {
        currentState = deepClone(data.state);
      }
      if (hasUpdateRev) {
        stateRevision = data.stateRevision;
      }
      conflictAborted = false;
      conflictError = null;
      invokeHandlers(stateChangedHandlers, {
        state: currentState,
        stateRevision: stateRevision,
        source: String(data.source || "host"),
      });
      return;
    }

    if (type === "host.media_updated") {
      if (typeof data.mediaToken === "string") {
        applyMediaToken(data.mediaToken, data.mediaTokenExpiresAt);
      }
      if (Array.isArray(data.media)) {
        currentMedia = normalizeMediaList(data.media);
      }
      invokeHandlers(mediaChangedHandlers, {
        media: currentMedia,
        action: typeof data.action === "string" && data.action ? data.action : "sync",
        mediaId: typeof data.mediaId === "string" && data.mediaId ? data.mediaId : null,
        timestamp:
          typeof data.timestamp === "number" && isFinite(data.timestamp)
            ? data.timestamp
            : Date.now(),
      });
      return;
    }

    if (type === "host.query_activity") {
      var activitySnap = computeActivitySnapshot();
      lastReportedEditing = activitySnap.editing;
      lastReportedPlaying = activitySnap.playingMedia;
      postToHost("bridge.activity_reply", {
        reqId: typeof data.reqId === "string" ? data.reqId : "",
        editing: activitySnap.editing,
        playingMedia: activitySnap.playingMedia,
        lastInteractionAgeMs: activitySnap.lastInteractionAgeMs,
      });
      return;
    }

    if (type === "host.message") {
      invokeHandlers(hostMessageHandlers, data.payload !== undefined ? data.payload : data);
      return;
    }

    if (type === "host.before_reload") {
      var outcomes = invokeHandlers(beforeReloadHandlers, {
        newVersion: Number(data.newVersion || meta.version),
      });
      Promise.allSettled(outcomes).then(function () {
        postToHost("bridge.before_reload_ack", { reqId: data.reqId || "" });
      });
      return;
    }

    if (type === "host.theme") {
      applyTheme(data.theme);
      return;
    }

    if (type === "host.media_token") {
      if (data.ok === true && typeof data.mediaToken === "string") {
        applyMediaToken(data.mediaToken, data.expiresAt);
      }
      var tokenEntry = data.reqId ? pending.get(data.reqId) : null;
      if (tokenEntry) {
        pending.delete(data.reqId);
        clearTimeout(tokenEntry.timer);
        if (data.ok === true) {
          tokenEntry.resolve(mediaToken);
        } else {
          tokenEntry.reject(new Error(String(data.error || "Failed to refresh media token")));
        }
      }
      return;
    }

    if (type === "host.dispose") {
      rejectAllPending("Frame disposed by host");
    }
  });

  // Prevent default browser navigation on form submission while allowing
  // author <form onsubmit="..."> handlers and native reportValidity() to run.
  document.addEventListener(
    "submit",
    function (event) {
      if (!event.defaultPrevented) {
        event.preventDefault();
      }
    },
    false
  );

  // Cleanly reject pending promises on real teardown, preserving Safari bfcache.
  window.addEventListener("pagehide", function (event) {
    if (event && event.persisted) {
      return;
    }
    rejectAllPending("Frame unloaded");
  });
  window.addEventListener("beforeunload", function () {
    rejectAllPending("Frame unloading");
  });

  function subscribe(set, handler) {
    if (typeof handler !== "function") {
      throw new TypeError("Handler must be a function");
    }
    set.add(handler);
    return function unsubscribe() {
      set.delete(handler);
    };
  }

  function applyLocalMerge(target, patch) {
    if (!patch || typeof patch !== "object" || Array.isArray(patch)) {
      return patch;
    }
    var next =
      target && typeof target === "object" && !Array.isArray(target) ? deepClone(target) : {};
    Object.keys(patch).forEach(function (key) {
      var val = patch[key];
      if (val === null) {
        delete next[key];
      } else if (val && typeof val === "object" && !Array.isArray(val)) {
        next[key] = applyLocalMerge(next[key], val);
      } else {
        next[key] = deepClone(val);
      }
    });
    return next;
  }

  function emitReady() {
    if (readySent || disposed) {
      return;
    }
    readySent = true;
    postToHost("bridge.ready", {
      sdkVersion: meta.sdkVersion,
      artifactId: meta.artifactId,
      version: meta.version,
      stateRevision: stateRevision,
    });
  }

  function utf8ByteLength(str) {
    if (typeof TextEncoder === "function") {
      return new TextEncoder().encode(str).length;
    }
    try {
      return unescape(encodeURIComponent(str)).length;
    } catch (_err) {
      return str.length;
    }
  }

  function appendOrReplaceMt(queryStr, token) {
    var parts = [];
    if (queryStr) {
      var rawPairs = queryStr.split("&");
      var i;
      for (i = 0; i < rawPairs.length; i += 1) {
        var pair = rawPairs[i];
        if (!pair) {
          continue;
        }
        var eqIdx = pair.indexOf("=");
        var key = eqIdx === -1 ? pair : pair.slice(0, eqIdx);
        if (key === "mt") {
          continue;
        }
        parts.push(pair);
      }
    }
    if (token) {
      parts.push("mt=" + encodeURIComponent(token));
    }
    return parts.join("&");
  }

  function resolveMediaUrl(idOrPath) {
    if (typeof idOrPath !== "string") {
      return "";
    }
    var trimmed = idOrPath.trim();
    if (!trimmed) {
      return "";
    }
    var artifactId = meta.artifactId;
    if (!artifactId) {
      return trimmed;
    }

    var hashIdx = trimmed.indexOf("#");
    var beforeHash = hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
    var fragment = hashIdx === -1 ? "" : trimmed.slice(hashIdx);
    var queryIdx = beforeHash.indexOf("?");
    var pathPart = queryIdx === -1 ? beforeHash : beforeHash.slice(0, queryIdx);
    var queryPart = queryIdx === -1 ? "" : beforeHash.slice(queryIdx + 1);

    var target = "";
    if (MEDIA_TARGET_RE.test(pathPart)) {
      target = pathPart;
    } else if (pathPart.indexOf("/media/") === 0) {
      var relParts = pathPart.split("/");
      if (relParts.length === 4 && relParts[2] === artifactId && MEDIA_TARGET_RE.test(relParts[3])) {
        target = relParts[3];
      } else {
        return trimmed;
      }
    } else if (parentOrigin && pathPart.indexOf(parentOrigin + "/media/") === 0) {
      var suffix = pathPart.slice(parentOrigin.length);
      var absParts = suffix.split("/");
      if (absParts.length === 4 && absParts[2] === artifactId && MEDIA_TARGET_RE.test(absParts[3])) {
        target = absParts[3];
      } else {
        return trimmed;
      }
    } else {
      return trimmed;
    }

    var nextQuery = mediaToken ? appendOrReplaceMt(queryPart, mediaToken) : queryPart;
    var base = (parentOrigin || "") + "/media/" + artifactId + "/" + target;
    return base + (nextQuery ? "?" + nextQuery : "") + fragment;
  }

  function stripQueryFromUrl(rawUrl) {
    if (typeof rawUrl !== "string") {
      return "";
    }
    var trimmed = rawUrl.trim();
    if (!trimmed) {
      return "";
    }
    var hashIdx = trimmed.indexOf("#");
    var beforeHash = hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
    var queryIdx = beforeHash.indexOf("?");
    return queryIdx === -1 ? beforeHash : beforeHash.slice(0, queryIdx);
  }

  function toCanonicalMediaSrc(rawSrc, artifactId, mediaId) {
    var aid = artifactId || meta.artifactId || "";
    var mid = mediaId || "";
    var stripped = stripQueryFromUrl(rawSrc);
    if (stripped) {
      if (parentOrigin && stripped.indexOf(parentOrigin + "/media/") === 0) {
        return stripped.slice(parentOrigin.length);
      }
      if (stripped.indexOf("/media/") === 0) {
        return stripped;
      }
      if (aid && MEDIA_TARGET_RE.test(stripped)) {
        return "/media/" + aid + "/" + stripped;
      }
    }
    if (aid && mid) {
      return "/media/" + aid + "/" + mid;
    }
    return stripped;
  }

  function normalizeMediaItem(m) {
    if (!m || typeof m !== "object") {
      return null;
    }
    var mediaId = typeof m.media_id === "string" ? m.media_id.trim() : "";
    var artifactId =
      typeof m.artifact_id === "string" && m.artifact_id.trim()
        ? m.artifact_id.trim()
        : meta.artifactId;
    var rawSrc = typeof m.src === "string" ? m.src : "";
    var tokenlessSrc = toCanonicalMediaSrc(rawSrc, artifactId, mediaId);
    if (!mediaId && !tokenlessSrc) {
      return null;
    }
    return {
      media_id: mediaId,
      artifact_id: artifactId,
      filename: typeof m.filename === "string" ? m.filename : "",
      mime_type: typeof m.mime_type === "string" ? m.mime_type : "",
      size_bytes: typeof m.size_bytes === "number" && isFinite(m.size_bytes) ? m.size_bytes : 0,
      sha256: typeof m.sha256 === "string" ? m.sha256 : "",
      src: tokenlessSrc,
      url: tokenlessSrc ? resolveMediaUrl(tokenlessSrc) : "",
      width: typeof m.width === "number" && isFinite(m.width) ? m.width : null,
      height: typeof m.height === "number" && isFinite(m.height) ? m.height : null,
      duration_ms:
        typeof m.duration_ms === "number" && isFinite(m.duration_ms) ? m.duration_ms : null,
      created_at_ms:
        typeof m.created_at_ms === "number" && isFinite(m.created_at_ms) ? m.created_at_ms : 0,
    };
  }

  function normalizeMediaList(list) {
    var out = [];
    if (!Array.isArray(list)) {
      return out;
    }
    var i;
    for (i = 0; i < list.length; i += 1) {
      var item = normalizeMediaItem(list[i]);
      if (item) {
        out.push(item);
      }
    }
    return out;
  }

  function applyMediaToken(tok, expiresAt) {
    if (typeof tok !== "string") {
      return false;
    }
    var expNum = typeof expiresAt === "number" && isFinite(expiresAt) ? expiresAt : 0;
    if (expNum > 0 && mediaTokenExpiresAt > 0 && expNum < mediaTokenExpiresAt) {
      return false;
    }
    mediaToken = tok;
    if (expNum > 0) {
      mediaTokenExpiresAt = expNum;
    }
    // Re-normalize currentMedia URLs without mutating existing playing <video> DOM nodes.
    currentMedia = normalizeMediaList(currentMedia);
    return true;
  }

  currentMedia = normalizeMediaList(Array.isArray(bootstrap.media) ? bootstrap.media : []);

  function isEditableElement(el) {
    if (!el || typeof el !== "object") {
      return false;
    }
    if (el.disabled === true || el.readOnly === true) {
      return false;
    }
    var tag = typeof el.tagName === "string" ? el.tagName.toUpperCase() : "";
    if (tag === "TEXTAREA" || tag === "SELECT") {
      return true;
    }
    if (tag === "INPUT") {
      var rawType = "";
      if (typeof el.getAttribute === "function" && el.getAttribute("type") !== null) {
        rawType = String(el.getAttribute("type") || "");
      } else if (typeof el.type === "string") {
        rawType = el.type;
      }
      var inputType = rawType.trim().toLowerCase() || "text";
      return !Object.prototype.hasOwnProperty.call(NON_EDITABLE_INPUT_TYPES, inputType);
    }
    if (el.isContentEditable === true) {
      return true;
    }
    if (typeof el.getAttribute === "function") {
      var ceAttr = el.getAttribute("contenteditable");
      if (ceAttr !== null && ceAttr !== undefined) {
        var ceVal = String(ceAttr).trim().toLowerCase();
        if (ceVal === "" || ceVal === "true" || ceVal === "plaintext-only") {
          return true;
        }
      }
    }
    return false;
  }

  function documentHasFocus() {
    if (document && typeof document.hasFocus === "function") {
      try {
        return Boolean(document.hasFocus());
      } catch (_err) {
        return windowFocused;
      }
    }
    return windowFocused;
  }

  function computeEditing() {
    if (!document) {
      return false;
    }
    return Boolean(documentHasFocus() && isEditableElement(document.activeElement));
  }

  function isMediaElement(el) {
    if (!el || typeof el.tagName !== "string") {
      return false;
    }
    var tag = el.tagName.toUpperCase();
    return tag === "VIDEO" || tag === "AUDIO";
  }

  function pruneDetachedMedia() {
    var removed = false;
    var toRemove = [];
    activeMediaEls.forEach(function (el) {
      if (!el || el.isConnected === false) {
        toRemove.push(el);
      }
    });
    var i;
    for (i = 0; i < toRemove.length; i += 1) {
      activeMediaEls.delete(toRemove[i]);
      removed = true;
    }
    if (activeMediaEls.size === 0) {
      stopMediaObserver();
    }
    return removed;
  }

  function computeActivitySnapshot() {
    pruneDetachedMedia();
    var editing = computeEditing();
    var playingMedia = activeMediaEls.size > 0;
    var lastInteractionAgeMs =
      lastInteractionAt > 0 ? Math.max(0, Date.now() - lastInteractionAt) : null;
    return {
      editing: editing,
      playingMedia: playingMedia,
      lastInteractionAgeMs: lastInteractionAgeMs,
    };
  }

  function emitActivityNow() {
    if (disposed) {
      return;
    }
    if (activityThrottleTimer !== null) {
      clearTimeout(activityThrottleTimer);
      activityThrottleTimer = null;
    }
    activityTrailingPending = false;
    var snap = computeActivitySnapshot();
    lastReportedEditing = snap.editing;
    lastReportedPlaying = snap.playingMedia;
    lastActivityEmitAt = Date.now();
    postToHost("bridge.activity", snap);
  }

  function checkActivityTransitions() {
    if (disposed) {
      return;
    }
    pruneDetachedMedia();
    var editing = computeEditing();
    var playingMedia = activeMediaEls.size > 0;
    if (editing !== lastReportedEditing || playingMedia !== lastReportedPlaying) {
      emitActivityNow();
    }
  }

  function ensureMediaObserver() {
    if (activeMediaEls.size === 0) {
      stopMediaObserver();
      return;
    }
    if (mediaObserver || disposed) {
      return;
    }
    if (typeof MutationObserver !== "function" || !document || !document.documentElement) {
      return;
    }
    mediaObserver = new MutationObserver(function () {
      var pruned = pruneDetachedMedia();
      if (pruned) {
        checkActivityTransitions();
      }
    });
    mediaObserver.observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
  }

  function recordInteraction() {
    if (disposed) {
      return;
    }
    var now = Date.now();
    lastInteractionAt = now;
    var elapsed = now - lastActivityEmitAt;
    if (lastActivityEmitAt === 0 || elapsed >= ACTIVITY_THROTTLE_MS) {
      emitActivityNow();
    } else if (activityThrottleTimer === null) {
      activityTrailingPending = true;
      activityThrottleTimer = setTimeout(function () {
        activityThrottleTimer = null;
        if (activityTrailingPending && !disposed) {
          emitActivityNow();
        }
      }, ACTIVITY_THROTTLE_MS - elapsed);
    } else {
      activityTrailingPending = true;
    }
  }

  function handleMediaPlaybackStart(event) {
    var target = event && event.target;
    if (!isMediaElement(target) || target.isConnected === false) {
      return;
    }
    activeMediaEls.add(target);
    ensureMediaObserver();
    checkActivityTransitions();
  }

  function handleMediaPlaybackStop(event) {
    var target = event && event.target;
    if (!isMediaElement(target)) {
      return;
    }
    activeMediaEls.delete(target);
    if (activeMediaEls.size === 0) {
      stopMediaObserver();
    }
    checkActivityTransitions();
  }

  if (document && typeof document.addEventListener === "function") {
    document.addEventListener("focusin", checkActivityTransitions, true);
    document.addEventListener(
      "focusout",
      function () {
        if (focusoutTimer !== null) {
          clearTimeout(focusoutTimer);
        }
        focusoutTimer = setTimeout(function () {
          focusoutTimer = null;
          checkActivityTransitions();
        }, 0);
      },
      true
    );
    document.addEventListener("play", handleMediaPlaybackStart, true);
    document.addEventListener("playing", handleMediaPlaybackStart, true);
    document.addEventListener("pause", handleMediaPlaybackStop, true);
    document.addEventListener("ended", handleMediaPlaybackStop, true);
    document.addEventListener("emptied", handleMediaPlaybackStop, true);
    document.addEventListener("error", handleMediaPlaybackStop, true);
    document.addEventListener("pointerdown", recordInteraction, true);
    document.addEventListener("keydown", recordInteraction, true);
    document.addEventListener("input", recordInteraction, true);
    document.addEventListener("touchstart", recordInteraction, true);
    document.addEventListener("wheel", recordInteraction, true);
  }

  window.addEventListener("focus", function () {
    windowFocused = true;
    checkActivityTransitions();
  });
  window.addEventListener("blur", function () {
    windowFocused = false;
    checkActivityTransitions();
  });

  function normalizeLightboxItem(raw) {
    if (!raw || typeof raw !== "object") {
      return null;
    }
    var src = typeof raw.src === "string" ? raw.src.trim() : "";
    if (!src) {
      return null;
    }
    var type = raw.type === "video" ? "video" : "image";
    var item = {
      type: type,
      src: resolveMediaUrl(src),
    };
    if (typeof raw.alt === "string" && raw.alt) {
      item.alt = raw.alt.slice(0, 512);
    }
    if (typeof raw.caption === "string" && raw.caption) {
      item.caption = raw.caption.slice(0, 1024);
    }
    if (type === "video" && typeof raw.poster === "string" && raw.poster.trim()) {
      item.poster = resolveMediaUrl(raw.poster.trim());
    }
    return item;
  }

  function openLightboxInternal(opts) {
    if (disposed || !opts || typeof opts !== "object") {
      return false;
    }
    var rawItems = Array.isArray(opts.items) ? opts.items : [];
    var items = [];
    var i;
    for (i = 0; i < rawItems.length; i += 1) {
      var normalized = normalizeLightboxItem(rawItems[i]);
      if (normalized) {
        items.push(normalized);
      }
    }
    if (!items.length) {
      return false;
    }
    var idx = Number(opts.index || 0);
    if (!isFinite(idx) || idx < 0) {
      idx = 0;
    }
    if (idx >= items.length) {
      idx = items.length - 1;
    }
    idx = Math.floor(idx);

    function payloadFits(candidateItems, candidateIdx) {
      var serialized = JSON.stringify({
        channel: CHANNEL,
        nonce: frameNonce,
        type: "bridge.open_lightbox",
        items: candidateItems,
        index: candidateIdx,
      });
      return utf8ByteLength(serialized) < LIGHTBOX_MAX_PAYLOAD_BYTES;
    }

    var sendItems = items;
    var sendIndex = idx;
    if (!payloadFits(sendItems, sendIndex)) {
      var activeItem = items[idx];
      if (!payloadFits([activeItem], 0)) {
        return false;
      }
      sendItems = [activeItem];
      sendIndex = 0;
    }

    postToHost("bridge.open_lightbox", {
      items: sendItems,
      index: sendIndex,
    });
    return true;
  }

  function closestMatching(el, selector) {
    if (!el) {
      return null;
    }
    if (typeof el.closest === "function") {
      return el.closest(selector);
    }
    var cur = el;
    while (cur && cur.nodeType === 1) {
      if (typeof cur.matches === "function" && cur.matches(selector)) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function hasInteractiveSelfAttrs(el) {
    if (!el || !el.getAttribute) {
      return false;
    }
    var role = String(el.getAttribute("role") || "").trim().toLowerCase();
    if (role === "button") {
      return true;
    }
    if (el.hasAttribute && el.hasAttribute("onclick")) {
      return true;
    }
    if (el.hasAttribute && el.hasAttribute("tabindex")) {
      var ti = String(el.getAttribute("tabindex") || "").trim();
      if (ti !== "-1") {
        return true;
      }
    }
    return false;
  }

  var INTERACTIVE_LIGHTBOX_SKIP_SELECTOR =
    '[onclick], [role="button"], [tabindex]:not([tabindex="-1"]), a[href], a, button, summary, label, input, select, textarea';

  function isEligibleLightboxImg(img) {
    if (!img || String(img.tagName || "").toUpperCase() !== "IMG") {
      return false;
    }
    if (img.hasAttribute && img.hasAttribute("data-no-lightbox")) {
      return false;
    }
    if (closestMatching(img, "[data-no-lightbox]")) {
      return false;
    }
    var hasOptIn = Boolean(img.hasAttribute && img.hasAttribute("data-lightbox"));
    if (
      !hasOptIn &&
      (hasInteractiveSelfAttrs(img) || closestMatching(img, INTERACTIVE_LIGHTBOX_SKIP_SELECTOR))
    ) {
      return false;
    }
    var src = img.currentSrc || (img.getAttribute ? img.getAttribute("src") : "") || img.src || "";
    return Boolean(typeof src === "string" && src.trim());
  }

  function imgToLightboxItem(img) {
    var src = img.currentSrc || (img.getAttribute ? img.getAttribute("src") : "") || img.src || "";
    var alt = img.getAttribute ? String(img.getAttribute("alt") || "") : String(img.alt || "");
    var caption = img.getAttribute ? String(img.getAttribute("data-caption") || alt || "") : alt;
    return {
      type: "image",
      src: String(src).trim(),
      alt: alt,
      caption: caption,
    };
  }

  if (document && typeof document.addEventListener === "function") {
    document.addEventListener(
      "click",
      function (event) {
        if (!event || event.defaultPrevented || disposed) {
          return;
        }
        var target = event.target;
        if (!isEligibleLightboxImg(target)) {
          return;
        }
        var groupName =
          target.getAttribute && target.getAttribute("data-lightbox-group")
            ? String(target.getAttribute("data-lightbox-group"))
            : "";
        var items = [];
        var activeIndex = 0;
        if (groupName && typeof document.querySelectorAll === "function") {
          var groupNodes = document.querySelectorAll("img[data-lightbox-group]");
          var i;
          for (i = 0; i < groupNodes.length; i += 1) {
            var node = groupNodes[i];
            if (
              node.getAttribute &&
              node.getAttribute("data-lightbox-group") === groupName &&
              isEligibleLightboxImg(node)
            ) {
              if (node === target) {
                activeIndex = items.length;
              }
              items.push(imgToLightboxItem(node));
            }
          }
        }
        if (!items.length) {
          items.push(imgToLightboxItem(target));
          activeIndex = 0;
        }
        openLightboxInternal({ items: items, index: activeIndex });
      },
      false
    );
  }

  var api = {
    getState: function getState() {
      return deepClone(currentState);
    },

    saveState: function saveState(patchOrState, opts) {
      var options = opts && typeof opts === "object" ? opts : {};
      var merge = options.merge !== false;
      var body = patchOrState && typeof patchOrState === "object" ? deepClone(patchOrState) : {};
      var run = saveChain.then(function () {
        if (conflictAborted) {
          return Promise.reject(
            conflictError || new Error("State conflict detected; reload required before saving.")
          );
        }
        var prevState = deepClone(currentState);
        var sentRevision = stateRevision;
        if (merge) {
          currentState = applyLocalMerge(currentState, body);
        } else {
          currentState = deepClone(body);
        }
        return requestHost("bridge.save_state", {
          merge: merge,
          data: body,
          expectedRevision: sentRevision,
        }).then(
          function (res) {
            var rev =
              res && typeof res.stateRevision === "number" && isFinite(res.stateRevision)
                ? res.stateRevision
                : stateRevision;
            if (rev > stateRevision) {
              stateRevision = rev;
            }
            return { stateRevision: stateRevision };
          },
          function (err) {
            if (stateRevision === sentRevision) {
              currentState = prevState;
            }
            if (isConflictError(err)) {
              conflictAborted = true;
              conflictError = err;
            }
            throw err;
          }
        );
      });
      saveChain = run.catch(function () {});
      return run;
    },

    submit: function submit(action, payload, opts) {
      var options = opts && typeof opts === "object" ? opts : {};
      var allowConcurrent = Boolean(options.allowConcurrent);
      var now = Date.now();
      if (!allowConcurrent && (submitInFlight || now - lastSubmitAtMs < 350)) {
        return Promise.reject(new Error("Submission already in progress"));
      }
      var explicitState =
        options.state && typeof options.state === "object" ? deepClone(options.state) : null;
      var submitPayload = payload && typeof payload === "object" ? deepClone(payload) : {};
      var actionStr = String(action || "submit");
      submitInFlight = true;
      lastSubmitAtMs = now;

      // Chain onto saveChain so all queued saves flush and stateRevision is fresh.
      var run = saveChain
        .then(function () {
          if (conflictAborted) {
            return Promise.reject(
              conflictError ||
                new Error("State conflict detected; reload required before submitting.")
            );
          }
          var nextState = explicitState !== null ? explicitState : deepClone(currentState);
          return requestHost(
            "bridge.submit",
            {
              action: actionStr,
              payload: submitPayload,
              state: nextState,
              expectedRevision: stateRevision,
            },
            300000
          ).catch(function (err) {
            if (isConflictError(err)) {
              conflictAborted = true;
              conflictError = err;
            }
            throw err;
          });
        })
        .finally(function () {
          submitInFlight = false;
        });
      saveChain = run.catch(function () {});
      return run;
    },

    notify: function notify(message, level) {
      postToHost("bridge.notify", {
        message: String(message || ""),
        level: String(level || "info"),
      });
    },

    setDirty: function setDirty(flag) {
      postToHost("bridge.dirty", { dirty: Boolean(flag) });
    },

    onHostMessage: function onHostMessage(handler) {
      return subscribe(hostMessageHandlers, handler);
    },

    onStateChanged: function onStateChanged(handler) {
      return subscribe(stateChangedHandlers, handler);
    },

    getMedia: function getMedia() {
      return deepClone(currentMedia);
    },

    onMediaChanged: function onMediaChanged(handler) {
      return subscribe(mediaChangedHandlers, handler);
    },

    onBeforeReload: function onBeforeReload(handler) {
      return subscribe(beforeReloadHandlers, handler);
    },

    ready: function ready() {
      emitReady();
    },

    getMeta: function getMeta() {
      return Object.assign({}, meta);
    },

    mediaUrl: function mediaUrl(idOrPath) {
      return resolveMediaUrl(idOrPath);
    },

    refreshMediaToken: function refreshMediaToken() {
      return requestHost("media.refresh_token", {});
    },

    openLightbox: function openLightbox(opts) {
      return openLightboxInternal(opts);
    },
  };

  Object.freeze(api);
  Object.defineProperty(window, "ArtifactBridge", {
    value: api,
    writable: false,
    configurable: false,
    enumerable: true,
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", emitReady, { once: true });
  } else {
    emitReady();
  }
})();
