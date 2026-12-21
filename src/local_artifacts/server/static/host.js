/* local-artifacts Host Controller JS (Hub + Artifact Viewer) */
(function () {
  "use strict";

  var CHANNEL = "local-artifacts:v1";
  var MAX_MSG_BYTES = 262144;
  var MAX_MSG_PER_SEC = 20;
  var STALE_HEARTBEAT_MS = 35000;

  var bootEl = document.getElementById("la-host-config");
  if (!bootEl) {
    return;
  }
  var cfg = {};
  try {
    cfg = JSON.parse(bootEl.textContent || "{}");
  } catch (_err) {
    cfg = {};
  }

  var csrfToken = String(cfg.csrfToken || "");
  var publicOrigin = String(cfg.publicOrigin || window.location.origin);
  var mode = String(cfg.mode || "hub");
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
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
      ? "light"
      : "dark";
  }

  function applyTheme(next) {
    theme = next === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", theme);
    try {
      window.localStorage.setItem("la-theme", theme);
    } catch (_err) {
      // Ignore storage errors
    }
    var btn = document.getElementById("theme-toggle");
    if (btn) {
      btn.textContent = theme === "light" ? "Dark" : "Light";
    }
  }

  applyTheme(theme);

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
    el.textContent = String(message || "");
    stack.appendChild(el);
    setTimeout(function () {
      if (el.parentNode) {
        el.parentNode.removeChild(el);
      }
    }, 4500);
  }

  async function refreshCsrfToken() {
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

  /* ------------------------------------------------------------------ */
  /* Resilient SSE manager (iOS Safari visibility/pageshow + heartbeat) */
  /* ------------------------------------------------------------------ */
  function createSseManager(urlBase, handlers) {
    var source = null;
    var lastCursor = Number(handlers.initialCursor || 0);
    var lastHeartbeatAt = Date.now();
    var watchdogTimer = null;
    var closed = false;
    var reconnectTimer = null;

    function clearSource() {
      if (source) {
        try {
          source.close();
        } catch (_err) {
          // Ignore close errors
        }
        source = null;
      }
      if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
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
      if (closed) {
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
          lastCursor = data.stream_cursor;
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
        "delivery.status",
      ].forEach(function (evName) {
        bindEvent(evName, function (data) {
          if (typeof handlers.onChange === "function") {
            handlers.onChange(evName, data);
          }
        });
      });

      source.onopen = function () {
        lastHeartbeatAt = Date.now();
        if (typeof handlers.onOpen === "function") {
          handlers.onOpen();
        }
      };

      source.onerror = function () {
        if (typeof handlers.onError === "function") {
          handlers.onError();
        }
      };
    }

    function reconnectFresh() {
      if (closed) {
        return;
      }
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
        if (closed || document.visibilityState === "hidden") {
          return;
        }
        if (Date.now() - lastHeartbeatAt > STALE_HEARTBEAT_MS) {
          lastHeartbeatAt = Date.now();
          reconnectFresh();
        }
      }, 5000);
    }

    function onVisibilityChange() {
      if (document.visibilityState === "visible") {
        if (!source || source.readyState === EventSource.CLOSED || Date.now() - lastHeartbeatAt > STALE_HEARTBEAT_MS) {
          reconnectFresh();
        }
      }
    }

    function onPageShow(event) {
      if (event.persisted) {
        reconnectFresh();
      }
    }

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pageshow", onPageShow);

    connect();
    startWatchdog();

    return {
      getCursor: function () {
        return lastCursor;
      },
      setCursor: function (c) {
        if (typeof c === "number" && c >= 0) {
          lastCursor = c;
        }
      },
      reconnect: reconnectFresh,
      close: function () {
        closed = true;
        clearSource();
        if (watchdogTimer) {
          clearInterval(watchdogTimer);
          watchdogTimer = null;
        }
        document.removeEventListener("visibilitychange", onVisibilityChange);
        window.removeEventListener("pageshow", onPageShow);
      },
    };
  }

  /* ------------------------------------------------------------------ */
  /* HUB PAGE                                                           */
  /* ------------------------------------------------------------------ */
  if (mode === "hub") {
    setupThemeButton();
    var grid = document.getElementById("artifact-grid");
    var searchInput = document.getElementById("hub-search");
    var statusFilter = document.getElementById("hub-filter");
    var connBadge = document.getElementById("hub-conn");
    var allItems = [];

    function renderList() {
      if (!grid) {
        return;
      }
      var query = (searchInput ? searchInput.value : "").trim().toLowerCase();
      var filter = statusFilter ? statusFilter.value : "active";
      var filtered = allItems.filter(function (item) {
        if (filter === "active" && item.lifecycle_status === "archived") {
          return false;
        }
        if (filter === "archived" && item.lifecycle_status !== "archived") {
          return false;
        }
        if (query) {
          var hay = (item.title + " " + (item.description || "") + " " + item.harness).toLowerCase();
          return hay.indexOf(query) !== -1;
        }
        return true;
      });

      grid.innerHTML = "";
      if (!filtered.length) {
        var empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = query ? "No artifacts match your search." : "No artifacts published yet.";
        grid.appendChild(empty);
        return;
      }

      filtered.forEach(function (item) {
        var card = document.createElement("a");
        card.className = "artifact-card";
        card.href = "/a/" + encodeURIComponent(item.artifact_id);

        var head = document.createElement("div");
        head.className = "artifact-card-head";

        var title = document.createElement("h2");
        title.className = "artifact-card-title";
        title.textContent = item.title;

        var badge = document.createElement("span");
        badge.className = badgeClassFor(item.display_badge);
        badge.textContent = item.display_badge;

        head.appendChild(title);
        head.appendChild(badge);
        card.appendChild(head);

        if (item.description) {
          var desc = document.createElement("p");
          desc.className = "artifact-card-desc";
          desc.textContent = item.description;
          card.appendChild(desc);
        }

        var meta = document.createElement("div");
        meta.className = "artifact-card-meta";
        meta.textContent =
          "v" +
          item.version +
          " · " +
          item.harness +
          " · " +
          item.push_mode +
          (item.bridge_online ? " · bridge online" : " · bridge offline");
        card.appendChild(meta);

        grid.appendChild(card);
      });
    }

    async function loadArtifacts() {
      var resp = await apiFetch("/api/v1/browser/artifacts?limit=100", { method: "GET" });
      if (!resp.ok) {
        if (resp.status === 401) {
          window.location.href = "/login";
          return;
        }
        return;
      }
      var data = await resp.json();
      allItems = Array.isArray(data.items) ? data.items : [];
      if (typeof data.stream_cursor === "number" && sse) {
        sse.setCursor(data.stream_cursor);
      }
      renderList();
    }

    if (searchInput) {
      searchInput.addEventListener("input", renderList);
    }
    if (statusFilter) {
      statusFilter.addEventListener("change", renderList);
    }

    var sse = createSseManager("/api/v1/browser/stream", {
      initialCursor: Number(cfg.streamCursor || 0),
      onOpen: function () {
        if (connBadge) {
          connBadge.className = "badge badge-ok";
          connBadge.textContent = "Live";
        }
      },
      onHeartbeat: function () {
        if (connBadge) {
          connBadge.className = "badge badge-ok";
          connBadge.textContent = "Live";
        }
      },
      onError: function () {
        if (connBadge) {
          connBadge.className = "badge badge-warn";
          connBadge.textContent = "Reconnecting";
        }
      },
      onReset: function () {
        loadArtifacts();
      },
      onCatchUp: function () {
        loadArtifacts();
      },
      onChange: function () {
        loadArtifacts();
      },
      onPresence: function () {
        if (connBadge) {
          connBadge.className = "badge badge-ok";
          connBadge.textContent = "Live";
        }
        loadArtifacts();
      },
    });

    loadArtifacts();
    return;
  }

  /* ------------------------------------------------------------------ */
  /* ARTIFACT VIEWER PAGE                                               */
  /* ------------------------------------------------------------------ */
  var artifactId = String(cfg.artifactId || "");
  var iframe = document.getElementById("artifact-frame");
  var titleEl = document.getElementById("artifact-title");
  var statusBadgeEl = document.getElementById("artifact-status");
  var lifeBadgeEl = document.getElementById("artifact-lifecycle");
  var pushModeBadgeEl = document.getElementById("push-mode-badge");
  var bridgeBadgeEl = document.getElementById("bridge-badge");
  var versionBadgeEl = document.getElementById("version-badge");
  var replyBanner = document.getElementById("reply-banner");
  var replyText = document.getElementById("reply-text");
  var updateBanner = document.getElementById("update-banner");
  var updateText = document.getElementById("update-text");
  var reloadBtn = document.getElementById("btn-reload-update");
  var conflictBanner = document.getElementById("conflict-banner");
  var conflictReloadBtn = document.getElementById("btn-conflict-reload");
  var confirmBanner = document.getElementById("confirm-banner");
  var confirmText = document.getElementById("confirm-text");
  var confirmSendBtn = document.getElementById("btn-confirm-send");
  var confirmCancelBtn = document.getElementById("btn-confirm-cancel");
  var autoConfirmToggle = document.getElementById("auto-confirm-toggle");
  var retryBanner = document.getElementById("retry-banner");
  var retryBtn = document.getElementById("btn-retry-delivery");
  var archiveBtn = document.getElementById("btn-archive");
  var deleteBtn = document.getElementById("btn-delete");
  var connStateEl = document.getElementById("viewer-conn");

  var lifecycleState = "BOOTING"; // BOOTING | READY | CLEAN | DIRTY | SAVING | UPDATE_AVAILABLE | CONFLICT
  var frameNonce = "";
  var hostNonce = "";
  var frameBootstrapped = false;
  var currentVersion = 0;
  var viewingVersion = "latest";
  var latestVersion = 0;
  var currentRevision = 0;
  var pushMode = "explicit_submit";
  var originClientId = "";
  var latestDelivery = null;
  var pendingUpdateVersion = null;
  var pendingSubmit = null;
  var beforeReloadAckResolver = null;
  var lastHostInteractionAt = 0;
  var msgTimestamps = [];

  function setHostState(next) {
    lifecycleState = next;
    if (lifeBadgeEl) {
      lifeBadgeEl.textContent = next;
      lifeBadgeEl.className =
        next === "CONFLICT"
          ? "badge badge-err"
          : next === "UPDATE_AVAILABLE" || next === "DIRTY"
          ? "badge badge-warn"
          : next === "SAVING" || next === "BOOTING"
          ? "badge badge-info"
          : "badge badge-ok";
    }
  }

  function postToFrame(type, payload) {
    if (!iframe || !iframe.contentWindow || !hostNonce) {
      return;
    }
    var msg = Object.assign({}, payload || {}, {
      channel: CHANNEL,
      hostNonce: hostNonce,
      type: type,
    });
    iframe.contentWindow.postMessage(msg, "*");
  }

  function respondToFrame(reqId, ok, fields) {
    postToFrame(
      "host.response",
      Object.assign({ reqId: reqId, ok: Boolean(ok) }, fields || {})
    );
  }

  setupThemeButton(function (nextTheme) {
    postToFrame("host.theme", { theme: nextTheme });
  });

  function updateSummaryChrome(summary, delivery) {
    if (!summary) {
      return;
    }
    if (titleEl) {
      titleEl.textContent = summary.title || artifactId;
      document.title = (summary.title || artifactId) + " — Local Artifacts";
    }
    if (statusBadgeEl) {
      statusBadgeEl.className = badgeClassFor(summary.display_badge);
      statusBadgeEl.textContent = summary.display_badge;
    }
    pushMode = summary.push_mode || "explicit_submit";
    if (pushModeBadgeEl) {
      if (pushMode === "debounced_live") {
        pushModeBadgeEl.className = "badge badge-warn";
        pushModeBadgeEl.textContent = "Live auto-sync (" + (summary.debounce_ms || 2000) + "ms)";
      } else {
        pushModeBadgeEl.className = "badge badge-info";
        pushModeBadgeEl.textContent = "Manual submit";
      }
    }
    if (bridgeBadgeEl) {
      originClientId = String(summary.origin_client_id || "");
      if (summary.bridge_online) {
        bridgeBadgeEl.className = "badge badge-ok";
        bridgeBadgeEl.textContent = "Bridge online";
      } else {
        bridgeBadgeEl.className = "badge";
        bridgeBadgeEl.textContent = "Bridge offline";
      }
    }
    if (versionBadgeEl) {
      versionBadgeEl.textContent = "v" + summary.version;
    }
    latestVersion = Number(summary.version || latestVersion);

    if (summary.last_agent_reply && replyBanner && replyText) {
      replyText.textContent = summary.last_agent_reply;
      replyBanner.hidden = false;
    }
    if (archiveBtn) {
      archiveBtn.textContent = summary.lifecycle_status === "archived" ? "Unarchive" : "Archive";
      archiveBtn.dataset.archived = summary.lifecycle_status === "archived" ? "1" : "0";
    }

    latestDelivery = delivery || null;
    if (retryBanner) {
      if (
        latestDelivery &&
        (latestDelivery.status === "dead_letter" || latestDelivery.status === "uncertain")
      ) {
        retryBanner.hidden = false;
        if (retryBtn) {
          retryBtn.textContent =
            latestDelivery.status === "uncertain"
              ? "Re-send (confirm uncertain)"
              : "Retry delivery";
        }
      } else {
        retryBanner.hidden = true;
      }
    }
  }

  function invalidateFrame(reason) {
    postToFrame("host.dispose", { reason: reason || "reload" });
    if (beforeReloadAckResolver) {
      var resolveAck = beforeReloadAckResolver;
      beforeReloadAckResolver = null;
      resolveAck();
    }
    frameNonce = "";
    hostNonce = "";
    frameBootstrapped = false;
    if (pendingSubmit) {
      pendingSubmit = null;
      if (confirmBanner) {
        confirmBanner.hidden = true;
      }
    }
  }

  function notifyBeforeReload(newVersion) {
    if (!frameBootstrapped || !hostNonce) {
      return Promise.resolve();
    }
    return new Promise(function (resolve) {
      var done = false;
      function finish() {
        if (done) {
          return;
        }
        done = true;
        if (beforeReloadAckResolver === finish) {
          beforeReloadAckResolver = null;
        }
        resolve();
      }
      beforeReloadAckResolver = finish;
      postToFrame("host.before_reload", {
        reqId: makeUuid(),
        newVersion: Number(newVersion || latestVersion || currentVersion),
      });
      setTimeout(finish, 600);
    });
  }

  async function loadArtifactFrame(version) {
    setHostState("BOOTING");
    if (conflictBanner) {
      conflictBanner.hidden = true;
    }
    if (updateBanner) {
      updateBanner.hidden = true;
    }
    var targetVer = pendingUpdateVersion || currentVersion;
    pendingUpdateVersion = null;
    await notifyBeforeReload(targetVer);
    invalidateFrame("loading_new_version");

    var ver = version || "latest";
    viewingVersion = String(ver);
    var resp = await apiFetch(
      "/api/v1/browser/artifacts/" +
        encodeURIComponent(artifactId) +
        "/render?version=" +
        encodeURIComponent(viewingVersion) +
        "&theme=" +
        encodeURIComponent(theme),
      { method: "GET" }
    );
    if (!resp.ok) {
      if (resp.status === 401) {
        window.location.href = "/login";
        return;
      }
      showToast("Failed to load artifact (HTTP " + resp.status + ")", "error");
      return;
    }
    var data = await resp.json();
    frameNonce = String(data.frame_nonce || "");
    hostNonce = String(data.host_nonce || "");
    currentVersion = Number(data.artifact.version || 1);
    currentRevision = Number(data.state_revision || 0);
    updateSummaryChrome(data.artifact, data.latest_delivery);
    if (typeof data.stream_cursor === "number" && viewerSse) {
      viewerSse.setCursor(data.stream_cursor);
    }

    frameBootstrapped = false;
    if (iframe) {
      iframe.setAttribute("sandbox", "allow-scripts allow-forms");
      iframe.setAttribute("referrerpolicy", "no-referrer");
      iframe.srcdoc = String(data.srcdoc || "");
    }
  }

  if (iframe) {
    iframe.addEventListener("load", function () {
      if (!frameBootstrapped) {
        frameBootstrapped = true;
        return;
      }
      // Unexpected second load (e.g., navigation attempt inside iframe): invalidate bridge immediately!
      invalidateFrame("unexpected_iframe_load");
      showToast("Frame reloaded unexpectedly; bridge disconnected for safety.", "warn");
      setHostState("UPDATE_AVAILABLE");
      if (updateBanner && updateText) {
        updateText.textContent = "Frame navigated unexpectedly — reload artifact safely.";
        updateBanner.hidden = false;
      }
    });
  }

  function isUserActivelyEditing() {
    var active = document.activeElement;
    if (active === iframe) {
      return true;
    }
    if (
      active &&
      (active.tagName === "INPUT" || active.tagName === "TEXTAREA" || active.tagName === "SELECT")
    ) {
      return true;
    }
    return Date.now() - lastHostInteractionAt < 1500;
  }

  function handleVersionUpdate(newVersion) {
    pendingUpdateVersion = Number(newVersion || latestVersion);
    if (
      lifecycleState === "CLEAN" &&
      viewingVersion === "latest" &&
      !isUserActivelyEditing() &&
      !pendingSubmit
    ) {
      showToast("Reloading updated version v" + pendingUpdateVersion + "...", "info");
      loadArtifactFrame("latest");
      return;
    }
    setHostState("UPDATE_AVAILABLE");
    if (updateBanner && updateText) {
      updateText.textContent = "Update available (v" + pendingUpdateVersion + ") — Reload when ready.";
      updateBanner.hidden = false;
    }
  }

  async function executeSaveState(reqId, msg) {
    setHostState("SAVING");
    var isMerge = msg.merge !== false;
    var endpoint =
      "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/state";
    var body = isMerge
      ? {
          expected_revision: Number(msg.expectedRevision ?? currentRevision),
          artifact_version: currentVersion,
          mutation_id: makeUuid(),
          patch: msg.data && typeof msg.data === "object" ? msg.data : {},
        }
      : {
          expected_revision: Number(msg.expectedRevision ?? currentRevision),
          artifact_version: currentVersion,
          mutation_id: makeUuid(),
          state: msg.data && typeof msg.data === "object" ? msg.data : {},
        };

    var resp = await apiFetch(endpoint, {
      method: isMerge ? "PATCH" : "PUT",
      body: JSON.stringify(body),
    });
    var data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }

    if (resp.status === 409) {
      setHostState("CONFLICT");
      if (conflictBanner) {
        conflictBanner.hidden = false;
      }
      respondToFrame(reqId, false, {
        code: (data && data.error && data.error.code) || "STATE_CONFLICT",
        error: (data && data.error && data.error.message) || "State conflict",
      });
      return;
    }

    if (!resp.ok) {
      setHostState("DIRTY");
      respondToFrame(reqId, false, {
        code: (data && data.error && data.error.code) || "SAVE_FAILED",
        error: (data && data.error && data.error.message) || "Failed to save state",
      });
      return;
    }

    currentRevision = Number(data.state_revision ?? currentRevision + 1);
    setHostState("CLEAN");
    var authoritativeState =
      data.state && typeof data.state === "object"
        ? data.state
        : data.draft_state && typeof data.draft_state === "object"
        ? data.draft_state
        : undefined;
    respondToFrame(reqId, true, {
      stateRevision: currentRevision,
      state: authoritativeState,
      result: { stateRevision: currentRevision },
    });
  }

  async function executeSubmitEvent(reqId, msg) {
    setHostState("SAVING");
    var body = {
      event_type: pushMode === "debounced_live" ? "live_state_change" : "user_submit",
      action: String(msg.action || "submit"),
      payload: msg.payload && typeof msg.payload === "object" ? msg.payload : {},
      state: msg.state && typeof msg.state === "object" ? msg.state : {},
      expected_revision: Number(msg.expectedRevision ?? currentRevision),
      artifact_version: currentVersion,
      client_event_id: makeUuid(),
    };
    var resp = await apiFetch(
      "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/events",
      {
        method: "POST",
        body: JSON.stringify(body),
      }
    );
    var data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    if (resp.status === 409) {
      setHostState("CONFLICT");
      if (conflictBanner) {
        conflictBanner.hidden = false;
      }
      respondToFrame(reqId, false, {
        code: (data && data.error && data.error.code) || "STATE_CONFLICT",
        error: (data && data.error && data.error.message) || "Conflict submitting event",
      });
      return;
    }
    if (!resp.ok) {
      setHostState("DIRTY");
      respondToFrame(reqId, false, {
        code: (data && data.error && data.error.code) || "SUBMIT_FAILED",
        error: (data && data.error && data.error.message) || "Submission failed",
      });
      showToast((data && data.error && data.error.message) || "Submission failed", "error");
      return;
    }

    currentRevision = Number(data.state_revision ?? currentRevision + 1);
    setHostState("CLEAN");
    showToast("Sent to agent.", "success");
    respondToFrame(reqId, true, {
      stateRevision: currentRevision,
      state: msg.state && typeof msg.state === "object" ? msg.state : undefined,
      result: {
        eventId: data.event_id,
        deliveryId: data.delivery_id,
        stateRevision: currentRevision,
        workflowStatus: data.workflow_status,
      },
    });
    refreshMetadata();
  }

  function requestSubmitConfirmation(reqId, msg) {
    var autoConfirm = Boolean(autoConfirmToggle && autoConfirmToggle.checked);
    if (pushMode === "debounced_live" || autoConfirm) {
      executeSubmitEvent(reqId, msg);
      return;
    }
    if (pendingSubmit) {
      respondToFrame(reqId, false, {
        code: "CONFIRM_PENDING",
        error: "Another submission is awaiting host confirmation",
      });
      return;
    }
    pendingSubmit = { reqId: reqId, msg: msg };
    if (confirmBanner && confirmText) {
      confirmText.textContent =
        "Confirm send to agent (action: " + String(msg.action || "submit") + ")?";
      confirmBanner.hidden = false;
    }
  }

  if (confirmSendBtn) {
    confirmSendBtn.addEventListener("click", function () {
      if (!pendingSubmit) {
        return;
      }
      var cur = pendingSubmit;
      pendingSubmit = null;
      if (confirmBanner) {
        confirmBanner.hidden = true;
      }
      executeSubmitEvent(cur.reqId, cur.msg);
    });
  }

  if (confirmCancelBtn) {
    confirmCancelBtn.addEventListener("click", function () {
      if (!pendingSubmit) {
        return;
      }
      var cur = pendingSubmit;
      pendingSubmit = null;
      if (confirmBanner) {
        confirmBanner.hidden = true;
      }
      respondToFrame(cur.reqId, false, {
        code: "USER_CANCELLED",
        error: "Submission cancelled by user in host confirmation bar",
      });
    });
  }

  if (reloadBtn) {
    reloadBtn.addEventListener("click", function () {
      loadArtifactFrame("latest");
    });
  }

  if (conflictReloadBtn) {
    conflictReloadBtn.addEventListener("click", function () {
      loadArtifactFrame(viewingVersion);
    });
  }

  if (retryBtn) {
    retryBtn.addEventListener("click", async function () {
      if (!latestDelivery || !latestDelivery.delivery_id) {
        return;
      }
      var confirmUncertain = latestDelivery.status === "uncertain";
      var resp = await apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/retry-delivery",
        {
          method: "POST",
          body: JSON.stringify({
            delivery_id: latestDelivery.delivery_id,
            confirm_uncertain: confirmUncertain,
          }),
        }
      );
      if (resp.ok) {
        showToast("Delivery re-queued.", "success");
        refreshMetadata();
      } else {
        showToast("Retry failed (HTTP " + resp.status + ")", "error");
      }
    });
  }

  if (archiveBtn) {
    archiveBtn.addEventListener("click", async function () {
      var currentlyArchived = archiveBtn.dataset.archived === "1";
      var resp = await apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/archive",
        {
          method: "POST",
          body: JSON.stringify({ archived: !currentlyArchived }),
        }
      );
      if (resp.ok) {
        showToast(currentlyArchived ? "Artifact unarchived." : "Artifact archived.", "info");
        refreshMetadata();
      }
    });
  }

  if (deleteBtn) {
    deleteBtn.addEventListener("click", async function () {
      if (!window.confirm("Delete this artifact permanently?")) {
        return;
      }
      var resp = await apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId),
        { method: "DELETE" }
      );
      if (resp.ok) {
        window.location.href = "/";
      } else {
        showToast("Delete failed (HTTP " + resp.status + ")", "error");
      }
    });
  }

  document.addEventListener("pointerdown", function () {
    lastHostInteractionAt = Date.now();
  });

  // Strict postMessage receiver with source, origin === "null", nonce, size, and rate checks
  window.addEventListener("message", function (event) {
    if (!iframe || event.source !== iframe.contentWindow) {
      return;
    }
    if (event.origin !== "null") {
      return;
    }
    var data = event.data;
    if (!data || typeof data !== "object" || data.channel !== CHANNEL) {
      return;
    }
    if (!frameNonce || data.nonce !== frameNonce) {
      return;
    }

    var now = Date.now();
    msgTimestamps = msgTimestamps.filter(function (ts) {
      return now - ts < 1000;
    });
    if (msgTimestamps.length >= MAX_MSG_PER_SEC) {
      if (data.reqId) {
        respondToFrame(data.reqId, false, {
          code: "RATE_LIMITED",
          error: "Too many postMessage calls per second",
        });
      }
      return;
    }
    msgTimestamps.push(now);

    var encodedSize = 0;
    try {
      encodedSize = new TextEncoder().encode(JSON.stringify(data)).length;
    } catch (_err) {
      return;
    }
    if (encodedSize > MAX_MSG_BYTES) {
      if (data.reqId) {
        respondToFrame(data.reqId, false, {
          code: "PAYLOAD_TOO_LARGE",
          error: "Message exceeds 256 KiB limit",
        });
      }
      return;
    }

    var type = String(data.type || "");
    if (type === "bridge.ready") {
      setHostState("READY");
      setHostState("CLEAN");
      postToFrame("host.theme", { theme: theme });
      return;
    }
    if (type === "bridge.dirty") {
      if (lifecycleState !== "CONFLICT" && lifecycleState !== "UPDATE_AVAILABLE") {
        setHostState(data.dirty ? "DIRTY" : "CLEAN");
      }
      return;
    }
    if (type === "bridge.notify") {
      showToast(data.message, data.level);
      return;
    }
    if (type === "bridge.save_state") {
      executeSaveState(data.reqId, data);
      return;
    }
    if (type === "bridge.submit") {
      requestSubmitConfirmation(data.reqId, data);
      return;
    }
    if (type === "bridge.before_reload_ack") {
      if (beforeReloadAckResolver) {
        var finishAck = beforeReloadAckResolver;
        beforeReloadAckResolver = null;
        finishAck();
      }
      return;
    }
  });

  async function refreshMetadata() {
    var resp = await apiFetch(
      "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/meta",
      { method: "GET" }
    );
    if (!resp.ok) {
      return;
    }
    var data = await resp.json();
    updateSummaryChrome(data.artifact, data.latest_delivery);
    if (
      data.artifact &&
      Number(data.artifact.version) > currentVersion &&
      currentVersion > 0
    ) {
      handleVersionUpdate(data.artifact.version);
    }
  }

  async function refreshStateFromServer() {
    var resp = await apiFetch(
      "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/state",
      { method: "GET" }
    );
    if (!resp.ok) {
      return;
    }
    var data = await resp.json();
    var rev = Number(data.state_revision ?? currentRevision);
    var st =
      data.state && typeof data.state === "object"
        ? data.state
        : data.draft_state && typeof data.draft_state === "object"
        ? data.draft_state
        : null;
    if (st && rev >= currentRevision) {
      currentRevision = rev;
      postToFrame("host.state_updated", {
        state: st,
        stateRevision: currentRevision,
        source: "remote",
      });
    }
  }

  var viewerSse = createSseManager(
    "/api/v1/browser/stream?artifact_id=" + encodeURIComponent(artifactId),
    {
      initialCursor: Number(cfg.streamCursor || 0),
      onOpen: function () {
        if (connStateEl) {
          connStateEl.className = "badge badge-ok";
          connStateEl.textContent = "Live";
        }
      },
      onHeartbeat: function () {
        if (connStateEl) {
          connStateEl.className = "badge badge-ok";
          connStateEl.textContent = "Live";
        }
      },
      onError: function () {
        if (connStateEl) {
          connStateEl.className = "badge badge-warn";
          connStateEl.textContent = "Reconnecting";
        }
      },
      onReset: function () {
        refreshMetadata();
        refreshStateFromServer();
      },
      onCatchUp: function () {
        refreshMetadata();
      },
      onPresence: function (data) {
        if (connStateEl) {
          connStateEl.className = "badge badge-ok";
          connStateEl.textContent = "Live";
        }
        if (!bridgeBadgeEl || !data) {
          return;
        }
        var isOnline = null;
        if (originClientId && Array.isArray(data.connected_clients)) {
          isOnline = data.connected_clients.indexOf(originClientId) !== -1;
        } else if (originClientId && data.client_id) {
          if (data.client_id !== originClientId) {
            return;
          }
          isOnline = Boolean(data.online);
        } else if (typeof data.online === "boolean") {
          isOnline = data.online;
        }
        if (isOnline !== null) {
          bridgeBadgeEl.className = isOnline ? "badge badge-ok" : "badge";
          bridgeBadgeEl.textContent = isOnline ? "Bridge online" : "Bridge offline";
        }
      },
      onChange: function (evName, data) {
        var payload = (data && data.payload) || {};
        if (evName === "artifact.replied") {
          var replyMsg = payload.message || "";
          if (replyMsg && replyBanner && replyText) {
            replyText.textContent = replyMsg;
            replyBanner.hidden = false;
          }
          // Deliver agent replies over host.message without replacing srcdoc!
          postToFrame("host.message", {
            payload: {
              type: "agent_reply",
              message: replyMsg,
              status: payload.status || payload.workflow_status || "replied",
              hostData: payload.host_data !== undefined ? payload.host_data : null,
            },
          });
          refreshMetadata();
          return;
        }
        if (evName === "artifact.updated") {
          if (payload.reply_message) {
            if (replyBanner && replyText) {
              replyText.textContent = payload.reply_message;
              replyBanner.hidden = false;
            }
            postToFrame("host.message", {
              payload: {
                type: "agent_reply",
                message: payload.reply_message,
                status: payload.status || payload.workflow_status || "replied",
                hostData: payload.host_data !== undefined ? payload.host_data : null,
              },
            });
          }
          if (payload.version && Number(payload.version) > currentVersion) {
            handleVersionUpdate(payload.version);
          } else {
            refreshMetadata();
          }
          return;
        }
        if (evName === "artifact.state_changed") {
          var nextRev = typeof payload.state_revision === "number" ? payload.state_revision : null;
          if (nextRev !== null && nextRev > currentRevision) {
            var inlineState = payload.draft_state || payload.state || null;
            if (inlineState && typeof inlineState === "object") {
              currentRevision = nextRev;
              postToFrame("host.state_updated", {
                state: inlineState,
                stateRevision: currentRevision,
                source: "remote",
              });
            } else {
              refreshStateFromServer();
            }
          }
          return;
        }
        if (evName === "artifact.deleted") {
          showToast("This artifact was deleted.", "warn");
          window.location.href = "/";
          return;
        }
        refreshMetadata();
      },
    }
  );

  loadArtifactFrame("latest");
})();
