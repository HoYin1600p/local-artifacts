/* local-artifacts Artifact Viewer Controller */
(function () {
  "use strict";

  var host = window.LocalArtifactsHost;
  var sync = window.LAViewerSync;
  if (!host || !sync || host.cfg.mode === "hub") return;

  var CHANNEL = host.CHANNEL;
  var MAX_MSG_BYTES = host.MAX_MSG_BYTES;
  var MAX_MSG_PER_SEC = host.MAX_MSG_PER_SEC;
  var ACTIVITY_QUERY_TIMEOUT_MS = 150;
  var artifactId = String(host.cfg.artifactId || "");
  var apiBase = "/api/v1/browser/artifacts/" + encodeURIComponent(artifactId);

  function byId(id) { return document.getElementById(id); }

  var els = {
    iframe: byId("artifact-frame"),
    title: byId("artifact-title"),
    status: byId("artifact-status"),
    life: byId("artifact-lifecycle"),
    pushMode: byId("push-mode-badge"),
    bridge: byId("bridge-badge"),
    version: byId("version-badge"),
    replyBanner: byId("reply-banner"),
    replyText: byId("reply-text"),
    dismissReply: byId("btn-dismiss-reply"),
    updateBanner: byId("update-banner"),
    updateText: byId("update-text"),
    reloadBtn: byId("btn-reload-update"),
    conflictBanner: byId("conflict-banner"),
    conflictReload: byId("btn-conflict-reload"),
    renderErrBanner: byId("render-error-banner"),
    renderErrText: byId("render-error-text"),
    renderRetry: byId("btn-render-retry"),
    confirmBanner: byId("confirm-banner"),
    confirmText: byId("confirm-text"),
    confirmSend: byId("btn-confirm-send"),
    confirmCancel: byId("btn-confirm-cancel"),
    autoConfirm: byId("auto-confirm-toggle"),
    retryBanner: byId("retry-banner"),
    retryBtn: byId("btn-retry-delivery"),
    archiveBtn: byId("btn-archive"),
    deleteBtn: byId("btn-delete"),
    moreMenuBtn: byId("btn-more-menu"),
    mobileMenu: byId("mobile-menu"),
    archiveMobile: byId("btn-archive-mobile"),
    deleteMobile: byId("btn-delete-mobile"),
    conn: byId("viewer-conn"),
  };

  var lifecycleState = "BOOTING";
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
  var manualReloadRequired = false;
  var pendingUpdateVersion = null;
  var pendingBootUpdateVersion = null;
  var deferredStateUpdate = false;
  var pendingSubmit = null;
  var submitInFlight = false;
  var savesInFlight = 0;
  var deferredDuringSubmitVersion = null;
  var submitExemptActive = false;
  var submitStartedAt = 0;
  var beforeReloadAckResolver = null;
  var lastHostInteractionAt = 0;
  var hostInteractionGen = 0;
  var frameInteractionGen = 0;
  var frameEditing = false;
  var framePlayingMedia = false;
  var frameLastInteractionAt = 0;
  var submitHostInteractionGen = 0;
  var submitFrameInteractionGen = 0;
  var pendingActivityQuery = null;
  var activityQuerySeq = 0;
  var initialMedia = [];
  var initialTokenInfo = null;
  var renderStartReqSeq = 0;
  var renderStreamCursor = 0;
  var rateState = sync.createRateState();
  var dismissedReplyText = "";
  var recentMutationIds = [];
  var viewerSse = null;
  var lightbox = window.LALightbox
    ? window.LALightbox.create({ artifactId: artifactId, origin: window.location.origin })
    : null;

  function numOrDefault(val, fallback) {
    return val !== undefined && val !== null ? Number(val) : fallback;
  }

  function recordMutationId(id) {
    if (!id) return;
    recentMutationIds.push(id);
    if (recentMutationIds.length > 64) recentMutationIds.shift();
  }

  function isSelfMutation(id) {
    return Boolean(id && recentMutationIds.indexOf(String(id)) !== -1);
  }

  function setHostState(next) {
    lifecycleState = next;
    if (!els.life) return;
    els.life.textContent = next;
    els.life.className = next === "CONFLICT" ? "badge badge-err"
      : (next === "UPDATE_AVAILABLE" || next === "DIRTY") ? "badge badge-warn"
      : (next === "SAVING" || next === "BOOTING") ? "badge badge-info" : "badge badge-ok";
  }

  function postToFrame(type, payload) {
    if (!els.iframe || !els.iframe.contentWindow || !hostNonce) return;
    var msg = Object.assign({}, payload || {}, { channel: CHANNEL, hostNonce: hostNonce, type: type });
    // Opaque null-origin srcdoc iframes require "*" targetOrigin per WHATWG; per-load hostNonce authenticates messages.
    els.iframe.contentWindow.postMessage(msg, "*"); // nosemgrep: javascript.browser.security.wildcard-postmessage-configuration.wildcard-postmessage-configuration
  }

  function respondToFrame(reqId, ok, fields) {
    if (reqId) postToFrame("host.response", Object.assign({ reqId: reqId, ok: Boolean(ok) }, fields || {}));
  }

  function setRenderError(message) {
    if (!els.renderErrBanner) return;
    els.renderErrBanner.hidden = !message;
    if (message && els.renderErrText) els.renderErrText.textContent = message;
  }

  function showReplyBanner(message) {
    if (!message || !els.replyBanner || !els.replyText || message === dismissedReplyText) return;
    els.replyText.textContent = message;
    els.replyBanner.hidden = false;
  }

  function recordBootUpdate(ver) {
    var parsedVer = Number(ver || 0);
    if (parsedVer > 0) {
      latestVersion = Math.max(latestVersion, parsedVer);
      pendingBootUpdateVersion = pendingBootUpdateVersion === null ? parsedVer : Math.max(pendingBootUpdateVersion, parsedVer);
    }
  }

  function setManualReloadRequired(ver, customMessage) {
    manualReloadRequired = true;
    var parsedVer = Number(ver || latestVersion || 0);
    if (parsedVer > 0) {
      pendingUpdateVersion = pendingUpdateVersion === null ? parsedVer : Math.max(pendingUpdateVersion, parsedVer);
    }
    if (lifecycleState === "CLEAN" || lifecycleState === "READY") setHostState("UPDATE_AVAILABLE");
    if (els.updateBanner && els.updateText) {
      els.updateText.textContent = customMessage || (pendingUpdateVersion
        ? "Update available (v" + pendingUpdateVersion + ") — Reload when ready."
        : "Update available — Reload when ready.");
      els.updateBanner.hidden = false;
    }
  }

  function syncArchiveButtons(archived) {
    var label = archived ? "Unarchive" : "Archive";
    var flag = archived ? "1" : "0";
    if (els.archiveBtn) { els.archiveBtn.textContent = label; els.archiveBtn.dataset.archived = flag; }
    if (els.archiveMobile) { els.archiveMobile.textContent = label; els.archiveMobile.dataset.archived = flag; }
  }

  function closeMobileMenu() {
    if (els.mobileMenu) els.mobileMenu.hidden = true;
    if (els.moreMenuBtn) els.moreMenuBtn.setAttribute("aria-expanded", "false");
  }

  function setConnBadge(ok, text) {
    if (!els.conn) return;
    els.conn.className = ok ? "badge badge-ok" : "badge badge-warn";
    els.conn.textContent = text;
  }

  function extractTokenInfo(data) {
    if (!data || !data.media_token) return null;
    return { mediaToken: String(data.media_token), expiresAt: data.media_token_expires_at || null };
  }

  async function apiJson(suffix, opts) {
    try {
      var resp = await host.apiFetch(apiBase + suffix, opts);
      var data = null;
      try { data = await resp.json(); } catch (_j) { data = null; }
      return { ok: resp.ok, status: resp.status, data: data, networkError: null };
    } catch (err) {
      return { ok: false, status: 0, data: null, networkError: err };
    }
  }

  function errDetails(res, fallbackCode, fallbackMsg) {
    var err = res.data && res.data.error;
    return { code: (err && err.code) || fallbackCode, error: (err && err.message) || fallbackMsg };
  }

  function handleReconciledMedia(items, diff, tokenInfo) {
    if (diff && diff.changed) {
      var msg = { media: items, action: diff.action, mediaId: diff.mediaId, timestamp: Date.now() };
      if (tokenInfo && tokenInfo.mediaToken) {
        msg.mediaToken = tokenInfo.mediaToken;
        msg.mediaTokenExpiresAt = tokenInfo.expiresAt;
      }
      postToFrame("host.media_updated", msg);
      return;
    }
    if (tokenInfo && tokenInfo.rotated) {
      postToFrame("host.media_token", {
        reqId: "",
        ok: true,
        mediaToken: tokenInfo.mediaToken,
        expiresAt: tokenInfo.expiresAt,
      });
    }
  }

  var syncController = sync.createSyncController({
    getGeneration: function () { return loadSeq; },
    fetchMedia: async function () {
      var res = await apiJson("/media", { method: "GET" });
      return res.ok ? res.data : null;
    },
    fetchMeta: async function () {
      var res = await apiJson("/meta", { method: "GET" });
      return res.ok ? res.data : null;
    },
    onMediaSnapshot: handleReconciledMedia,
    onMetaSnapshot: applyMetaPayload,
  });

  host.setupThemeButton(function (nextTheme) { postToFrame("host.theme", { theme: nextTheme }); });

  function updateSummaryChrome(summary, delivery) {
    if (!summary) return;
    if (els.title) {
      els.title.textContent = summary.title || artifactId;
      document.title = (summary.title || artifactId) + " — Local Artifacts";
    }
    if (els.status) {
      els.status.className = host.badgeClassFor(summary.display_badge);
      els.status.textContent = summary.display_badge;
    }
    pushMode = summary.push_mode || "explicit_submit";
    if (els.pushMode) {
      var live = pushMode === "debounced_live";
      els.pushMode.className = live ? "badge badge-warn" : "badge badge-info";
      els.pushMode.textContent = live ? "Live auto-sync (" + (summary.debounce_ms || 2000) + "ms)" : "Manual submit";
    }
    if (els.bridge) {
      originClientId = String(summary.origin_client_id || "");
      els.bridge.className = summary.bridge_online ? "badge badge-ok" : "badge";
      els.bridge.textContent = summary.bridge_online ? "Bridge online" : "Bridge offline";
    }
    if (els.version) els.version.textContent = "v" + summary.version;
    latestVersion = Math.max(latestVersion, Number(summary.version || 0));
    if (summary.last_agent_reply) showReplyBanner(summary.last_agent_reply);
    syncArchiveButtons(summary.lifecycle_status === "archived");

    latestDelivery = delivery || null;
    if (els.retryBanner) {
      var retryable = Boolean(latestDelivery && (latestDelivery.status === "dead_letter" || latestDelivery.status === "uncertain"));
      els.retryBanner.hidden = !retryable;
      if (retryable && els.retryBtn) {
        els.retryBtn.textContent = latestDelivery.status === "uncertain" ? "Re-send (confirm uncertain)" : "Retry delivery";
      }
    }
  }

  function reconcileRemoteState(data, opts) {
    if (!data || typeof data !== "object") return null;
    var onlyIfNewer = Boolean(opts && opts.onlyIfNewer);
    var dataVer = typeof data.artifact_version === "number" ? data.artifact_version
      : (typeof data.version === "number" ? data.version
      : (data.artifact && typeof data.artifact.version === "number" ? data.artifact.version : null));
    if (dataVer !== null && currentVersion > 0 && dataVer > currentVersion) {
      if (lifecycleState === "BOOTING") recordBootUpdate(dataVer); else handleVersionUpdate(dataVer);
      return null;
    }
    if (typeof data.state_revision !== "number") return null;
    var rev = data.state_revision;
    var st = data.state && typeof data.state === "object" ? data.state
      : (data.draft_state && typeof data.draft_state === "object" ? data.draft_state : null);
    if (lifecycleState === "BOOTING") {
      if (st && rev > currentRevision) deferredStateUpdate = true;
      return null;
    }
    if (onlyIfNewer && (lifecycleState === "DIRTY" || lifecycleState === "CONFLICT" || lifecycleState === "SAVING" || savesInFlight > 0 || rev <= currentRevision)) {
      return { state: st, stateRevision: rev };
    }
    if (st && rev >= currentRevision) {
      currentRevision = Math.max(currentRevision, rev);
      postToFrame("host.state_updated", { state: st, stateRevision: currentRevision, source: "remote" });
    }
    return { state: st, stateRevision: rev };
  }

  function applyMetaPayload(data) {
    if (!data || typeof data !== "object") return;
    updateSummaryChrome(data.artifact, data.latest_delivery);
    var metaVer = data.artifact ? Number(data.artifact.version || 0) : 0;
    if (metaVer > currentVersion) {
      if (currentVersion === 0 || lifecycleState === "BOOTING") recordBootUpdate(metaVer);
      else handleVersionUpdate(metaVer);
      return;
    }
    reconcileRemoteState(data, { onlyIfNewer: true });
  }

  function cancelPendingActivityQuery() {
    if (!pendingActivityQuery) return;
    clearTimeout(pendingActivityQuery.timer);
    pendingActivityQuery = null;
  }

  function invalidateFrame(reason) {
    if (lightbox) lightbox.close();
    cancelPendingActivityQuery();
    postToFrame("host.dispose", { reason: reason || "reload" });
    if (beforeReloadAckResolver) {
      var resolveAck = beforeReloadAckResolver;
      beforeReloadAckResolver = null;
      resolveAck();
    }
    frameNonce = "";
    hostNonce = "";
    frameBootstrapped = false;
    frameEditing = false;
    framePlayingMedia = false;
    frameLastInteractionAt = 0;
    submitInFlight = false;
    savesInFlight = 0;
    deferredDuringSubmitVersion = null;
    submitExemptActive = false;
    submitStartedAt = 0;
    deferredStateUpdate = false;
    sync.resetRateState(rateState);
    if (pendingSubmit) {
      pendingSubmit = null;
      if (els.confirmBanner) els.confirmBanner.hidden = true;
    }
  }

  function notifyBeforeReload(newVersion) {
    if (!frameBootstrapped || !hostNonce) return Promise.resolve();
    return new Promise(function (resolve) {
      var done = false;
      function finish() {
        if (done) return;
        done = true;
        if (beforeReloadAckResolver === finish) beforeReloadAckResolver = null;
        resolve();
      }
      beforeReloadAckResolver = finish;
      postToFrame("host.before_reload", { reqId: host.makeUuid(), newVersion: Number(newVersion || latestVersion || currentVersion) });
      setTimeout(finish, 600);
    });
  }

  function handleRenderFailure(message) {
    setHostState("DIRTY");
    setRenderError(message);
    host.showToast(message, "error");
    if (manualReloadRequired && els.updateBanner) els.updateBanner.hidden = false;
  }

  async function loadArtifactFrame(version, opts) {
    var seq = ++loadSeq;
    var explicit = Boolean(opts && opts.explicit);
    cancelPendingActivityQuery();
    syncController.onNewGeneration(seq);
    pendingBootUpdateVersion = null;
    deferredStateUpdate = false;
    setHostState("BOOTING");
    setRenderError("");
    if (els.conflictBanner) els.conflictBanner.hidden = true;
    await notifyBeforeReload(pendingUpdateVersion || currentVersion);
    if (seq !== loadSeq) return;
    invalidateFrame("loading_new_version");

    viewingVersion = String(version || "latest");
    renderStartReqSeq = syncController.nextRequestSeq();
    var res = await apiJson(
      "/render?version=" + encodeURIComponent(viewingVersion) + "&theme=" + encodeURIComponent(host.getTheme()),
      { method: "GET" }
    );
    if (seq !== loadSeq) return;
    if (res.networkError) return handleRenderFailure("Network error while loading artifact.");
    if (!res.ok) {
      if (res.status === 401) { window.location.href = "/login"; return; }
      return handleRenderFailure("Failed to load artifact (HTTP " + res.status + ").");
    }
    var data = res.data;
    if (!data) return handleRenderFailure("Invalid server response while loading artifact.");

    frameNonce = String(data.frame_nonce || "");
    hostNonce = String(data.host_nonce || "");
    var installedVersion = Number(data.rendered_version || (data.artifact && data.artifact.version) || 1);
    currentVersion = installedVersion;
    currentRevision = Number(data.state_revision || 0);
    initialMedia = Array.isArray(data.media) ? data.media : [];
    initialTokenInfo = extractTokenInfo(data);
    renderStreamCursor = typeof data.stream_cursor === "number" ? data.stream_cursor : 0;

    if ((pendingUpdateVersion !== null && installedVersion >= pendingUpdateVersion) || (pendingUpdateVersion === null && explicit)) {
      manualReloadRequired = false;
      pendingUpdateVersion = null;
      if (els.updateBanner) els.updateBanner.hidden = true;
    }

    updateSummaryChrome(data.artifact, data.latest_delivery);
    if (latestVersion > installedVersion) recordBootUpdate(latestVersion);
    if (typeof data.stream_cursor === "number" && viewerSse) viewerSse.setCursor(data.stream_cursor);

    frameBootstrapped = false;
    if (els.iframe) {
      els.iframe.setAttribute("sandbox", "allow-scripts allow-forms");
      els.iframe.setAttribute("allow", "fullscreen");
      els.iframe.setAttribute("allowfullscreen", "");
      els.iframe.setAttribute("referrerpolicy", "no-referrer");
      els.iframe.srcdoc = String(data.srcdoc || "");
    }
  }

  if (els.iframe) {
    els.iframe.addEventListener("load", function () {
      if (!frameBootstrapped) { frameBootstrapped = true; return; }
      invalidateFrame("unexpected_iframe_load");
      host.showToast("Frame reloaded unexpectedly; bridge disconnected for safety.", "warn");
      setManualReloadRequired(pendingUpdateVersion, "Frame navigated unexpectedly — reload artifact safely.");
    });
  }

  function noteHostInteraction() {
    lastHostInteractionAt = Date.now();
    hostInteractionGen += 1;
    submitExemptActive = false;
  }

  function recordFrameActivity(data) {
    frameEditing = Boolean(data.editing);
    framePlayingMedia = Boolean(data.playingMedia);
    if (typeof data.lastInteractionAgeMs === "number" && isFinite(data.lastInteractionAgeMs)) {
      var nextAt = Date.now() - Math.max(0, data.lastInteractionAgeMs);
      if (nextAt > frameLastInteractionAt + 5) {
        frameLastInteractionAt = nextAt;
        if (submitStartedAt === 0 || nextAt > submitStartedAt + 5) {
          frameInteractionGen += 1;
          submitExemptActive = false;
        }
      }
    }
  }

  function buildReloadCtx(fromSettledSubmit) {
    var exempt = Boolean(fromSettledSubmit || submitExemptActive);
    return {
      lifecycleState: lifecycleState,
      manualReloadRequired: manualReloadRequired,
      viewingVersion: viewingVersion,
      hasPendingSubmit: Boolean(pendingSubmit),
      submitInFlight: submitInFlight,
      isLightboxOpen: Boolean(lightbox && lightbox.isOpen()),
      isHostEditableFocused: sync.isHostEditableElement(document.activeElement),
      frameEditing: frameEditing,
      framePlayingMedia: framePlayingMedia,
      lastHostInteractionAt: lastHostInteractionAt,
      frameLastInteractionAt: frameLastInteractionAt,
      hostSubmitExempt: Boolean(exempt && hostInteractionGen === submitHostInteractionGen),
      frameSubmitExempt: Boolean(exempt && frameInteractionGen === submitFrameInteractionGen),
      now: Date.now(),
      quietWindowMs: 1500,
    };
  }

  function queryFrameActivityAndMaybeReload(targetVer, fromSettledSubmit) {
    if (pendingActivityQuery && pendingActivityQuery.loadSeq === loadSeq) {
      pendingActivityQuery.targetVer = Math.max(pendingActivityQuery.targetVer, targetVer);
      pendingActivityQuery.fromSettledSubmit = pendingActivityQuery.fromSettledSubmit && fromSettledSubmit;
      return;
    }
    cancelPendingActivityQuery();
    var myLoadSeq = loadSeq;
    var mySeq = ++activityQuerySeq;
    var reqId = host.makeUuid();
    function finalize() {
      if (!pendingActivityQuery || pendingActivityQuery.seq !== mySeq) return;
      var query = pendingActivityQuery;
      pendingActivityQuery = null;
      if (query.loadSeq !== loadSeq) return;
      if (sync.shouldAutoReloadFrame(buildReloadCtx(query.fromSettledSubmit))) {
        host.showToast("Reloading updated version v" + query.targetVer + "...", "info");
        loadArtifactFrame("latest", { explicit: false });
      } else {
        setManualReloadRequired(query.targetVer);
      }
    }
    pendingActivityQuery = {
      seq: mySeq,
      loadSeq: myLoadSeq,
      reqId: reqId,
      targetVer: targetVer,
      fromSettledSubmit: fromSettledSubmit,
      timer: setTimeout(finalize, ACTIVITY_QUERY_TIMEOUT_MS),
      finalize: finalize,
    };
    postToFrame("host.query_activity", { reqId: reqId });
  }

  function handleVersionUpdate(newVersion, opts) {
    var targetVer = Number(newVersion || latestVersion || currentVersion);
    latestVersion = Math.max(latestVersion, targetVer);
    if (currentVersion === 0 || lifecycleState === "BOOTING") {
      recordBootUpdate(targetVer);
      return;
    }
    if (submitInFlight) {
      deferredDuringSubmitVersion = deferredDuringSubmitVersion === null ? targetVer : Math.max(deferredDuringSubmitVersion, targetVer);
      return;
    }
    if (manualReloadRequired) { setManualReloadRequired(targetVer); return; }
    var fromSettled = Boolean(opts && opts.fromSettledSubmit);
    if (!sync.shouldAutoReloadFrame(buildReloadCtx(fromSettled))) { setManualReloadRequired(targetVer); return; }
    queryFrameActivityAndMaybeReload(targetVer, fromSettled);
  }

  function handleWriteError(res, reqId, fallbackCode, fallbackMsg, toast, remainingSaves) {
    if (res.networkError) {
      if (remainingSaves === 0 && lifecycleState !== "CONFLICT") setHostState("DIRTY");
      var netMsg = String((res.networkError && res.networkError.message) || fallbackMsg);
      respondToFrame(reqId, false, { code: "NETWORK_ERROR", error: netMsg });
      if (toast) host.showToast(netMsg, "error");
      return true;
    }
    if (res.status === 409) {
      setHostState("CONFLICT");
      if (els.conflictBanner) els.conflictBanner.hidden = false;
      respondToFrame(reqId, false, errDetails(res, "STATE_CONFLICT", "State conflict"));
      return true;
    }
    if (!res.ok) {
      if (remainingSaves === 0 && lifecycleState !== "CONFLICT") setHostState("DIRTY");
      var info = errDetails(res, fallbackCode, fallbackMsg);
      respondToFrame(reqId, false, info);
      if (toast) host.showToast(info.error, "error");
      return true;
    }
    return false;
  }

  async function executeSaveState(reqId, msg) {
    var opLoadSeq = loadSeq;
    savesInFlight += 1;
    setHostState("SAVING");
    var isMerge = msg.merge !== false;
    var mutationId = host.makeUuid();
    recordMutationId(mutationId);
    var body = {
      expected_revision: numOrDefault(msg.expectedRevision, currentRevision),
      artifact_version: currentVersion,
      mutation_id: mutationId,
    };
    var dataObj = msg.data && typeof msg.data === "object" ? msg.data : {};
    if (isMerge) body.patch = dataObj; else body.state = dataObj;

    var res = await apiJson("/state", { method: isMerge ? "PATCH" : "PUT", body: JSON.stringify(body) });
    if (opLoadSeq !== loadSeq) return;
    savesInFlight = Math.max(0, savesInFlight - 1);
    if (handleWriteError(res, reqId, "SAVE_FAILED", "Failed to save state", false, savesInFlight)) return;

    var serverRev = numOrDefault(res.data && res.data.state_revision, currentRevision + 1);
    currentRevision = Math.max(currentRevision, serverRev);
    if (savesInFlight === 0 && lifecycleState === "SAVING") setHostState("CLEAN");
    var authState = res.data && res.data.state && typeof res.data.state === "object" ? res.data.state
      : (res.data && res.data.draft_state && typeof res.data.draft_state === "object" ? res.data.draft_state : undefined);
    respondToFrame(reqId, true, { stateRevision: currentRevision, state: authState, result: { stateRevision: currentRevision } });
  }

  function settleSubmit(opLoadSeq) {
    if (opLoadSeq !== loadSeq) return;
    submitInFlight = false;
    var deferred = deferredDuringSubmitVersion;
    deferredDuringSubmitVersion = null;
    if (deferred !== null) handleVersionUpdate(deferred, { fromSettledSubmit: true });
  }

  async function executeSubmitEvent(reqId, msg) {
    var opLoadSeq = loadSeq;
    submitInFlight = true;
    submitExemptActive = false;
    submitStartedAt = Date.now();
    submitHostInteractionGen = hostInteractionGen;
    submitFrameInteractionGen = frameInteractionGen;
    setHostState("SAVING");
    var clientEventId = host.makeUuid();
    recordMutationId(clientEventId);
    var body = {
      event_type: "user_submit",
      action: String(msg.action || "submit"),
      payload: msg.payload && typeof msg.payload === "object" ? msg.payload : {},
      state: msg.state && typeof msg.state === "object" ? msg.state : {},
      expected_revision: numOrDefault(msg.expectedRevision, currentRevision),
      artifact_version: currentVersion,
      client_event_id: clientEventId,
    };
    var res = await apiJson("/events", { method: "POST", body: JSON.stringify(body) });
    if (opLoadSeq !== loadSeq) return;
    if (handleWriteError(res, reqId, "SUBMIT_FAILED", "Submission failed", true, savesInFlight)) {
      submitExemptActive = false;
      settleSubmit(opLoadSeq);
      return;
    }
    var serverRev = numOrDefault(res.data && res.data.state_revision, currentRevision + 1);
    currentRevision = Math.max(currentRevision, serverRev);
    if (savesInFlight === 0 && lifecycleState === "SAVING") setHostState("CLEAN");
    submitExemptActive = (hostInteractionGen === submitHostInteractionGen && frameInteractionGen === submitFrameInteractionGen);
    host.showToast("Sent to agent.", "success");
    respondToFrame(reqId, true, {
      stateRevision: currentRevision,
      state: msg.state && typeof msg.state === "object" ? msg.state : undefined,
      result: {
        eventId: res.data && res.data.event_id,
        deliveryId: res.data && res.data.delivery_id,
        stateRevision: currentRevision,
        workflowStatus: res.data && res.data.workflow_status,
      },
    });
    settleSubmit(opLoadSeq);
    refreshMetadata();
  }

  function cancelPendingSubmit() {
    if (!pendingSubmit) return;
    var cur = pendingSubmit;
    pendingSubmit = null;
    if (els.confirmBanner) els.confirmBanner.hidden = true;
    respondToFrame(cur.reqId, false, { code: "USER_CANCELLED", error: "Submission cancelled by user in host confirmation bar" });
  }

  function requestSubmitConfirmation(reqId, msg) {
    if (pushMode === "debounced_live" || Boolean(els.autoConfirm && els.autoConfirm.checked)) {
      executeSubmitEvent(reqId, msg);
      return;
    }
    if (pendingSubmit) {
      respondToFrame(reqId, false, { code: "CONFIRM_PENDING", error: "Another submission is awaiting host confirmation" });
      return;
    }
    pendingSubmit = { reqId: reqId, msg: Object.assign({}, msg), openedRevision: currentRevision };
    if (els.confirmBanner && els.confirmText) {
      els.confirmText.textContent = "Confirm send to agent (action: " + String(msg.action || "submit") + ")?";
      els.confirmBanner.hidden = false;
      if (els.confirmSend && typeof els.confirmSend.focus === "function") els.confirmSend.focus();
    }
  }

  if (els.confirmSend) {
    els.confirmSend.addEventListener("click", async function () {
      if (!pendingSubmit) return;
      var cur = pendingSubmit;
      if (currentRevision !== cur.openedRevision) {
        if (els.confirmText) {
          els.confirmText.textContent = "Draft state changed (rev " + cur.openedRevision + " → " + currentRevision + "). Refreshing latest state — click Confirm send again to submit.";
        }
        try {
          var fresh = await refreshStateFromServer();
          if (fresh && pendingSubmit === cur) {
            cur.openedRevision = fresh.stateRevision;
            cur.msg.expectedRevision = fresh.stateRevision;
            if (fresh.state && typeof fresh.state === "object") cur.msg.state = fresh.state;
          }
        } catch (_err) { /* Keep banner open so user can retry or cancel. */ }
        return;
      }
      pendingSubmit = null;
      if (els.confirmBanner) els.confirmBanner.hidden = true;
      executeSubmitEvent(cur.reqId, cur.msg);
    });
  }

  if (els.confirmCancel) els.confirmCancel.addEventListener("click", cancelPendingSubmit);
  if (els.dismissReply) {
    els.dismissReply.addEventListener("click", function () {
      if (els.replyText) dismissedReplyText = els.replyText.textContent || "";
      if (els.replyBanner) els.replyBanner.hidden = true;
    });
  }
  if (els.reloadBtn) els.reloadBtn.addEventListener("click", function () { loadArtifactFrame("latest", { explicit: true }); });
  if (els.conflictReload) els.conflictReload.addEventListener("click", function () { loadArtifactFrame(viewingVersion, { explicit: true }); });
  if (els.renderRetry) els.renderRetry.addEventListener("click", function () { loadArtifactFrame(viewingVersion, { explicit: true }); });

  async function runAction(suffix, opts, label, onSuccess) {
    var res = await apiJson(suffix, opts);
    if (res.networkError) { host.showToast(label + " failed (network error).", "error"); return; }
    if (!res.ok) { host.showToast(label + " failed (HTTP " + res.status + ")", "error"); return; }
    onSuccess();
  }

  if (els.retryBtn) {
    els.retryBtn.addEventListener("click", function () {
      if (!latestDelivery || !latestDelivery.delivery_id) return;
      runAction("/retry-delivery", {
        method: "POST",
        body: JSON.stringify({ delivery_id: latestDelivery.delivery_id, confirm_uncertain: latestDelivery.status === "uncertain" }),
      }, "Retry", function () { host.showToast("Delivery re-queued.", "success"); refreshMetadata(); });
    });
  }

  function handleArchiveClick() {
    closeMobileMenu();
    var currentlyArchived = Boolean(els.archiveBtn && els.archiveBtn.dataset.archived === "1");
    runAction("/archive", { method: "POST", body: JSON.stringify({ archived: !currentlyArchived }) }, "Archive update", function () {
      host.showToast(currentlyArchived ? "Artifact unarchived." : "Artifact archived.", "info");
      refreshMetadata();
    });
  }

  function handleDeleteClick() {
    closeMobileMenu();
    if (!window.confirm("Delete this artifact permanently?")) return;
    runAction("", { method: "DELETE" }, "Delete", function () { window.location.href = "/"; });
  }

  if (els.archiveBtn) els.archiveBtn.addEventListener("click", handleArchiveClick);
  if (els.archiveMobile) els.archiveMobile.addEventListener("click", handleArchiveClick);
  if (els.deleteBtn) els.deleteBtn.addEventListener("click", handleDeleteClick);
  if (els.deleteMobile) els.deleteMobile.addEventListener("click", handleDeleteClick);

  if (els.moreMenuBtn && els.mobileMenu) {
    els.moreMenuBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var open = els.mobileMenu.hidden;
      els.mobileMenu.hidden = !open;
      els.moreMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  document.addEventListener("keydown", function (ev) {
    noteHostInteraction();
    if (ev.key !== "Escape" || (lightbox && lightbox.isOpen())) return;
    if (els.mobileMenu && !els.mobileMenu.hidden) closeMobileMenu();
    if (pendingSubmit) cancelPendingSubmit();
  });

  document.addEventListener("pointerdown", function (ev) {
    noteHostInteraction();
    if (els.mobileMenu && !els.mobileMenu.hidden && !els.mobileMenu.contains(ev.target) && ev.target !== els.moreMenuBtn) {
      closeMobileMenu();
    }
  });

  function onBridgeReady() {
    setHostState("READY");
    setHostState("CLEAN");
    postToFrame("host.theme", { theme: host.getTheme() });
    syncController.markFrameReady(loadSeq, initialMedia, initialTokenInfo, {
      startReqSeq: renderStartReqSeq,
      streamCursor: renderStreamCursor,
    });
    if (manualReloadRequired && els.updateBanner) {
      els.updateBanner.hidden = false;
    } else if (pendingBootUpdateVersion !== null && pendingBootUpdateVersion > currentVersion) {
      var bootVer = pendingBootUpdateVersion;
      pendingBootUpdateVersion = null;
      handleVersionUpdate(bootVer);
    }
    if (deferredStateUpdate) {
      deferredStateUpdate = false;
      refreshStateFromServer({ onlyIfNewer: true });
    }
  }

  function handleBridgeMessage(data) {
    var type = String(data.type || "");
    if (type === "bridge.ready") {
      onBridgeReady();
    } else if (type === "bridge.dirty") {
      if (data.dirty && (lifecycleState === "CLEAN" || lifecycleState === "DIRTY" || lifecycleState === "UPDATE_AVAILABLE")) {
        setHostState("DIRTY");
      } else if (!data.dirty && lifecycleState === "DIRTY") {
        setHostState(manualReloadRequired ? "UPDATE_AVAILABLE" : "CLEAN");
      }
    } else if (type === "bridge.activity") {
      recordFrameActivity(data);
    } else if (type === "bridge.activity_reply") {
      recordFrameActivity(data);
      if (pendingActivityQuery && data.reqId === pendingActivityQuery.reqId) {
        clearTimeout(pendingActivityQuery.timer);
        pendingActivityQuery.finalize();
      }
    } else if (type === "bridge.notify") {
      host.showToast(data.message, data.level);
    } else if (type === "bridge.save_state") {
      executeSaveState(data.reqId, data);
    } else if (type === "bridge.submit") {
      requestSubmitConfirmation(data.reqId, data);
    } else if (type === "bridge.open_lightbox" && lightbox) {
      lightbox.open({ items: data.items, index: data.index });
    } else if (type === "media.refresh_token") {
      executeRefreshMediaToken(data.reqId);
    } else if (type === "bridge.before_reload_ack" && beforeReloadAckResolver) {
      var finishAck = beforeReloadAckResolver;
      beforeReloadAckResolver = null;
      finishAck();
    }
  }

  window.addEventListener("message", function (event) {
    var check = sync.validateFrameEnvelope(event, {
      expectedSource: els.iframe ? els.iframe.contentWindow : null,
      channel: CHANNEL,
      expectedNonce: frameNonce,
      rateState: rateState,
      maxPerSec: MAX_MSG_PER_SEC,
      maxBytes: MAX_MSG_BYTES,
      exemptActivityReqId: pendingActivityQuery ? pendingActivityQuery.reqId : "",
    });
    if (!check.ok) {
      if (!check.ignore && check.data && check.data.reqId) {
        respondToFrame(check.data.reqId, false, { code: check.respondCode, error: check.respondError });
      }
      return;
    }
    handleBridgeMessage(check.data);
  });

  async function executeRefreshMediaToken(reqId) {
    var opLoadSeq = loadSeq;
    var res = await apiJson("/media-token", { method: "POST", body: "{}" });
    if (opLoadSeq !== loadSeq) return;
    if (res.networkError) {
      postToFrame("host.media_token", { reqId: reqId || "", ok: false, error: "Network error while refreshing media token" });
      return;
    }
    if (!res.ok) {
      postToFrame("host.media_token", { reqId: reqId || "", ok: false, error: "Failed to refresh media token (HTTP " + res.status + ")" });
      return;
    }
    var tok = String((res.data && res.data.media_token) || "");
    var exp = res.data && res.data.media_token_expires_at ? res.data.media_token_expires_at : null;
    var accepted = syncController.acceptTokenCandidate(tok, exp);
    if (accepted) {
      postToFrame("host.media_token", { reqId: reqId || "", ok: true, mediaToken: accepted.mediaToken, expiresAt: accepted.expiresAt });
    } else if (reqId) {
      postToFrame("host.media_token", {
        reqId: reqId,
        ok: true,
        mediaToken: syncController.getMediaToken(),
        expiresAt: syncController.getMediaTokenExpiresAt() || null,
      });
    }
  }

  async function refreshMetadata() {
    var opLoadSeq = loadSeq;
    var startReqSeq = syncController.nextRequestSeq();
    var res = await apiJson("/meta", { method: "GET" });
    if (!res.ok || !res.data || opLoadSeq !== loadSeq) return;
    applyMetaPayload(res.data);
    syncController.applyMetaSnapshot(res.data, startReqSeq);
  }

  async function refreshStateFromServer(opts) {
    var opLoadSeq = loadSeq;
    var res = await apiJson("/state", { method: "GET" });
    if (!res.ok || !res.data || opLoadSeq !== loadSeq) return null;
    return reconcileRemoteState(res.data, opts);
  }

  function handleSseChange(evName, data) {
    var payload = (data && data.payload) || {};
    if (evName === "artifact.media_changed") {
      syncController.notifyMediaChanged({ action: payload.action || null, mediaId: payload.media_id || null });
    } else if (evName === "artifact.replied") {
      var replyMsg = payload.message || "";
      if (replyMsg) showReplyBanner(replyMsg);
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
    } else if (evName === "artifact.updated") {
      var nextVer = Number(payload.version || 0);
      if (nextVer > 0 && (currentVersion === 0 || lifecycleState === "BOOTING")) {
        recordBootUpdate(nextVer);
      } else if (nextVer > currentVersion && currentVersion > 0) {
        handleVersionUpdate(nextVer);
      } else {
        refreshMetadata();
      }
    } else if (evName === "artifact.state_changed") {
      if (isSelfMutation(payload.mutation_id)) return;
      var nextRev = typeof payload.state_revision === "number" ? payload.state_revision : null;
      if (nextRev !== null && nextRev > currentRevision) refreshStateFromServer({ onlyIfNewer: true });
    } else if (evName === "artifact.deleted") {
      host.showToast("This artifact was deleted.", "warn");
      window.location.href = "/";
    } else {
      refreshMetadata();
    }
  }

  viewerSse = host.createSseManager("/api/v1/browser/stream?artifact_id=" + encodeURIComponent(artifactId), {
    initialCursor: Number(host.cfg.streamCursor || 0),
    staleHeartbeatMs: Number(host.cfg.staleHeartbeatMs || 0) || undefined,
    onOpen: function () { setConnBadge(true, "Live"); },
    onHeartbeat: function () { setConnBadge(true, "Live"); },
    onError: function () { setConnBadge(false, "Reconnecting"); },
    onReset: function () { syncController.scheduleWakeCatchUp(); refreshStateFromServer({ onlyIfNewer: true }); },
    onCatchUp: function () { syncController.scheduleWakeCatchUp(); },
    onPresence: function (data) {
      setConnBadge(true, "Live");
      if (!els.bridge) return;
      var isOnline = sync.resolveBridgePresence(originClientId, data);
      if (isOnline !== null) {
        els.bridge.className = isOnline ? "badge badge-ok" : "badge";
        els.bridge.textContent = isOnline ? "Bridge online" : "Bridge offline";
      }
    },
    onChange: handleSseChange,
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") syncController.scheduleWakeCatchUp();
  });
  window.addEventListener("pageshow", function (ev) {
    if (ev && ev.persisted) syncController.scheduleWakeCatchUp();
  });
  window.addEventListener("pagehide", function (ev) {
    if (ev && ev.persisted) return;
    syncController.dispose();
    if (lightbox) lightbox.destroy();
  });

  loadArtifactFrame("latest", { explicit: false });
})();
