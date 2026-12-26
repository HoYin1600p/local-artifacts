/* local-artifacts ArtifactBridge SDK v1.2.0 (runs inside sandboxed srcdoc iframe) */
(function () {
  "use strict";

  var CHANNEL = "local-artifacts:v1";
  var MEDIA_TARGET_RE = /^med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mov|mp3|wav|ogg))?$/i;

  var internals = window.__laBridgeInternals;
  if (internals) {
    try {
      delete window.__laBridgeInternals;
    } catch (_errDel) {
      // Ignore if environment forbids deleting the temporary namespace.
    }
  }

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

  var meta = Object.freeze({
    artifactId: String(rawMeta.artifactId || ""),
    version: Number(rawMeta.version || 1),
    title: String(rawMeta.title || ""),
    pushMode: String(rawMeta.pushMode || "explicit_submit"),
    debounceMs: Number(rawMeta.debounceMs || 2000),
    stateSchemaVersion: Number(rawMeta.stateSchemaVersion || 1),
    sdkVersion: String(rawMeta.sdkVersion || "1.2.0"),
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
  var activeSubmits = 0;
  var postedSubmitCount = 0;
  var dirtySeq = 0;
  var lastSubmitAtMs = 0;
  var conflictAborted = false;
  var conflictError = null;
  var reqCounter = 0;
  var pending = new Map();
  var saveChain = Promise.resolve();
  var pendingWriteCount = 0;
  var pendingWritePromises = [];
  var pendingSubmitPostPromises = [];
  function trackWrite(promise, behindSubmit) {
    pendingWriteCount += 1;
    var entry = { promise: promise, behindSubmit: Boolean(behindSubmit) };
    pendingWritePromises.push(entry);
    function done() {
      pendingWriteCount = Math.max(0, pendingWriteCount - 1);
      var idx = pendingWritePromises.indexOf(entry);
      if (idx !== -1) pendingWritePromises.splice(idx, 1);
    }
    promise.then(done, done);
    return promise;
  }
  function waitForPendingWrites() {
    if (postedSubmitCount > 0) return null;
    var waitList = [];
    for (var i = 0; i < pendingWritePromises.length; i += 1) {
      var entry = pendingWritePromises[i];
      if (!entry.behindSubmit || activeSubmits === 0) waitList.push(entry.promise);
    }
    if (waitList.length > 0) return Promise.all(waitList);
    if (pendingSubmitPostPromises.length > 0) return pendingSubmitPostPromises[0];
    return null;
  }

  var hostMessageHandlers = new Set();
  var stateChangedHandlers = new Set();
  var mediaChangedHandlers = new Set();
  var beforeReloadHandlers = new Set();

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

  function isDisposed() {
    return disposed;
  }

  var activityTracker =
    internals && typeof internals.createActivityTracker === "function"
      ? internals.createActivityTracker({
          document: document,
          window: window,
          isDisposed: isDisposed,
          postToHost: postToHost,
        })
      : {
          computeSnapshot: function () {
            return { editing: false, playingMedia: false, lastInteractionAgeMs: null };
          },
          consumeNavigationActivation: function () { return false; },
          syncReported: function () {},
          dispose: function () {},
        };

  function rejectAllPending(reason) {
    if (disposed) {
      return;
    }
    disposed = true;
    activityTracker.dispose();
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
      var absParts = pathPart.slice(parentOrigin.length).split("/");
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

  var mediaNormalizeCtx = {
    artifactId: meta.artifactId,
    parentOrigin: parentOrigin,
    resolveMediaUrl: resolveMediaUrl,
  };

  function normalizeMediaList(list) {
    if (internals && typeof internals.normalizeMediaList === "function") {
      return internals.normalizeMediaList(list, mediaNormalizeCtx);
    }
    return Array.isArray(list) ? deepClone(list) : [];
  }

  var currentMedia = normalizeMediaList(Array.isArray(bootstrap.media) ? bootstrap.media : []);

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

  var lightboxHelper =
    internals && typeof internals.createLightboxHelper === "function"
      ? internals.createLightboxHelper({
          document: document,
          channel: CHANNEL,
          frameNonce: frameNonce,
          isDisposed: isDisposed,
          resolveMediaUrl: resolveMediaUrl,
          postToHost: postToHost,
        })
      : {
          openLightbox: function () {
            return false;
          },
        };
  function sendNotify(message, level) {
    postToHost("bridge.notify", { message: String(message || ""), level: String(level || "info") });
  }
  var navHelper = internals && typeof internals.createNavigationHelper === "function"
    ? internals.createNavigationHelper({ document: document, parentOrigin: parentOrigin, artifactId: meta.artifactId, isDisposed: isDisposed, consumeNavigationActivation: activityTracker.consumeNavigationActivation, waitForPendingWrites: waitForPendingWrites, requestHost: requestHost, notify: sendNotify })
    : { openArtifact: function () { return Promise.reject(new Error("Navigation unavailable")); } };

  function handleHostResponse(data) {
    var entry = pending.get(data.reqId);
    if (!entry) {
      return;
    }
    pending.delete(data.reqId);
    clearTimeout(entry.timer);
    if (!data.ok) {
      var err = new Error(String(data.error || "Host rejected request"));
      if (data.code) {
        err.code = String(data.code);
      }
      entry.reject(err);
      return;
    }
    var hasRespRev = typeof data.stateRevision === "number" && isFinite(data.stateRevision);
    var isCurrentOrNewer = !hasRespRev || data.stateRevision >= stateRevision;
    if (hasRespRev && data.stateRevision > stateRevision) {
      stateRevision = data.stateRevision;
    }
    if (isCurrentOrNewer && data.state && typeof data.state === "object") {
      currentState = deepClone(data.state);
    }
    entry.resolve(data.result || { stateRevision: stateRevision });
  }

  function handleStateUpdated(data) {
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
  }

  function handleMediaUpdated(data) {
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
  }

  function handleQueryActivity(data) {
    var snap = activityTracker.computeSnapshot();
    activityTracker.syncReported(snap);
    postToHost("bridge.activity_reply", {
      reqId: typeof data.reqId === "string" ? data.reqId : "",
      editing: snap.editing,
      playingMedia: snap.playingMedia,
      lastInteractionAgeMs: snap.lastInteractionAgeMs,
    });
  }

  function handleBeforeReload(data) {
    var outcomes = invokeHandlers(beforeReloadHandlers, {
      newVersion: Number(data.newVersion || meta.version),
    });
    Promise.allSettled(outcomes).then(function () {
      postToHost("bridge.before_reload_ack", { reqId: data.reqId || "" });
    });
  }

  function handleMediaToken(data) {
    if (data.ok === true && typeof data.mediaToken === "string") {
      applyMediaToken(data.mediaToken, data.expiresAt);
    }
    var tokenEntry = data.reqId ? pending.get(data.reqId) : null;
    if (!tokenEntry) {
      return;
    }
    pending.delete(data.reqId);
    clearTimeout(tokenEntry.timer);
    if (data.ok === true) {
      tokenEntry.resolve(mediaToken);
    } else {
      tokenEntry.reject(new Error(String(data.error || "Failed to refresh media token")));
    }
  }

  var HOST_MESSAGE_DISPATCH = {
    "host.response": handleHostResponse,
    "host.state_updated": handleStateUpdated,
    "host.media_updated": handleMediaUpdated,
    "host.query_activity": handleQueryActivity,
    "host.before_reload": handleBeforeReload,
    "host.media_token": handleMediaToken,
    "host.message": function (data) {
      invokeHandlers(hostMessageHandlers, data.payload !== undefined ? data.payload : data);
    },
    "host.theme": function (data) {
      applyTheme(data.theme);
    },
    "host.dispose": function () {
      rejectAllPending("Frame disposed by host");
    },
  };

  function isValidHostEvent(event) {
    if (disposed || event.source !== window.parent) {
      return false;
    }
    if (!parentOrigin || event.origin !== parentOrigin) {
      return false;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.channel !== CHANNEL) {
      return false;
    }
    return Boolean(hostNonce && data.hostNonce === hostNonce);
  }

  applyTheme(meta.theme);

  window.addEventListener("message", function (event) {
    if (!isValidHostEvent(event)) {
      return;
    }
    var data = event.data;
    var type = String(data.type || "");
    if (Object.prototype.hasOwnProperty.call(HOST_MESSAGE_DISPATCH, type)) {
      HOST_MESSAGE_DISPATCH[type](data);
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

  var api = {
    getState: function getState() {
      return deepClone(currentState);
    },

    saveState: function saveState(patchOrState, opts) {
      var options = opts && typeof opts === "object" ? opts : {};
      var merge = options.merge !== false;
      var body = patchOrState && typeof patchOrState === "object" ? deepClone(patchOrState) : {};
      var queuedDirtySeq = dirtySeq;
      var behindSubmit = activeSubmits > 0;
      var run = saveChain.then(function () {
        if (conflictAborted) {
          return Promise.reject(
            conflictError || new Error("State conflict detected; reload required before saving.")
          );
        }
        var prevState = deepClone(currentState);
        var sentRevision = stateRevision;
        currentState = merge ? applyLocalMerge(currentState, body) : deepClone(body);
        return requestHost("bridge.save_state", {
          merge: merge,
          data: body,
          expectedRevision: sentRevision,
          dirtySeq: queuedDirtySeq,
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
      return trackWrite(run, behindSubmit);
    },

    submit: function submit(action, payload, opts) {
      var options = opts && typeof opts === "object" ? opts : {};
      var allowConcurrent = Boolean(options.allowConcurrent);
      var now = Date.now();
      if (!allowConcurrent && (activeSubmits > 0 || now - lastSubmitAtMs < 350)) {
        return Promise.reject(new Error("Submission already in progress"));
      }
      var explicitState =
        options.state && typeof options.state === "object" ? deepClone(options.state) : null;
      var submitPayload = payload && typeof payload === "object" ? deepClone(payload) : {};
      var actionStr = String(action || "submit");
      var queuedDirtySeq = dirtySeq;
      activeSubmits += 1;
      lastSubmitAtMs = now;
      var markPosted;
      var postedPromise = new Promise(function (resolve) { markPosted = resolve; });
      pendingSubmitPostPromises.push(postedPromise);
      function finishSubmitPost() {
        var idx = pendingSubmitPostPromises.indexOf(postedPromise);
        if (idx !== -1) pendingSubmitPostPromises.splice(idx, 1);
        markPosted();
      }

      // Chain onto saveChain so all queued saves flush and stateRevision is fresh.
      var run = saveChain
        .then(function () {
          try {
            if (conflictAborted) {
              return Promise.reject(
                conflictError ||
                  new Error("State conflict detected; reload required before submitting.")
              );
            }
            var nextState = explicitState !== null ? explicitState : deepClone(currentState);
            var reqP = requestHost(
              "bridge.submit",
              { action: actionStr, payload: submitPayload, state: nextState, expectedRevision: stateRevision, dirtySeq: queuedDirtySeq },
              300000
            );
            postedSubmitCount += 1;
            return reqP
              .catch(function (err) {
                if (isConflictError(err)) {
                  conflictAborted = true;
                  conflictError = err;
                }
                throw err;
              })
              .finally(function () {
                postedSubmitCount = Math.max(0, postedSubmitCount - 1);
              });
          } finally {
            finishSubmitPost();
          }
        })
        .finally(function () {
          activeSubmits = Math.max(0, activeSubmits - 1);
        });
      saveChain = run.catch(function () {});
      return run;
    },

    notify: sendNotify,

    setDirty: function setDirty(flag) {
      var isDirty = Boolean(flag);
      if (isDirty) dirtySeq += 1;
      postToHost("bridge.dirty", { dirty: isDirty, dirtySeq: dirtySeq });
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
      return lightboxHelper.openLightbox(opts);
    },

    openArtifact: function openArtifact(target, opts) {
      return navHelper.openArtifact(target, opts);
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
