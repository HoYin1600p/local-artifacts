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

  function rejectAllPending(reason) {
    if (disposed) {
      return;
    }
    disposed = true;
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
        if (typeof data.stateRevision === "number") {
          stateRevision = data.stateRevision;
        }
        if (data.state && typeof data.state === "object") {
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
      if (data.state && typeof data.state === "object") {
        currentState = deepClone(data.state);
      }
      if (typeof data.stateRevision === "number") {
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
      var nextToken = data.ok && typeof data.mediaToken === "string" ? data.mediaToken : "";
      if (data.ok && typeof data.mediaToken === "string") {
        mediaToken = data.mediaToken;
      }
      var tokenEntry = data.reqId ? pending.get(data.reqId) : null;
      if (tokenEntry) {
        pending.delete(data.reqId);
        clearTimeout(tokenEntry.timer);
        if (data.ok) {
          tokenEntry.resolve(nextToken);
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
            var rev = typeof res.stateRevision === "number" ? res.stateRevision : stateRevision;
            stateRevision = rev;
            return { stateRevision: rev };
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
