/* local-artifacts Host Common Utilities (theme, CSRF API fetch, SSE manager) */
(function () {
  "use strict";

  var CHANNEL = "local-artifacts:v1";
  var MAX_MSG_BYTES = 262144;
  var MAX_MSG_PER_SEC = 20;
  var STALE_HEARTBEAT_MS = 35000;

  var bootEl = document.getElementById("la-host-config");
  var cfg = {};
  if (bootEl) {
    try {
      cfg = JSON.parse(bootEl.textContent || "{}");
    } catch (_err) {
      cfg = {};
    }
  }

  var csrfToken = String(cfg.csrfToken || "");
  var theme = loadSavedTheme();

  function loadSavedTheme() {
    try {
      var saved = window.localStorage.getItem("la-theme");
      if (saved === "light" || saved === "dark") {
        return saved;
      }
    } catch (_err) {
      // Ignore storage errors
    }
    var attr = document.documentElement.getAttribute("data-theme");
    if (attr === "light" || attr === "dark") {
      return attr;
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
      ? "light"
      : "dark";
  }

  function persistThemeCookie(next) {
    try {
      var secure = window.location.protocol === "https:" ? "; Secure" : "";
      document.cookie =
        "la_theme=" + encodeURIComponent(next) + "; path=/; max-age=31536000; SameSite=Lax" + secure;
    } catch (_err) {
      // Ignore cookie errors
    }
  }

  function applyTheme(next) {
    theme = next === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", theme);
    try {
      window.localStorage.setItem("la-theme", theme);
    } catch (_err) {
      // Ignore storage errors
    }
    persistThemeCookie(theme);
    var btn = document.getElementById("theme-toggle");
    if (btn) {
      btn.textContent = theme === "light" ? "Dark" : "Light";
      btn.setAttribute(
        "aria-label",
        theme === "light" ? "Switch to dark theme" : "Switch to light theme"
      );
    }
  }

  function setupThemeButton(onChange) {
    var btn = document.getElementById("theme-toggle");
    if (btn) {
      btn.addEventListener("click", function () {
        applyTheme(theme === "light" ? "dark" : "light");
        if (typeof onChange === "function") {
          onChange(theme);
        }
      });
    }
  }

  function randomHex(bytes) {
    var arr = new Uint8Array(bytes);
    window.crypto.getRandomValues(arr);
    return Array.from(arr, function (b) {
      return b.toString(16).padStart(2, "0");
    }).join("");
  }

  function makeUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "ev_" + randomHex(16);
  }

  function showToast(message, level) {
    var stack = document.getElementById("toast-stack");
    if (!stack) {
      return;
    }
    var el = document.createElement("div");
    el.className =
      "toast" +
      (level === "error"
        ? " toast-err"
        : level === "warn" || level === "warning"
        ? " toast-warn"
        : level === "success"
        ? " toast-ok"
        : "");
    el.setAttribute("role", level === "error" ? "alert" : "status");
    el.textContent = String(message || "");
    stack.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) {
        el.parentNode.removeChild(el);
      }
    }, 4500);
  }

  async function refreshCsrfToken() {
    try {
      var resp = await fetch("/api/v1/browser/csrf/refresh", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-Artifact-CSRF": csrfToken,
        },
        body: "{}",
      });
      if (!resp.ok) {
        return false;
      }
      var data = await resp.json();
      if (data && data.csrf_token) {
        csrfToken = String(data.csrf_token);
        return true;
      }
      return false;
    } catch (_err) {
      return false;
    }
  }

  async function apiFetch(url, opts, retriedCsrf) {
    var options = Object.assign({ credentials: "same-origin" }, opts || {});
    var method = String(options.method || "GET").toUpperCase();
    var headers = Object.assign({}, options.headers || {});
    if (method !== "GET" && method !== "HEAD") {
      headers["X-Artifact-CSRF"] = csrfToken;
      if (options.body !== undefined && !headers["Content-Type"]) {
        headers["Content-Type"] = "application/json";
      }
    }
    options.headers = headers;

    var resp = await fetch(url, options);
    if (resp.status === 403 && !retriedCsrf && method !== "GET") {
      var errBody = null;
      try {
        errBody = await resp.clone().json();
      } catch (_err) {
        errBody = null;
      }
      var code = errBody && errBody.error ? errBody.error.code : "";
      if (code === "FORBIDDEN_CSRF") {
        var refreshed = await refreshCsrfToken();
        if (refreshed) {
          return apiFetch(url, opts, true);
        }
      }
    }
    return resp;
  }

  function badgeClassFor(badge) {
    switch (badge) {
      case "replied":
      case "active":
        return "badge badge-ok";
      case "pending_agent":
      case "waking":
      case "queued":
      case "waiting_for_input":
        return "badge badge-info";
      case "retrying":
      case "delivery_uncertain":
      case "archived":
        return "badge badge-warn";
      case "delivery_failed":
        return "badge badge-err";
      default:
        return "badge";
    }
  }

  /* ------------------------------------------------------------------ */
  /* Resilient SSE manager (pagehide/pageshow + monotonic cursor)       */
  /* ------------------------------------------------------------------ */
  function createSseManager(urlBase, handlers) {
    var source = null;
    var lastCursor = Number(handlers.initialCursor || 0);
    var lastHeartbeatAt = Date.now();
    var staleHeartbeatMs =
      typeof handlers.staleHeartbeatMs === "number" && handlers.staleHeartbeatMs > 0
        ? handlers.staleHeartbeatMs
        : STALE_HEARTBEAT_MS;
    var watchdogTimer = null;
    var closed = false;
    var paused = false;
    var hasOpenedOnce = false;
    var catchUpFiredForReconnect = false;

    function clearSource() {
      if (source) {
        try {
          source.close();
        } catch (_err) {
          // Ignore close errors
        }
        source = null;
      }
    }

    function setCursor(c, opts) {
      if (typeof c !== "number" || c < 0) {
        return;
      }
      if ((opts && opts.reset) || c > lastCursor) {
        lastCursor = c;
      }
    }

    function recordSeq(data) {
      if (data && typeof data.change_seq === "number" && data.change_seq > lastCursor) {
        lastCursor = data.change_seq;
      }
    }

    function bindEvent(eventName, cb) {
      source.addEventListener(eventName, function (ev) {
        var parsed = {};
        try {
          parsed = ev.data ? JSON.parse(ev.data) : {};
        } catch (_err) {
          parsed = {};
        }
        recordSeq(parsed);
        if (typeof cb === "function") {
          cb(parsed);
        }
      });
    }

    function connect() {
      if (closed || paused) {
        return;
      }
      clearSource();
      var sep = urlBase.indexOf("?") === -1 ? "?" : "&";
      var url = urlBase + sep + "after=" + encodeURIComponent(String(lastCursor));
      lastHeartbeatAt = Date.now();
      source = new EventSource(url, { withCredentials: true });

      bindEvent("heartbeat", function () {
        lastHeartbeatAt = Date.now();
        if (typeof handlers.onHeartbeat === "function") {
          handlers.onHeartbeat(lastCursor);
        }
      });
      bindEvent("stream.reset", function (data) {
        if (typeof data.stream_cursor === "number") {
          setCursor(data.stream_cursor, { reset: true });
        }
        if (typeof handlers.onReset === "function") {
          handlers.onReset(data);
        }
      });
      bindEvent("bridge.presence", function (data) {
        if (typeof handlers.onPresence === "function") {
          handlers.onPresence(data);
        }
      });
      [
        "artifact.published",
        "artifact.updated",
        "artifact.replied",
        "artifact.status_changed",
        "artifact.archived",
        "artifact.deleted",
        "artifact.state_changed",
        "artifact.media_changed",
        "delivery.status",
      ].forEach(function (evName) {
        bindEvent(evName, function (data) {
          if (typeof handlers.onChange === "function") {
            handlers.onChange(evName, data);
          }
        });
      });

      source.onopen = function () {
        var isNativeReconnect = hasOpenedOnce && !catchUpFiredForReconnect;
        hasOpenedOnce = true;
        catchUpFiredForReconnect = false;
        lastHeartbeatAt = Date.now();
        if (typeof handlers.onOpen === "function") {
          handlers.onOpen();
        }
        if (isNativeReconnect && typeof handlers.onCatchUp === "function") {
          handlers.onCatchUp(lastCursor);
        }
      };

      source.onerror = function () {
        catchUpFiredForReconnect = false;
        if (typeof handlers.onError === "function") {
          handlers.onError();
        }
      };
    }

    function reconnectFresh() {
      if (closed) {
        return;
      }
      paused = false;
      catchUpFiredForReconnect = true;
      if (typeof handlers.onCatchUp === "function") {
        handlers.onCatchUp(lastCursor);
      }
      connect();
    }

    function startWatchdog() {
      if (watchdogTimer) {
        clearInterval(watchdogTimer);
      }
      watchdogTimer = setInterval(function () {
        if (closed || paused || document.visibilityState === "hidden") {
          return;
        }
        if (Date.now() - lastHeartbeatAt > staleHeartbeatMs) {
          lastHeartbeatAt = Date.now();
          reconnectFresh();
        }
      }, 5000);
    }

    function needsReconnect() {
      if (paused || !source) {
        return true;
      }
      if (source.readyState === EventSource.CLOSED) {
        return true;
      }
      if (hasOpenedOnce && source.readyState === EventSource.CONNECTING) {
        return true;
      }
      return Date.now() - lastHeartbeatAt > staleHeartbeatMs;
    }

    function onVisibilityChange() {
      if (closed) {
        return;
      }
      if (document.visibilityState === "visible" && needsReconnect()) {
        reconnectFresh();
      }
    }

    function onPageHide() {
      paused = true;
      clearSource();
    }

    function onPageShow() {
      if (closed) {
        return;
      }
      if (needsReconnect()) {
        reconnectFresh();
      }
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);

    connect();
    startWatchdog();

    return {
      getCursor: function () {
        return lastCursor;
      },
      setCursor: setCursor,
      reconnect: reconnectFresh,
      close: function () {
        closed = true;
        clearSource();
        if (watchdogTimer) {
          clearInterval(watchdogTimer);
          watchdogTimer = null;
        }
        document.removeEventListener("visibilitychange", onVisibilityChange);
        window.removeEventListener("pagehide", onPageHide);
        window.removeEventListener("pageshow", onPageShow);
      },
    };
  }

  applyTheme(theme);

  window.LocalArtifactsHost = {
    CHANNEL: CHANNEL,
    MAX_MSG_BYTES: MAX_MSG_BYTES,
    MAX_MSG_PER_SEC: MAX_MSG_PER_SEC,
    cfg: cfg,
    getTheme: function () {
      return theme;
    },
    applyTheme: applyTheme,
    setupThemeButton: setupThemeButton,
    makeUuid: makeUuid,
    showToast: showToast,
    apiFetch: apiFetch,
    badgeClassFor: badgeClassFor,
    createSseManager: createSseManager,
  };
})();
