/* local-artifacts Built-in Fullscreen Lightbox (classic ES5, zero dependencies) */
(function (global) {
  "use strict";

  var RASTER_DATA_URL_BASE64_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[A-Za-z0-9+/=\s]+$/i;
  var RASTER_DATA_URL_PLAIN_RE = /^data:image\/(?:png|jpeg|jpg|webp|gif),[^\x00-\x1f\x7f<>"']*$/i;
  var SAFE_MEDIA_FILENAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
  var MEDIA_ALLOWED_EXT_RE = /\.(?:png|jpg|jpeg|webp|gif|mp4|webm|mov|mp3|wav|ogg)$/i;
  var MEDIA_ID_ONLY_RE = /^med_[0-9a-f]{16,64}$/i;
  var CONTROL_CHAR_RE = /[\x00-\x1f\x7f]/;
  var BLOCKED_SCHEME_RE = /^(?:javascript:|vbscript:|blob:|\/\/)/i;
  var UNSAFE_RAW_PATH_RE = /\.\.|%2e|%2f|%5c/i;

  function validateDataImageUrl(trimmed, normalizedKind) {
    if (normalizedKind !== "image") {
      return "";
    }
    if (RASTER_DATA_URL_BASE64_RE.test(trimmed) || RASTER_DATA_URL_PLAIN_RE.test(trimmed)) {
      return trimmed;
    }
    return "";
  }

  function parseSameOriginMediaUrl(trimmed, origin) {
    var baseOrigin = "";
    try {
      baseOrigin = new URL(String(origin || "")).origin;
    } catch (_originErr) {
      return null;
    }
    if (!baseOrigin || baseOrigin === "null") {
      return null;
    }

    var parsed;
    try {
      parsed = new URL(trimmed, baseOrigin);
    } catch (_parseErr) {
      return null;
    }
    if (parsed.origin !== baseOrigin) {
      return null;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return parsed;
  }

  function isSafeMediaFilename(safeName) {
    if (!SAFE_MEDIA_FILENAME_RE.test(safeName)) {
      return false;
    }
    return MEDIA_ID_ONLY_RE.test(safeName) || MEDIA_ALLOWED_EXT_RE.test(safeName);
  }

  function validateMediaPathname(parsed, artifactId) {
    var rawPath = parsed.pathname || "";
    if (UNSAFE_RAW_PATH_RE.test(rawPath)) {
      return "";
    }

    var decodedPath = rawPath;
    try {
      decodedPath = decodeURIComponent(rawPath);
    } catch (_decodeErr) {
      return "";
    }
    if (
      decodedPath.indexOf("..") !== -1 ||
      decodedPath.indexOf("\\") !== -1 ||
      CONTROL_CHAR_RE.test(decodedPath)
    ) {
      return "";
    }

    var parts = decodedPath.split("/");
    if (parts.length !== 4 || parts[0] !== "" || parts[1] !== "media") {
      return "";
    }
    if (parts[2] !== artifactId) {
      return "";
    }
    var safeName = parts[3];
    return isSafeMediaFilename(safeName) ? safeName : "";
  }

  function validateLightboxMediaUrl(rawUrl, kind, artifactId, origin) {
    if (typeof rawUrl !== "string") {
      return "";
    }
    var trimmed = rawUrl.trim();
    if (!trimmed || CONTROL_CHAR_RE.test(trimmed) || trimmed.indexOf("\\") !== -1) {
      return "";
    }
    var normalizedKind = kind === "video" ? "video" : "image";
    if (/^data:/i.test(trimmed)) {
      return validateDataImageUrl(trimmed, normalizedKind);
    }
    if (BLOCKED_SCHEME_RE.test(trimmed)) {
      return "";
    }
    if (!artifactId || typeof artifactId !== "string") {
      return "";
    }
    var parsed = parseSameOriginMediaUrl(trimmed, origin);
    if (!parsed) {
      return "";
    }
    var safeName = validateMediaPathname(parsed, artifactId);
    if (!safeName) {
      return "";
    }

    // Host uses its own authenticated cookie or Tailscale session; strip child capability tokens.
    parsed.searchParams.delete("mt");
    var search = parsed.search || "";
    var hash = parsed.hash || "";
    return "/media/" + artifactId + "/" + safeName + search + hash;
  }

  function createLightbox(options) {
    var opts = options && typeof options === "object" ? options : {};
    var doc = opts.document || global.document;
    var win = opts.window || global;
    var artifactId = String(opts.artifactId || "");
    var origin = String(opts.origin || (win && win.location ? win.location.origin : ""));

    var root = doc ? doc.getElementById("la-lightbox") : null;
    var counterEl = doc ? doc.getElementById("la-lightbox-counter") : null;
    var zoomBtn = doc ? doc.getElementById("la-lightbox-zoom") : null;
    var fsBtn = doc ? doc.getElementById("la-lightbox-fullscreen") : null;
    var closeBtn = doc ? doc.getElementById("la-lightbox-close") : null;
    var prevBtn = doc ? doc.getElementById("la-lightbox-prev") : null;
    var nextBtn = doc ? doc.getElementById("la-lightbox-next") : null;
    var imgEl = doc ? doc.getElementById("la-lightbox-img") : null;
    var videoEl = doc ? doc.getElementById("la-lightbox-video") : null;
    var captionEl = doc ? doc.getElementById("la-lightbox-caption") : null;

    var items = [];
    var currentIndex = 0;
    var isOpenFlag = false;
    var zoomed = false;
    var prevFocus = null;
    var savedScrollX = 0;
    var savedScrollY = 0;
    var destroyed = false;

    var supportsFullscreen = Boolean(
      root && (typeof root.requestFullscreen === "function" || typeof root.webkitRequestFullscreen === "function")
    );
    if (fsBtn && !supportsFullscreen) {
      fsBtn.hidden = true;
    }

    function updateZoomUi() {
      if (imgEl) {
        imgEl.className = zoomed ? "la-lightbox-media is-zoomed" : "la-lightbox-media";
      }
      if (zoomBtn) {
        zoomBtn.setAttribute("aria-pressed", zoomed ? "true" : "false");
        zoomBtn.textContent = zoomed ? "Fit" : "Zoom";
      }
    }

    function teardownMedia() {
      if (videoEl) {
        try {
          videoEl.pause();
        } catch (_err1) {
          // Ignore pause errors in detached/fake DOMs
        }
        videoEl.removeAttribute("src");
        videoEl.removeAttribute("poster");
        try {
          videoEl.load();
        } catch (_err2) {
          // Ignore load errors in detached/fake DOMs
        }
        videoEl.hidden = true;
      }
      if (imgEl) {
        imgEl.removeAttribute("src");
        imgEl.alt = "";
        imgEl.hidden = true;
      }
      zoomed = false;
      updateZoomUi();
    }

    function toggleZoom() {
      if (!isOpenFlag || !items.length || items[currentIndex].type !== "image") {
        return;
      }
      zoomed = !zoomed;
      updateZoomUi();
    }

    function renderCurrent() {
      teardownMedia();
      if (!items.length) {
        return;
      }
      if (currentIndex < 0) {
        currentIndex = items.length - 1;
      } else if (currentIndex >= items.length) {
        currentIndex = 0;
      }
      var item = items[currentIndex];
      var multi = items.length > 1;
      if (counterEl) {
        counterEl.textContent = String(currentIndex + 1) + " / " + String(items.length);
      }
      if (prevBtn) {
        prevBtn.hidden = !multi;
      }
      if (nextBtn) {
        nextBtn.hidden = !multi;
      }
      if (zoomBtn) {
        zoomBtn.hidden = item.type !== "image";
      }
      if (item.type === "video" && videoEl) {
        if (item.poster) {
          videoEl.setAttribute("poster", item.poster);
        }
        videoEl.setAttribute("src", item.src);
        videoEl.hidden = false;
      } else if (imgEl) {
        imgEl.alt = item.alt || "";
        imgEl.setAttribute("src", item.src);
        imgEl.hidden = false;
      }
      if (captionEl) {
        if (item.caption) {
          captionEl.textContent = item.caption;
          captionEl.hidden = false;
        } else {
          captionEl.textContent = "";
          captionEl.hidden = true;
        }
      }
    }

    function normalizeItems(rawItems) {
      var out = [];
      if (!Array.isArray(rawItems)) {
        return out;
      }
      var i;
      for (i = 0; i < rawItems.length; i += 1) {
        var entry = rawItems[i];
        if (!entry || typeof entry !== "object") {
          continue;
        }
        var kind = entry.type === "video" ? "video" : "image";
        var safeSrc = validateLightboxMediaUrl(entry.src, kind, artifactId, origin);
        if (!safeSrc) {
          continue;
        }
        var safePoster = "";
        if (kind === "video" && typeof entry.poster === "string" && entry.poster) {
          safePoster = validateLightboxMediaUrl(entry.poster, "image", artifactId, origin);
        }
        out.push({
          type: kind,
          src: safeSrc,
          alt: typeof entry.alt === "string" ? entry.alt.slice(0, 512) : "",
          caption: typeof entry.caption === "string" ? entry.caption.slice(0, 1024) : "",
          poster: safePoster,
        });
      }
      return out;
    }

    function open(payload) {
      if (destroyed || !root || !payload || typeof payload !== "object") {
        return false;
      }
      var normalized = normalizeItems(payload.items);
      if (!normalized.length) {
        return false;
      }
      var requestedIdx = Number(payload.index || 0);
      if (!isFinite(requestedIdx) || requestedIdx < 0) {
        requestedIdx = 0;
      }
      if (requestedIdx >= normalized.length) {
        requestedIdx = normalized.length - 1;
      }

      if (!isOpenFlag) {
        prevFocus = doc.activeElement || null;
        savedScrollX = typeof win.scrollX === "number" ? win.scrollX : 0;
        savedScrollY = typeof win.scrollY === "number" ? win.scrollY : 0;
        if (doc.body && doc.body.classList) {
          doc.body.classList.add("la-lightbox-open");
        }
      }

      items = normalized;
      currentIndex = Math.floor(requestedIdx);
      isOpenFlag = true;
      root.hidden = false;
      renderCurrent();

      if (closeBtn && typeof closeBtn.focus === "function") {
        closeBtn.focus();
      }
      return true;
    }

    function exitFullscreenIfActive() {
      if (!doc) {
        return;
      }
      var fsEl = doc.fullscreenElement || doc.webkitFullscreenElement || null;
      if (fsEl && (fsEl === root || (root && root.contains && root.contains(fsEl)))) {
        try {
          if (typeof doc.exitFullscreen === "function") {
            var p = doc.exitFullscreen();
            if (p && typeof p.catch === "function") {
              p.catch(function () {});
            }
          } else if (typeof doc.webkitExitFullscreen === "function") {
            doc.webkitExitFullscreen();
          }
        } catch (_err) {
          // Ignore exit fullscreen errors
        }
      }
    }

    function close() {
      if (!isOpenFlag && !items.length) {
        return;
      }
      isOpenFlag = false;
      items = [];
      currentIndex = 0;
      exitFullscreenIfActive();
      teardownMedia();
      if (root) {
        root.hidden = true;
      }
      if (doc && doc.body && doc.body.classList) {
        doc.body.classList.remove("la-lightbox-open");
      }
      if (captionEl) {
        captionEl.textContent = "";
        captionEl.hidden = true;
      }
      if (prevFocus && typeof prevFocus.focus === "function") {
        try {
          prevFocus.focus();
        } catch (_focusErr) {
          // Ignore focus restore errors
        }
      }
      prevFocus = null;
      if (win && typeof win.scrollTo === "function") {
        try {
          win.scrollTo(savedScrollX, savedScrollY);
        } catch (_scrollErr) {
          // Ignore scroll restore errors
        }
      }
      if (typeof opts.onClose === "function") {
        opts.onClose();
      }
    }

    function step(delta) {
      if (!isOpenFlag || items.length < 2) {
        return;
      }
      currentIndex = (currentIndex + delta + items.length) % items.length;
      renderCurrent();
    }

    function handleFullscreenClick() {
      if (!root) {
        return;
      }
      var fsEl = doc.fullscreenElement || doc.webkitFullscreenElement || null;
      if (fsEl) {
        exitFullscreenIfActive();
        return;
      }
      try {
        if (typeof root.requestFullscreen === "function") {
          var p = root.requestFullscreen();
          if (p && typeof p.catch === "function") {
            p.catch(function () {});
          }
        } else if (typeof root.webkitRequestFullscreen === "function") {
          root.webkitRequestFullscreen();
        }
      } catch (_err) {
        // CSS viewport overlay remains active as fallback
      }
    }

    function handleKeyDown(ev) {
      if (!isOpenFlag) {
        return;
      }
      var key = ev.key;
      if (key === "Escape") {
        var fsEl = doc.fullscreenElement || doc.webkitFullscreenElement || null;
        if (fsEl) {
          exitFullscreenIfActive();
          return;
        }
        ev.preventDefault();
        close();
        return;
      }
      if (key === "ArrowLeft") {
        ev.preventDefault();
        step(-1);
        return;
      }
      if (key === "ArrowRight") {
        ev.preventDefault();
        step(1);
        return;
      }
      if (key === "z" || key === "Z") {
        ev.preventDefault();
        toggleZoom();
      }
    }

    function handleBackdropClick(ev) {
      if (ev.target === root || (ev.target && ev.target.id === "la-lightbox-viewport")) {
        close();
      }
    }

    function onCloseClick() {
      close();
    }
    function onPrevClick() {
      step(-1);
    }
    function onNextClick() {
      step(1);
    }

    if (closeBtn) {
      closeBtn.addEventListener("click", onCloseClick);
    }
    if (prevBtn) {
      prevBtn.addEventListener("click", onPrevClick);
    }
    if (nextBtn) {
      nextBtn.addEventListener("click", onNextClick);
    }
    if (zoomBtn) {
      zoomBtn.addEventListener("click", toggleZoom);
    }
    if (imgEl) {
      imgEl.addEventListener("click", toggleZoom);
    }
    if (fsBtn && supportsFullscreen) {
      fsBtn.addEventListener("click", handleFullscreenClick);
    }
    if (root) {
      root.addEventListener("click", handleBackdropClick);
    }
    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("keydown", handleKeyDown);
    }

    function destroy() {
      if (destroyed) {
        return;
      }
      destroyed = true;
      close();
      if (closeBtn) {
        closeBtn.removeEventListener("click", onCloseClick);
      }
      if (prevBtn) {
        prevBtn.removeEventListener("click", onPrevClick);
      }
      if (nextBtn) {
        nextBtn.removeEventListener("click", onNextClick);
      }
      if (zoomBtn) {
        zoomBtn.removeEventListener("click", toggleZoom);
      }
      if (imgEl) {
        imgEl.removeEventListener("click", toggleZoom);
      }
      if (fsBtn && supportsFullscreen) {
        fsBtn.removeEventListener("click", handleFullscreenClick);
      }
      if (root) {
        root.removeEventListener("click", handleBackdropClick);
      }
      if (doc && typeof doc.removeEventListener === "function") {
        doc.removeEventListener("keydown", handleKeyDown);
      }
    }

    return {
      open: open,
      close: close,
      destroy: destroy,
      isOpen: function () {
        return isOpenFlag;
      },
      getIndex: function () {
        return currentIndex;
      },
      getCount: function () {
        return items.length;
      },
    };
  }

  global.LALightbox = {
    validateLightboxMediaUrl: validateLightboxMediaUrl,
    create: createLightbox,
  };
})(typeof window !== "undefined" ? window : globalThis);
