/* local-artifacts Artifact Viewer Controller */
(function () {
  "use strict";

  var host = window.LocalArtifactsHost;
  if (!host || host.cfg.mode === "hub") {
    return;
  }

  var CHANNEL = host.CHANNEL;
  var MAX_MSG_BYTES = host.MAX_MSG_BYTES;
  var MAX_MSG_PER_SEC = host.MAX_MSG_PER_SEC;
  var artifactId = String(host.cfg.artifactId || "");

  var iframe = document.getElementById("artifact-frame");
  var titleEl = document.getElementById("artifact-title");
  var statusBadgeEl = document.getElementById("artifact-status");
  var lifeBadgeEl = document.getElementById("artifact-lifecycle");
  var pushModeBadgeEl = document.getElementById("push-mode-badge");
  var bridgeBadgeEl = document.getElementById("bridge-badge");
  var versionBadgeEl = document.getElementById("version-badge");
  var replyBanner = document.getElementById("reply-banner");
  var replyText = document.getElementById("reply-text");
  var dismissReplyBtn = document.getElementById("btn-dismiss-reply");
  var updateBanner = document.getElementById("update-banner");
  var updateText = document.getElementById("update-text");
  var reloadBtn = document.getElementById("btn-reload-update");
  var conflictBanner = document.getElementById("conflict-banner");
  var conflictReloadBtn = document.getElementById("btn-conflict-reload");
  var renderErrorBanner = document.getElementById("render-error-banner");
  var renderErrorText = document.getElementById("render-error-text");
  var renderRetryBtn = document.getElementById("btn-render-retry");
  var confirmBanner = document.getElementById("confirm-banner");
  var confirmText = document.getElementById("confirm-text");
  var confirmSendBtn = document.getElementById("btn-confirm-send");
  var confirmCancelBtn = document.getElementById("btn-confirm-cancel");
  var autoConfirmToggle = document.getElementById("auto-confirm-toggle");
  var retryBanner = document.getElementById("retry-banner");
  var retryBtn = document.getElementById("btn-retry-delivery");
  var archiveBtn = document.getElementById("btn-archive");
  var deleteBtn = document.getElementById("btn-delete");
  var moreMenuBtn = document.getElementById("btn-more-menu");
  var mobileMenu = document.getElementById("mobile-menu");
  var archiveBtnMobile = document.getElementById("btn-archive-mobile");
  var deleteBtnMobile = document.getElementById("btn-delete-mobile");
  var connStateEl = document.getElementById("viewer-conn");

  var lifecycleState = "BOOTING"; // BOOTING | READY | CLEAN | DIRTY | SAVING | UPDATE_AVAILABLE | CONFLICT
  var frameNonce = "";
  var hostNonce = "";
  var frameBootstrapped = false;
  var loadSeq = 0;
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
  var dismissedReplyText = "";
  var recentMutationIds = [];
  var lightbox = window.LALightbox
    ? window.LALightbox.create({
        artifactId: artifactId,
        origin: window.location.origin,
      })
    : null;

  function recordMutationId(id) {
    if (!id) {
      return;
    }
    recentMutationIds.push(id);
    if (recentMutationIds.length > 64) {
      recentMutationIds.shift();
    }
  }

  function isSelfMutation(id) {
    return Boolean(id && recentMutationIds.indexOf(String(id)) !== -1);
  }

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
    // Opaque null-origin srcdoc iframes require "*" targetOrigin per WHATWG; per-load hostNonce authenticates messages.
    iframe.contentWindow.postMessage(msg, "*"); // nosemgrep: javascript.browser.security.wildcard-postmessage-configuration.wildcard-postmessage-configuration
  }

  function respondToFrame(reqId, ok, fields) {
    if (!reqId) {
      return;
    }
    postToFrame(
      "host.response",
      Object.assign({ reqId: reqId, ok: Boolean(ok) }, fields || {})
    );
  }

  function setRenderError(message) {
    if (!renderErrorBanner) {
      return;
    }
    if (!message) {
      renderErrorBanner.hidden = true;
      return;
    }
    if (renderErrorText) {
      renderErrorText.textContent = message;
    }
    renderErrorBanner.hidden = false;
  }

  function showReplyBanner(message) {
    if (!message || !replyBanner || !replyText) {
      return;
    }
    if (message === dismissedReplyText) {
      return;
    }
    replyText.textContent = message;
    replyBanner.hidden = false;
  }

  function syncArchiveButtons(archived) {
    var label = archived ? "Unarchive" : "Archive";
    var flag = archived ? "1" : "0";
    if (archiveBtn) {
      archiveBtn.textContent = label;
      archiveBtn.dataset.archived = flag;
    }
    if (archiveBtnMobile) {
      archiveBtnMobile.textContent = label;
      archiveBtnMobile.dataset.archived = flag;
    }
  }

  function closeMobileMenu() {
    if (mobileMenu) {
      mobileMenu.hidden = true;
    }
    if (moreMenuBtn) {
      moreMenuBtn.setAttribute("aria-expanded", "false");
    }
  }

  host.setupThemeButton(function (nextTheme) {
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
      statusBadgeEl.className = host.badgeClassFor(summary.display_badge);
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

    if (summary.last_agent_reply) {
      showReplyBanner(summary.last_agent_reply);
    }
    syncArchiveButtons(summary.lifecycle_status === "archived");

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
    if (lightbox) {
      lightbox.close();
    }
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
        reqId: host.makeUuid(),
        newVersion: Number(newVersion || latestVersion || currentVersion),
      });
      setTimeout(finish, 600);
    });
  }

  async function loadArtifactFrame(version) {
    var seq = ++loadSeq;
    setHostState("BOOTING");
    setRenderError("");
    if (conflictBanner) {
      conflictBanner.hidden = true;
    }
    if (updateBanner) {
      updateBanner.hidden = true;
    }
    var targetVer = pendingUpdateVersion || currentVersion;
    pendingUpdateVersion = null;
    await notifyBeforeReload(targetVer);
    if (seq !== loadSeq) {
      return;
    }
    invalidateFrame("loading_new_version");

    var ver = version || "latest";
    viewingVersion = String(ver);
    var resp;
    try {
      resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" +
          encodeURIComponent(artifactId) +
          "/render?version=" +
          encodeURIComponent(viewingVersion) +
          "&theme=" +
          encodeURIComponent(host.getTheme()),
        { method: "GET" }
      );
    } catch (_err) {
      if (seq !== loadSeq) {
        return;
      }
      setHostState("DIRTY");
      setRenderError("Network error while loading artifact.");
      host.showToast("Failed to load artifact (network error).", "error");
      return;
    }
    if (seq !== loadSeq) {
      return;
    }
    if (!resp.ok) {
      if (resp.status === 401) {
        window.location.href = "/login";
        return;
      }
      setHostState("DIRTY");
      setRenderError("Failed to load artifact (HTTP " + resp.status + ").");
      host.showToast("Failed to load artifact (HTTP " + resp.status + ")", "error");
      return;
    }
    var data;
    try {
      data = await resp.json();
    } catch (_jsonErr) {
      if (seq !== loadSeq) {
        return;
      }
      setHostState("DIRTY");
      setRenderError("Invalid server response while loading artifact.");
      return;
    }
    if (seq !== loadSeq) {
      return;
    }
    frameNonce = String(data.frame_nonce || "");
    hostNonce = String(data.host_nonce || "");
    currentVersion = Number(data.rendered_version || (data.artifact && data.artifact.version) || 1);
    currentRevision = Number(data.state_revision || 0);
    updateSummaryChrome(data.artifact, data.latest_delivery);
    if (typeof data.stream_cursor === "number" && viewerSse) {
      viewerSse.setCursor(data.stream_cursor);
    }

    frameBootstrapped = false;
    if (iframe) {
      iframe.setAttribute("sandbox", "allow-scripts allow-forms");
      iframe.setAttribute("allow", "fullscreen");
      iframe.setAttribute("allowfullscreen", "");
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
      host.showToast("Frame reloaded unexpectedly; bridge disconnected for safety.", "warn");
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
    if (currentVersion === 0) {
      return;
    }
    pendingUpdateVersion = Number(newVersion || latestVersion);
    if (
      lifecycleState === "CLEAN" &&
      viewingVersion === "latest" &&
      !isUserActivelyEditing() &&
      !pendingSubmit
    ) {
      host.showToast("Reloading updated version v" + pendingUpdateVersion + "...", "info");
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
    var opLoadSeq = loadSeq;
    setHostState("SAVING");
    var isMerge = msg.merge !== false;
    var mutationId = host.makeUuid();
    recordMutationId(mutationId);
    var endpoint =
      "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/state";
    var body = isMerge
      ? {
          expected_revision: Number(msg.expectedRevision ?? currentRevision),
          artifact_version: currentVersion,
          mutation_id: mutationId,
          patch: msg.data && typeof msg.data === "object" ? msg.data : {},
        }
      : {
          expected_revision: Number(msg.expectedRevision ?? currentRevision),
          artifact_version: currentVersion,
          mutation_id: mutationId,
          state: msg.data && typeof msg.data === "object" ? msg.data : {},
        };

    var resp;
    try {
      resp = await host.apiFetch(endpoint, {
        method: isMerge ? "PATCH" : "PUT",
        body: JSON.stringify(body),
      });
    } catch (err) {
      if (opLoadSeq !== loadSeq) {
        return;
      }
      setHostState("DIRTY");
      respondToFrame(reqId, false, {
        code: "NETWORK_ERROR",
        error: String((err && err.message) || "Network error while saving state"),
      });
      return;
    }
    if (opLoadSeq !== loadSeq) {
      return;
    }
    var data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    if (opLoadSeq !== loadSeq) {
      return;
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
    var opLoadSeq = loadSeq;
    setHostState("SAVING");
    var clientEventId = host.makeUuid();
    recordMutationId(clientEventId);
    var body = {
      // Explicit bridge.submit() is always tagged user_submit, even in debounced_live mode.
      event_type: "user_submit",
      action: String(msg.action || "submit"),
      payload: msg.payload && typeof msg.payload === "object" ? msg.payload : {},
      state: msg.state && typeof msg.state === "object" ? msg.state : {},
      expected_revision: Number(msg.expectedRevision ?? currentRevision),
      artifact_version: currentVersion,
      client_event_id: clientEventId,
    };
    var resp;
    try {
      resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/events",
        {
          method: "POST",
          body: JSON.stringify(body),
        }
      );
    } catch (err) {
      if (opLoadSeq !== loadSeq) {
        return;
      }
      setHostState("DIRTY");
      var netMsg = String((err && err.message) || "Network error while submitting");
      respondToFrame(reqId, false, {
        code: "NETWORK_ERROR",
        error: netMsg,
      });
      host.showToast(netMsg, "error");
      return;
    }
    if (opLoadSeq !== loadSeq) {
      return;
    }
    var data = null;
    try {
      data = await resp.json();
    } catch (_err) {
      data = null;
    }
    if (opLoadSeq !== loadSeq) {
      return;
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
      host.showToast((data && data.error && data.error.message) || "Submission failed", "error");
      return;
    }

    currentRevision = Number(data.state_revision ?? currentRevision + 1);
    setHostState("CLEAN");
    host.showToast("Sent to agent.", "success");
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

  function cancelPendingSubmit() {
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
    pendingSubmit = {
      reqId: reqId,
      msg: Object.assign({}, msg),
      openedRevision: currentRevision,
    };
    if (confirmBanner && confirmText) {
      confirmText.textContent =
        "Confirm send to agent (action: " + String(msg.action || "submit") + ")?";
      confirmBanner.hidden = false;
      if (confirmSendBtn && typeof confirmSendBtn.focus === "function") {
        confirmSendBtn.focus();
      }
    }
  }

  if (confirmSendBtn) {
    confirmSendBtn.addEventListener("click", async function () {
      if (!pendingSubmit) {
        return;
      }
      var cur = pendingSubmit;
      // Detect if draft revision changed while the confirmation banner stayed open.
      if (currentRevision !== cur.openedRevision) {
        if (confirmText) {
          confirmText.textContent =
            "Draft state changed (rev " +
            cur.openedRevision +
            " → " +
            currentRevision +
            "). Refreshing latest state — click Confirm send again to submit.";
        }
        try {
          var fresh = await refreshStateFromServer();
          if (fresh && pendingSubmit === cur) {
            cur.openedRevision = fresh.stateRevision;
            cur.msg.expectedRevision = fresh.stateRevision;
            if (fresh.state && typeof fresh.state === "object") {
              cur.msg.state = fresh.state;
            }
          }
        } catch (_err) {
          // Keep banner open so user can retry or cancel.
        }
        return;
      }
      pendingSubmit = null;
      if (confirmBanner) {
        confirmBanner.hidden = true;
      }
      executeSubmitEvent(cur.reqId, cur.msg);
    });
  }

  if (confirmCancelBtn) {
    confirmCancelBtn.addEventListener("click", cancelPendingSubmit);
  }

  if (dismissReplyBtn) {
    dismissReplyBtn.addEventListener("click", function () {
      if (replyText) {
        dismissedReplyText = replyText.textContent || "";
      }
      if (replyBanner) {
        replyBanner.hidden = true;
      }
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

  if (renderRetryBtn) {
    renderRetryBtn.addEventListener("click", function () {
      loadArtifactFrame(viewingVersion);
    });
  }

  if (retryBtn) {
    retryBtn.addEventListener("click", async function () {
      if (!latestDelivery || !latestDelivery.delivery_id) {
        return;
      }
      var confirmUncertain = latestDelivery.status === "uncertain";
      try {
        var resp = await host.apiFetch(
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
          host.showToast("Delivery re-queued.", "success");
          refreshMetadata();
        } else {
          host.showToast("Retry failed (HTTP " + resp.status + ")", "error");
        }
      } catch (_err) {
        host.showToast("Retry failed (network error).", "error");
      }
    });
  }

  async function handleArchiveClick() {
    closeMobileMenu();
    var currentlyArchived = Boolean(archiveBtn && archiveBtn.dataset.archived === "1");
    try {
      var resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/archive",
        {
          method: "POST",
          body: JSON.stringify({ archived: !currentlyArchived }),
        }
      );
      if (resp.ok) {
        host.showToast(currentlyArchived ? "Artifact unarchived." : "Artifact archived.", "info");
        refreshMetadata();
      } else {
        host.showToast("Archive update failed (HTTP " + resp.status + ")", "error");
      }
    } catch (_err) {
      host.showToast("Archive update failed (network error).", "error");
    }
  }

  async function handleDeleteClick() {
    closeMobileMenu();
    if (!window.confirm("Delete this artifact permanently?")) {
      return;
    }
    try {
      var resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId),
        { method: "DELETE" }
      );
      if (resp.ok) {
        window.location.href = "/";
      } else {
        host.showToast("Delete failed (HTTP " + resp.status + ")", "error");
      }
    } catch (_err) {
      host.showToast("Delete failed (network error).", "error");
    }
  }

  if (archiveBtn) {
    archiveBtn.addEventListener("click", handleArchiveClick);
  }
  if (archiveBtnMobile) {
    archiveBtnMobile.addEventListener("click", handleArchiveClick);
  }
  if (deleteBtn) {
    deleteBtn.addEventListener("click", handleDeleteClick);
  }
  if (deleteBtnMobile) {
    deleteBtnMobile.addEventListener("click", handleDeleteClick);
  }

  if (moreMenuBtn && mobileMenu) {
    moreMenuBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var open = mobileMenu.hidden;
      mobileMenu.hidden = !open;
      moreMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      if (lightbox && lightbox.isOpen()) {
        return;
      }
      if (mobileMenu && !mobileMenu.hidden) {
        closeMobileMenu();
      }
      if (pendingSubmit) {
        cancelPendingSubmit();
      }
    }
  });

  document.addEventListener("pointerdown", function (ev) {
    lastHostInteractionAt = Date.now();
    if (
      mobileMenu &&
      !mobileMenu.hidden &&
      !mobileMenu.contains(ev.target) &&
      ev.target !== moreMenuBtn
    ) {
      closeMobileMenu();
    }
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
      postToFrame("host.theme", { theme: host.getTheme() });
      return;
    }
    if (type === "bridge.dirty") {
      if (lifecycleState !== "CONFLICT" && lifecycleState !== "UPDATE_AVAILABLE") {
        setHostState(data.dirty ? "DIRTY" : "CLEAN");
      }
      return;
    }
    if (type === "bridge.notify") {
      host.showToast(data.message, data.level);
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
    if (type === "bridge.open_lightbox") {
      if (lightbox) {
        lightbox.open({ items: data.items, index: data.index });
      }
      return;
    }
    if (type === "media.refresh_token") {
      executeRefreshMediaToken(data.reqId);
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

  async function executeRefreshMediaToken(reqId) {
    var opLoadSeq = loadSeq;
    try {
      var resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/media-token",
        { method: "POST", body: "{}" }
      );
      if (opLoadSeq !== loadSeq) {
        return;
      }
      if (!resp.ok) {
        postToFrame("host.media_token", {
          reqId: reqId || "",
          ok: false,
          error: "Failed to refresh media token (HTTP " + resp.status + ")",
        });
        return;
      }
      var data = await resp.json();
      if (opLoadSeq !== loadSeq) {
        return;
      }
      postToFrame("host.media_token", {
        reqId: reqId || "",
        ok: true,
        mediaToken: String((data && data.media_token) || ""),
        expiresAt: data && data.media_token_expires_at ? data.media_token_expires_at : null,
      });
    } catch (_err) {
      if (opLoadSeq !== loadSeq) {
        return;
      }
      postToFrame("host.media_token", {
        reqId: reqId || "",
        ok: false,
        error: "Network error while refreshing media token",
      });
    }
  }

  async function refreshMetadata() {
    var opLoadSeq = loadSeq;
    try {
      var resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/meta",
        { method: "GET" }
      );
      if (!resp.ok || opLoadSeq !== loadSeq) {
        return;
      }
      var data = await resp.json();
      if (opLoadSeq !== loadSeq) {
        return;
      }
      updateSummaryChrome(data.artifact, data.latest_delivery);
      if (
        data.artifact &&
        Number(data.artifact.version) > currentVersion &&
        currentVersion > 0
      ) {
        handleVersionUpdate(data.artifact.version);
      }
    } catch (_err) {
      // Transient metadata poll errors do not disrupt editing.
    }
  }

  async function refreshStateFromServer() {
    var opLoadSeq = loadSeq;
    try {
      var resp = await host.apiFetch(
        "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId) + "/state",
        { method: "GET" }
      );
      if (!resp.ok || opLoadSeq !== loadSeq) {
        return null;
      }
      var data = await resp.json();
      if (opLoadSeq !== loadSeq) {
        return null;
      }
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
      return { state: st, stateRevision: rev };
    } catch (_err) {
      return null;
    }
  }

  var viewerSse = host.createSseManager(
    "/api/v1/browser/stream?artifact_id=" + encodeURIComponent(artifactId),
    {
      initialCursor: Number(host.cfg.streamCursor || 0),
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
          if (replyMsg) {
            showReplyBanner(replyMsg);
          }
          // Deliver agent replies over host.message without replacing srcdoc!
          postToFrame("host.message", {
            payload: {
              type: "agent_reply",
              message: replyMsg,
              status: payload.status || payload.workflow_status || "replied",
              hostData: payload.host_data !== undefined ? payload.host_data : null,
              artifactVersion: Number(payload.version || currentVersion || 1),
              timestamp: Number(data.created_at_ms || Date.now()),
            },
          });
          refreshMetadata();
          return;
        }
        if (evName === "artifact.updated") {
          if (payload.version && Number(payload.version) > currentVersion && currentVersion > 0) {
            handleVersionUpdate(payload.version);
          } else {
            refreshMetadata();
          }
          return;
        }
        if (evName === "artifact.state_changed") {
          if (isSelfMutation(payload.mutation_id)) {
            return;
          }
          var nextRev = typeof payload.state_revision === "number" ? payload.state_revision : null;
          if (nextRev !== null && nextRev > currentRevision) {
            refreshStateFromServer();
          }
          return;
        }
        if (evName === "artifact.deleted") {
          host.showToast("This artifact was deleted.", "warn");
          window.location.href = "/";
          return;
        }
        refreshMetadata();
      },
    }
  );

  window.addEventListener("pagehide", function (ev) {
    if (ev && ev.persisted) {
      return;
    }
    if (lightbox) {
      lightbox.destroy();
    }
  });

  loadArtifactFrame("latest");
})();
