/* local-artifacts ArtifactBridge SDK internal helpers (ES5, inlined before artifact-bridge.js) */
(function () {
  "use strict";

  var MEDIA_TARGET_RE = /^med_[0-9a-f]{16,64}(?:\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mov|mp3|wav|ogg))?$/i;
  var ARTIFACT_ID_RE = /^art_[0-9a-f]{16,64}$/;
  var USER_ACTIVATION_WINDOW_MS = 5000;
  var ACTIVITY_THROTTLE_MS = 1000;
  var LIGHTBOX_MAX_PAYLOAD_BYTES = 200 * 1024;
  var NAV_ALLOWED_TARGETS = { "": true, _self: true, _top: true, _parent: true, _blank: true };
  var NON_EDITABLE_INPUT_TYPES = { button: true, submit: true, reset: true, checkbox: true, radio: true, image: true, hidden: true };
  var INTERACTIVE_LIGHTBOX_SKIP_SELECTOR =
    '[onclick], [role="button"], [tabindex]:not([tabindex="-1"]), [data-artifact-id], a[href], a, button, summary, label, input, select, textarea';
  var NESTED_INTERACTIVE_SELECTOR =
    'button, input, select, textarea, label, summary, video[controls], audio[controls], [role="button"], [role="link"], [role="checkbox"], [role="switch"], [contenteditable]';

  function parseArtifactTarget(rawTarget, parentOrigin, allowBareId) {
    if (typeof rawTarget !== "string" || /[\x00-\x1f\x7f]/.test(rawTarget) || rawTarget.indexOf("\\") !== -1) {
      return "";
    }
    var trimmed = rawTarget.trim();
    if (!trimmed || trimmed.indexOf("?") !== -1 || trimmed.indexOf("#") !== -1 || trimmed.indexOf("..") !== -1 || trimmed.indexOf("%") !== -1) {
      return "";
    }
    if (allowBareId && ARTIFACT_ID_RE.test(trimmed)) return trimmed;
    if (trimmed.indexOf("/a/") === 0) {
      var relId = trimmed.slice(3);
      return ARTIFACT_ID_RE.test(relId) ? relId : "";
    }
    if (parentOrigin && /^https?:\/\//i.test(trimmed)) {
      var slashIdx = trimmed.indexOf("/", trimmed.indexOf("://") + 3);
      if (slashIdx === -1 || trimmed.slice(0, slashIdx).toLowerCase() !== parentOrigin.toLowerCase()) return "";
      var pathPart = trimmed.slice(slashIdx);
      if (pathPart.indexOf("/a/") === 0) {
        var absId = pathPart.slice(3);
        return ARTIFACT_ID_RE.test(absId) ? absId : "";
      }
    }
    return "";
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

  function toCanonicalMediaSrc(rawSrc, artifactId, mediaId, parentOrigin) {
    var aid = artifactId || "";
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

  function finiteOrNull(value) {
    return typeof value === "number" && isFinite(value) ? value : null;
  }

  function normalizeMediaItem(m, ctx) {
    if (!m || typeof m !== "object") {
      return null;
    }
    var defaultAid = ctx && ctx.artifactId ? ctx.artifactId : "";
    var parentOrigin = ctx && ctx.parentOrigin ? ctx.parentOrigin : "";
    var resolveMediaUrl = ctx && ctx.resolveMediaUrl;
    var mediaId = typeof m.media_id === "string" ? m.media_id.trim() : "";
    var artifactId =
      typeof m.artifact_id === "string" && m.artifact_id.trim()
        ? m.artifact_id.trim()
        : defaultAid;
    var rawSrc = typeof m.src === "string" ? m.src : "";
    var tokenlessSrc = toCanonicalMediaSrc(rawSrc, artifactId, mediaId, parentOrigin);
    if (!mediaId && !tokenlessSrc) {
      return null;
    }
    var resolvedUrl = "";
    if (tokenlessSrc && typeof resolveMediaUrl === "function") {
      resolvedUrl = resolveMediaUrl(tokenlessSrc);
    }
    return {
      media_id: mediaId, artifact_id: artifactId,
      filename: typeof m.filename === "string" ? m.filename : "",
      mime_type: typeof m.mime_type === "string" ? m.mime_type : "",
      size_bytes: typeof m.size_bytes === "number" && isFinite(m.size_bytes) ? m.size_bytes : 0,
      sha256: typeof m.sha256 === "string" ? m.sha256 : "",
      src: tokenlessSrc, url: resolvedUrl,
      width: finiteOrNull(m.width), height: finiteOrNull(m.height), duration_ms: finiteOrNull(m.duration_ms),
      created_at_ms: typeof m.created_at_ms === "number" && isFinite(m.created_at_ms) ? m.created_at_ms : 0,
    };
  }

  function normalizeMediaList(list, ctx) {
    var out = [];
    if (!Array.isArray(list)) {
      return out;
    }
    var i;
    for (i = 0; i < list.length; i += 1) {
      var item = normalizeMediaItem(list[i], ctx);
      if (item) {
        out.push(item);
      }
    }
    return out;
  }

  function isInputEditable(el) {
    var rawType = "";
    if (typeof el.getAttribute === "function" && el.getAttribute("type") !== null) {
      rawType = String(el.getAttribute("type") || "");
    } else if (typeof el.type === "string") {
      rawType = el.type;
    }
    var inputType = rawType.trim().toLowerCase() || "text";
    return !Object.prototype.hasOwnProperty.call(NON_EDITABLE_INPUT_TYPES, inputType);
  }

  function isContentEditableElement(el) {
    if (el.isContentEditable === true) {
      return true;
    }
    if (typeof el.getAttribute !== "function") {
      return false;
    }
    var ceAttr = el.getAttribute("contenteditable");
    if (ceAttr === null || ceAttr === undefined) {
      return false;
    }
    var ceVal = String(ceAttr).trim().toLowerCase();
    return ceVal === "" || ceVal === "true" || ceVal === "plaintext-only";
  }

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
      return isInputEditable(el);
    }
    return isContentEditableElement(el);
  }

  function isMediaElement(el) {
    if (!el || typeof el.tagName !== "string") {
      return false;
    }
    var tag = el.tagName.toUpperCase();
    return tag === "VIDEO" || tag === "AUDIO";
  }

  function isAmbientAutoplayMedia(el) {
    return Boolean(el && el.muted === true && el.loop === true);
  }

  function createActivityTracker(opts) {
    var doc = opts.document;
    var win = opts.window;
    var isDisposed = opts.isDisposed;
    var postToHost = opts.postToHost;

    var activeMediaEls = new Set();
    var mediaObserver = null;
    var lastInteractionAt = 0;
    var lastActivationAt = 0;
    var activationConsumed = false;
    var lastActivityEmitAt = 0;
    var activityThrottleTimer = null;
    var activityTrailingPending = false;
    var focusoutTimer = null;
    var lastReportedEditing = false;
    var lastReportedPlaying = false;
    var windowFocused = true;

    if (doc && typeof doc.hasFocus === "function") {
      try {
        windowFocused = Boolean(doc.hasFocus());
      } catch (_errFocus) {
        windowFocused = true;
      }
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

    function documentHasFocus() {
      if (!windowFocused) {
        return false;
      }
      if (doc && typeof doc.hasFocus === "function") {
        try {
          return Boolean(doc.hasFocus());
        } catch (_err) {
          return true;
        }
      }
      return true;
    }

    function computeEditing() {
      if (!doc) {
        return false;
      }
      return Boolean(documentHasFocus() && isEditableElement(doc.activeElement));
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

    function computeSnapshot() {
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
      if (isDisposed()) {
        return;
      }
      if (activityThrottleTimer !== null) {
        clearTimeout(activityThrottleTimer);
        activityThrottleTimer = null;
      }
      activityTrailingPending = false;
      var snap = computeSnapshot();
      lastReportedEditing = snap.editing;
      lastReportedPlaying = snap.playingMedia;
      lastActivityEmitAt = Date.now();
      postToHost("bridge.activity", snap);
    }

    function checkTransitions() {
      if (isDisposed()) {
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
      if (mediaObserver || isDisposed()) {
        return;
      }
      if (typeof MutationObserver !== "function" || !doc || !doc.documentElement) {
        return;
      }
      mediaObserver = new MutationObserver(function () {
        if (pruneDetachedMedia()) {
          checkTransitions();
        }
      });
      mediaObserver.observe(doc.documentElement, {
        childList: true,
        subtree: true,
      });
    }

    function recordInteraction() {
      if (isDisposed()) {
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
          if (activityTrailingPending && !isDisposed()) {
            emitActivityNow();
          }
        }, ACTIVITY_THROTTLE_MS - elapsed);
      } else {
        activityTrailingPending = true;
      }
    }

    var pointerGestureActive = false, pointerGestureConsumed = false;
    var keyGestureActive = false, keyGestureConsumed = false;
    function clearPointerGesture() { pointerGestureActive = false; pointerGestureConsumed = false; }
    function handlePointerCancel(event) {
      if (event && event.isTrusted === true) clearPointerGesture();
    }
    function recordActivation(event) {
      if (!isDisposed() && event && event.isTrusted === true) { lastActivationAt = Date.now(); activationConsumed = false; }
    }
    function consumeNavigationActivation() {
      if (isDisposed() || activationConsumed) return false;
      var now = Date.now();
      var timerOk = lastActivationAt > 0 && now - lastActivationAt >= 0 && now - lastActivationAt <= USER_ACTIVATION_WINDOW_MS;
      var nativeOk = Boolean(win && win.navigator && win.navigator.userActivation && win.navigator.userActivation.isActive === true);
      if (timerOk || (nativeOk && lastActivationAt === 0)) {
        lastActivationAt = 0; activationConsumed = true;
        if (pointerGestureActive) pointerGestureConsumed = true;
        if (keyGestureActive) keyGestureConsumed = true;
        return true;
      }
      return false;
    }
    function handlePointerDown(event) {
      recordInteraction();
      if (isDisposed() || !event || event.isTrusted !== true) return;
      keyGestureActive = false; keyGestureConsumed = false;
      pointerGestureActive = true; pointerGestureConsumed = false;
      if (event.pointerType !== "touch") recordActivation(event);
    }
    function handlePointerUp(event) {
      recordInteraction();
      if (isDisposed() || !event || event.isTrusted !== true || (pointerGestureActive && pointerGestureConsumed)) return;
      recordActivation(event);
    }
    function handleKeyDown(event) {
      recordInteraction();
      if (isDisposed() || !event || event.isTrusted !== true) return;
      if (event.repeat === true) {
        if (!keyGestureActive) { keyGestureActive = true; keyGestureConsumed = true; }
        return;
      }
      clearPointerGesture();
      keyGestureActive = true; keyGestureConsumed = false;
      recordActivation(event);
    }
    function handleClickActivation(event) {
      if (isDisposed() || !event || event.isTrusted !== true) return;
      if (pointerGestureActive) {
        var wasConsumed = pointerGestureConsumed;
        clearPointerGesture();
        if (!wasConsumed) recordActivation(event);
        return;
      }
      if (keyGestureActive) {
        var keyUsed = keyGestureConsumed;
        keyGestureActive = false; keyGestureConsumed = false;
        if (keyUsed) return;
      }
      recordActivation(event);
    }

    function handleFocusIn() {
      if (doc && typeof doc.hasFocus === "function") {
        try {
          if (doc.hasFocus()) {
            windowFocused = true;
          }
        } catch (_err) {
          windowFocused = true;
        }
      } else {
        windowFocused = true;
      }
      checkTransitions();
    }

    function handleFocusOut() {
      if (focusoutTimer !== null) {
        clearTimeout(focusoutTimer);
      }
      focusoutTimer = setTimeout(function () {
        focusoutTimer = null;
        checkTransitions();
      }, 0);
    }

    function handleMediaPlaybackStart(event) {
      var target = event && event.target;
      if (!isMediaElement(target) || target.isConnected === false || isAmbientAutoplayMedia(target)) {
        return;
      }
      activeMediaEls.add(target);
      ensureMediaObserver();
      checkTransitions();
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
      checkTransitions();
    }

    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("focusin", handleFocusIn, true);
      doc.addEventListener("focusout", handleFocusOut, true);
      doc.addEventListener("play", handleMediaPlaybackStart, true);
      doc.addEventListener("playing", handleMediaPlaybackStart, true);
      doc.addEventListener("pause", handleMediaPlaybackStop, true);
      doc.addEventListener("ended", handleMediaPlaybackStop, true);
      doc.addEventListener("emptied", handleMediaPlaybackStop, true);
      doc.addEventListener("error", handleMediaPlaybackStop, true);
      doc.addEventListener("pointerdown", handlePointerDown, true);
      doc.addEventListener("pointerup", handlePointerUp, true);
      doc.addEventListener("pointercancel", handlePointerCancel, true);
      doc.addEventListener("keydown", handleKeyDown, true);
      doc.addEventListener("click", handleClickActivation, true);
      doc.addEventListener("input", recordInteraction, true);
      doc.addEventListener("touchstart", recordInteraction, true);
      doc.addEventListener("wheel", recordInteraction, true);
    }
    if (win && typeof win.addEventListener === "function") {
      win.addEventListener("focus", function () { windowFocused = true; checkTransitions(); });
      win.addEventListener("blur", function () { windowFocused = false; checkTransitions(); });
    }
    return {
      computeSnapshot: computeSnapshot,
      consumeNavigationActivation: consumeNavigationActivation,
      syncReported: function syncReported(snap) { lastReportedEditing = snap.editing; lastReportedPlaying = snap.playingMedia; },
      dispose: function dispose() {
        lastActivationAt = 0; activationConsumed = false;
        clearPointerGesture(); keyGestureActive = false; keyGestureConsumed = false;
        stopMediaObserver();
        if (activityThrottleTimer !== null) { clearTimeout(activityThrottleTimer); activityThrottleTimer = null; }
        if (focusoutTimer !== null) { clearTimeout(focusoutTimer); focusoutTimer = null; }
        activityTrailingPending = false;
      },
    };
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

  function closestMatching(el, selector) {
    var cur = el ? (el.nodeType === 3 ? el.parentNode : el) : null;
    if (!cur) return null;
    if (typeof cur.closest === "function") return cur.closest(selector);
    while (cur && cur.nodeType === 1) {
      if (typeof cur.matches === "function" && cur.matches(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  function isExplicitLightboxImg(el) {
    return Boolean(el && String(el.tagName || "").toUpperCase() === "IMG" && el.hasAttribute && el.hasAttribute("data-lightbox") && !el.hasAttribute("data-no-lightbox") && !closestMatching(el, "[data-no-lightbox]"));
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
      return String(el.getAttribute("tabindex") || "").trim() !== "-1";
    }
    return false;
  }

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

  function createLightboxHelper(opts) {
    var doc = opts.document;
    var channel = opts.channel;
    var frameNonce = opts.frameNonce;
    var isDisposed = opts.isDisposed;
    var resolveMediaUrl = opts.resolveMediaUrl;
    var postToHost = opts.postToHost;

    function normalizeLightboxItem(raw) {
      if (!raw || typeof raw !== "object") {
        return null;
      }
      var src = typeof raw.src === "string" ? raw.src.trim() : "";
      if (!src) {
        return null;
      }
      var type = raw.type === "video" ? "video" : "image";
      var item = { type: type, src: resolveMediaUrl(src) };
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

    function payloadFits(candidateItems, candidateIdx) {
      var serialized = JSON.stringify({
        channel: channel,
        nonce: frameNonce,
        type: "bridge.open_lightbox",
        items: candidateItems,
        index: candidateIdx,
      });
      return utf8ByteLength(serialized) < LIGHTBOX_MAX_PAYLOAD_BYTES;
    }

    function openLightbox(lbOpts) {
      if (isDisposed() || !lbOpts || typeof lbOpts !== "object") {
        return false;
      }
      var rawItems = Array.isArray(lbOpts.items) ? lbOpts.items : [];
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
      var idx = Number(lbOpts.index || 0);
      if (!isFinite(idx) || idx < 0) {
        idx = 0;
      }
      if (idx >= items.length) {
        idx = items.length - 1;
      }
      idx = Math.floor(idx);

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
      postToHost("bridge.open_lightbox", { items: sendItems, index: sendIndex });
      return true;
    }

    function handleClick(event) {
      if (!event || event.defaultPrevented || isDisposed()) {
        return;
      }
      var target = event.target;
      if (!isEligibleLightboxImg(target)) return;
      if (typeof event.preventDefault === "function" && target.hasAttribute && target.hasAttribute("data-lightbox") && closestMatching(target, "a, [data-artifact-id]")) {
        event.preventDefault();
      }
      var groupName =
        target.getAttribute && target.getAttribute("data-lightbox-group")
          ? String(target.getAttribute("data-lightbox-group"))
          : "";
      var items = [];
      var activeIndex = 0;
      if (groupName && typeof doc.querySelectorAll === "function") {
        var groupNodes = doc.querySelectorAll("img[data-lightbox-group]");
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
      openLightbox({ items: items, index: activeIndex });
    }

    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("click", handleClick, false);
    }

    return {
      openLightbox: openLightbox,
    };
  }

  function makeBridgeError(code, message) {
    var err = new Error(message);
    err.code = code;
    return err;
  }

  function hasInteractiveBetween(el, trigger) {
    var cur = el;
    while (cur && cur !== trigger && cur.nodeType === 1) {
      if (typeof cur.matches === "function" && cur.matches(NESTED_INTERACTIVE_SELECTOR)) return true;
      cur = cur.parentNode;
    }
    return false;
  }

  function resolveTriggerNavigation(trigger, parentOrigin) {
    var hasAttr = typeof trigger.hasAttribute === "function";
    var getAttr = typeof trigger.getAttribute === "function";
    var isAnchor = String(trigger.tagName || "").toUpperCase() === "A";
    var rawTarget = getAttr ? String(trigger.getAttribute("target") || "").trim().toLowerCase() : "";
    if (isAnchor && ((hasAttr && trigger.hasAttribute("download")) || !Object.prototype.hasOwnProperty.call(NAV_ALLOWED_TARGETS, rawTarget))) {
      return null;
    }
    var newTab = Boolean((hasAttr && trigger.hasAttribute("data-artifact-new-tab")) || rawTarget === "_blank");
    if (hasAttr && trigger.hasAttribute("data-artifact-id")) {
      var cleanId = getAttr ? String(trigger.getAttribute("data-artifact-id") || "").trim() : "";
      return ARTIFACT_ID_RE.test(cleanId) ? { artifactId: cleanId, newTab: newTab } : null;
    }
    if (!isAnchor || !getAttr) return null;
    var parsedId = parseArtifactTarget(trigger.getAttribute("href"), parentOrigin, false);
    return parsedId ? { artifactId: parsedId, newTab: newTab } : null;
  }

  function createNavigationHelper(opts) {
    var doc = opts.document;
    var parentOrigin = opts.parentOrigin || "";
    var currentArtifactId = opts.artifactId || "";
    var isDisposed = opts.isDisposed;
    var consumeNavigationActivation = opts.consumeNavigationActivation;
    var waitForPendingWrites = opts.waitForPendingWrites;
    var requestHost = opts.requestHost;
    var notifyFn = opts.notify;

    function openArtifact(target, navOpts) {
      if (isDisposed()) return Promise.reject(makeBridgeError("BRIDGE_DISPOSED", "ArtifactBridge disposed"));
      var targetId = parseArtifactTarget(target, parentOrigin, true);
      if (!targetId) return Promise.reject(makeBridgeError("INVALID_ARTIFACT_ID", "Invalid artifact target"));
      if (!consumeNavigationActivation()) return Promise.reject(makeBridgeError("USER_ACTIVATION_REQUIRED", "User activation required"));
      var newTab = Boolean(navOpts && navOpts.newTab);
      function drainAndSend(remaining, shouldDrain) {
        if (isDisposed()) return Promise.reject(makeBridgeError("BRIDGE_DISPOSED", "ArtifactBridge disposed"));
        var pending = shouldDrain && typeof waitForPendingWrites === "function" ? waitForPendingWrites() : null;
        if (pending) {
          if (remaining <= 0) return Promise.reject(makeBridgeError("WRITE_DRAIN_LIMIT", "Pending writes did not settle before navigation"));
          return pending.then(
            function () { return drainAndSend(remaining - 1, true); },
            function () { return Promise.reject(makeBridgeError("WRITE_FAILED", "Pending write failed before navigation")); }
          );
        }
        return requestHost("bridge.open_artifact", { artifactId: targetId, newTab: newTab }, 60000);
      }
      return drainAndSend(32, !newTab && targetId !== currentArtifactId);
    }

    function handleClick(event) {
      if (!event || event.defaultPrevented || isDisposed() || event.isTrusted !== true) return;
      if ((event.button !== undefined && event.button !== 0) || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      var el = event.target && event.target.nodeType === 3 ? event.target.parentNode : event.target;
      if (!el || closestMatching(el, "[data-no-open-artifact]") || isExplicitLightboxImg(el)) return;
      var trigger = closestMatching(el, "[data-artifact-id], a[href]");
      if (!trigger || hasInteractiveBetween(el, trigger)) return;
      if (trigger.disabled === true || (trigger.getAttribute && trigger.getAttribute("aria-disabled") === "true")) return;
      var nav = resolveTriggerNavigation(trigger, parentOrigin);
      if (!nav) return;
      if (typeof event.preventDefault === "function") event.preventDefault();
      openArtifact(nav.artifactId, { newTab: nav.newTab }).catch(function (err) {
        if (err && err.code === "USER_CANCELLED") return;
        if (typeof notifyFn === "function") {
          notifyFn("Could not open artifact: " + (err && err.message ? err.message : "navigation failed"), "warning");
        }
      });
    }

    if (doc && typeof doc.addEventListener === "function") doc.addEventListener("click", handleClick, false);
    return { openArtifact: openArtifact };
  }

  Object.defineProperty(window, "__laBridgeInternals", {
    value: {
      stripQueryFromUrl: stripQueryFromUrl, toCanonicalMediaSrc: toCanonicalMediaSrc,
      normalizeMediaItem: normalizeMediaItem, normalizeMediaList: normalizeMediaList,
      isEditableElement: isEditableElement, parseArtifactTarget: parseArtifactTarget,
      createActivityTracker: createActivityTracker, createLightboxHelper: createLightboxHelper,
      createNavigationHelper: createNavigationHelper,
    },
    configurable: true, enumerable: false, writable: false,
  });
})();
