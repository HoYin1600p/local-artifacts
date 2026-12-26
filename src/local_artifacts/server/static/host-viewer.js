/* local-artifacts Artifact Viewer Controller (ES5) */
(function () {
  "use strict";

  var host = window.LocalArtifactsHost;
  var sync = window.LAViewerSync;
  var ui = window.LAViewerUI;
  if (!host || !sync || !ui || host.cfg.mode === "hub") return;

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

  var chrome = ui.createChromeController({ doc: document, host: host, artifactId: artifactId, els: els });
  var api = ui.createViewerApi(host, apiBase);
  var mutations = ui.createMutationTracker(64);

  var lifecycleState = "BOOTING";
  var frameNonce = "";
  var hostNonce = "";
  var frameBootstrapped = false;
  var loadSeq = 0, writeGen = 0;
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
  var dirtySeq = 0, cleanCoveredSeq = 0, explicitDirty = false, writeFailed = false, frameReadyReceived = false, lastInvalidationReason = "";
  var hostNavigating = false, navigationCommitInFlight = false, navRecoveryTimer = null;
  var deferredDuringSubmitVersion = null;
  var submitExemptActive = false;
  var submitStartedAt = 0;
  var pendingBeforeReload = null;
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
  var viewerSse = null;
  var lightbox = window.LALightbox
    ? window.LALightbox.create({ artifactId: artifactId, origin: window.location.origin })
    : null;

  function setHostState(next) {
    lifecycleState = next;
    chrome.setHostState(next);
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

  function syncSummary(summary, delivery) {
    var applied = chrome.updateSummaryChrome(summary, delivery);
    if (!applied) return;
    pushMode = applied.pushMode;
    originClientId = applied.originClientId;
    latestVersion = Math.max(latestVersion, applied.version);
    latestDelivery = applied.latestDelivery;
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
    chrome.showUpdateBanner(pendingUpdateVersion, customMessage);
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
    syncSummary(data.artifact, data.latest_delivery);
    var metaVer = data.artifact ? Number(data.artifact.version || 0) : 0;
    if (metaVer > currentVersion) {
      if (currentVersion === 0 || lifecycleState === "BOOTING") recordBootUpdate(metaVer);
      else handleVersionUpdate(metaVer);
      return;
    }
    reconcileRemoteState(data, { onlyIfNewer: true });
  }

  var syncController = sync.createSyncController({
    getGeneration: function () { return loadSeq; },
    fetchMedia: function () {
      return api.json("/media", { method: "GET" }).then(function (res) {
        return res.ok ? res.data : null;
      });
    },
    fetchMeta: function () {
      return api.json("/meta", { method: "GET" }).then(function (res) {
        return res.ok ? res.data : null;
      });
    },
    onMediaSnapshot: handleReconciledMedia,
    onMetaSnapshot: applyMetaPayload,
  });

  host.setupThemeButton(function (nextTheme) { postToFrame("host.theme", { theme: nextTheme }); });

  function cancelPendingActivityQuery() {
    if (!pendingActivityQuery) return;
    clearTimeout(pendingActivityQuery.timer);
    pendingActivityQuery = null;
  }

  function resolvePendingBeforeReload() {
    if (!pendingBeforeReload) return;
    var cur = pendingBeforeReload;
    pendingBeforeReload = null;
    clearTimeout(cur.timer);
    cur.resolve();
  }

  function clearNavState() {
    if (navRecoveryTimer !== null) { clearTimeout(navRecoveryTimer); navRecoveryTimer = null; }
    hostNavigating = false; navigationCommitInFlight = false;
  }

  function invalidateFrame(reason) {
    if (lightbox) lightbox.close();
    cancelPendingActivityQuery();
    clearNavState();
    postToFrame("host.dispose", { reason: reason || "reload" });
    resolvePendingBeforeReload();
    frameNonce = ""; hostNonce = "";
    frameBootstrapped = false; frameReadyReceived = false;
    frameEditing = false; framePlayingMedia = false; frameLastInteractionAt = 0;
    submitInFlight = false; savesInFlight = 0; writeGen += 1;
    dirtySeq = 0; cleanCoveredSeq = 0; explicitDirty = false; writeFailed = false;
    lastInvalidationReason = reason || "reload";
    deferredDuringSubmitVersion = null;
    submitExemptActive = false; submitStartedAt = 0; deferredStateUpdate = false;
    sync.resetRateState(rateState);
    if (pendingSubmit) { pendingSubmit = null; chrome.hideConfirmBanner(); }
  }

  function notifyBeforeReload(newVersion) {
    if (!frameBootstrapped || !hostNonce) return Promise.resolve();
    resolvePendingBeforeReload();
    return new Promise(function (resolve) {
      var reqId = host.makeUuid();
      var done = false;
      var entry = null;
      function finish() {
        if (done) return;
        done = true;
        if (entry) clearTimeout(entry.timer);
        if (pendingBeforeReload === entry) pendingBeforeReload = null;
        resolve();
      }
      entry = { reqId: reqId, resolve: finish, timer: setTimeout(finish, 600) };
      pendingBeforeReload = entry;
      postToFrame("host.before_reload", {
        reqId: reqId,
        newVersion: Number(newVersion || latestVersion || currentVersion),
      });
    });
  }

  function handleRenderFailure(message) {
    setHostState("DIRTY");
    chrome.setRenderError(message);
    host.showToast(message, "error");
    if (manualReloadRequired) chrome.showUpdateBanner();
  }

  function installRenderedFrame(data, explicit) {
    frameNonce = String(data.frame_nonce || "");
    hostNonce = String(data.host_nonce || "");
    var installedVersion = Number(data.rendered_version || (data.artifact && data.artifact.version) || 1);
    currentVersion = installedVersion;
    currentRevision = Number(data.state_revision || 0);
    initialMedia = Array.isArray(data.media) ? data.media : [];
    initialTokenInfo = ui.extractTokenInfo(data);
    renderStreamCursor = typeof data.stream_cursor === "number" ? data.stream_cursor : 0;

    if ((pendingUpdateVersion !== null && installedVersion >= pendingUpdateVersion) || (pendingUpdateVersion === null && explicit)) {
      manualReloadRequired = false;
      pendingUpdateVersion = null;
      chrome.hideUpdateBanner();
    }

    syncSummary(data.artifact, data.latest_delivery);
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

  function loadArtifactFrame(version, opts) {
    var seq = ++loadSeq;
    var explicit = Boolean(opts && opts.explicit);
    cancelPendingActivityQuery();
    clearNavState();
    frameReadyReceived = false;
    syncController.onNewGeneration(seq);
    pendingBootUpdateVersion = null;
    deferredStateUpdate = false;
    setHostState("BOOTING");
    chrome.setRenderError("");
    chrome.setConflictVisible(false);

    return notifyBeforeReload(pendingUpdateVersion || currentVersion).then(function () {
      if (seq !== loadSeq) return;
      invalidateFrame("loading_new_version");
      setHostState("BOOTING");
      chrome.setConflictVisible(false);
      viewingVersion = String(version || "latest");
      renderStartReqSeq = syncController.nextRequestSeq();
      var url = "/render?version=" + encodeURIComponent(viewingVersion) + "&theme=" + encodeURIComponent(host.getTheme());
      return api.json(url, { method: "GET" }).then(function (res) {
        if (seq !== loadSeq) return;
        if (res.networkError) { handleRenderFailure("Network error while loading artifact."); return; }
        if (!res.ok) {
          if (res.status === 401) { window.location.href = "/login"; return; }
          handleRenderFailure("Failed to load artifact (HTTP " + res.status + ").");
          return;
        }
        if (!res.data) { handleRenderFailure("Invalid server response while loading artifact."); return; }
        installRenderedFrame(res.data, explicit);
      });
    });
  }

  if (els.iframe) {
    els.iframe.addEventListener("load", function () {
      if (!frameBootstrapped) { frameBootstrapped = true; return; }
      var suppressToast = hostNavigating;
      var hadInFlightWrite = savesInFlight > 0 || submitInFlight;
      invalidateFrame(suppressToast ? "host_navigation" : "unexpected_iframe_load");
      if (suppressToast) return;
      setHostState(hadInFlightWrite ? "DIRTY" : "UPDATE_AVAILABLE");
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

  function handleWriteError(res, reqId, fallbackCode, fallbackMsg, toast) {
    if (res.networkError) {
      var netMsg = String((res.networkError && res.networkError.message) || fallbackMsg);
      respondToFrame(reqId, false, { code: "NETWORK_ERROR", error: netMsg });
      if (toast) host.showToast(netMsg, "error");
      return "error";
    }
    if (res.status === 409) {
      setHostState("CONFLICT");
      chrome.setConflictVisible(true);
      respondToFrame(reqId, false, ui.errDetails(res, "STATE_CONFLICT", "State conflict"));
      return "conflict";
    }
    if (!res.ok) {
      var info = ui.errDetails(res, fallbackCode, fallbackMsg);
      respondToFrame(reqId, false, info);
      if (toast) host.showToast(info.error, "error");
      return "error";
    }
    return "";
  }

  function hasUnsavedWork() {
    return (lifecycleState === "DIRTY" || lifecycleState === "SAVING" || lifecycleState === "CONFLICT" ||
      explicitDirty || cleanCoveredSeq < dirtySeq || writeFailed || savesInFlight > 0 || submitInFlight || Boolean(pendingSubmit));
  }

  function settleWrite(opLoadSeq, opWriteGen, kind, outcome, opDirtySeq, coversDirty) {
    if (opLoadSeq !== loadSeq || opWriteGen !== writeGen) return;
    if (kind === "save") savesInFlight = Math.max(0, savesInFlight - 1);
    else submitInFlight = false;
    if (lifecycleState !== "CONFLICT") {
      if (outcome === "error") { writeFailed = true; setHostState("DIRTY"); }
      else if (outcome === "ok") {
        if (coversDirty) {
          cleanCoveredSeq = Math.max(cleanCoveredSeq, opDirtySeq);
          if (cleanCoveredSeq >= dirtySeq) { explicitDirty = false; writeFailed = false; }
        } else if (!explicitDirty && cleanCoveredSeq >= dirtySeq) {
          writeFailed = false;
        }
      }
      if (savesInFlight === 0 && !submitInFlight) {
        setHostState((writeFailed || explicitDirty || cleanCoveredSeq < dirtySeq) ? "DIRTY" : (manualReloadRequired ? "UPDATE_AVAILABLE" : "CLEAN"));
      }
    }
    if (kind === "submit" && deferredDuringSubmitVersion !== null) {
      var deferred = deferredDuringSubmitVersion;
      deferredDuringSubmitVersion = null;
      handleVersionUpdate(deferred, { fromSettledSubmit: true });
    }
  }

  function resolveOpDirtySeq(msg) {
    return (msg && typeof msg.dirtySeq === "number" && isFinite(msg.dirtySeq) && msg.dirtySeq >= 0) ? Math.min(dirtySeq, msg.dirtySeq) : dirtySeq;
  }

  function executeSaveState(reqId, msg) {
    var opLoadSeq = loadSeq, opWriteGen = writeGen, opDirtySeq = resolveOpDirtySeq(msg);
    savesInFlight += 1;
    setHostState("SAVING");
    var isMerge = msg.merge !== false;
    var mutationId = host.makeUuid();
    mutations.record(mutationId);
    var body = {
      expected_revision: ui.numOrDefault(msg.expectedRevision, currentRevision),
      artifact_version: currentVersion,
      mutation_id: mutationId,
    };
    var dataObj = msg.data && typeof msg.data === "object" ? msg.data : {};
    if (isMerge) body.patch = dataObj; else body.state = dataObj;

    return api.json("/state", { method: isMerge ? "PATCH" : "PUT", body: JSON.stringify(body) }).then(function (res) {
      if (opLoadSeq !== loadSeq || opWriteGen !== writeGen) return;
      var errKind = handleWriteError(res, reqId, "SAVE_FAILED", "Failed to save state", false);
      if (errKind) { settleWrite(opLoadSeq, opWriteGen, "save", errKind, opDirtySeq, false); return; }
      var serverRev = ui.numOrDefault(res.data && res.data.state_revision, currentRevision + 1);
      currentRevision = Math.max(currentRevision, serverRev);
      settleWrite(opLoadSeq, opWriteGen, "save", "ok", opDirtySeq, !isMerge);
      var authState = res.data && res.data.state && typeof res.data.state === "object" ? res.data.state
        : (res.data && res.data.draft_state && typeof res.data.draft_state === "object" ? res.data.draft_state : undefined);
      respondToFrame(reqId, true, { stateRevision: currentRevision, state: authState, result: { stateRevision: currentRevision } });
    });
  }

  function executeSubmitEvent(reqId, msg) {
    var opLoadSeq = loadSeq, opWriteGen = writeGen, opDirtySeq = resolveOpDirtySeq(msg);
    submitInFlight = true;
    submitExemptActive = false;
    submitStartedAt = Date.now();
    submitHostInteractionGen = hostInteractionGen;
    submitFrameInteractionGen = frameInteractionGen;
    setHostState("SAVING");
    var clientEventId = host.makeUuid();
    mutations.record(clientEventId);
    var body = {
      event_type: "user_submit",
      action: String(msg.action || "submit"),
      payload: msg.payload && typeof msg.payload === "object" ? msg.payload : {},
      state: msg.state && typeof msg.state === "object" ? msg.state : {},
      expected_revision: ui.numOrDefault(msg.expectedRevision, currentRevision),
      artifact_version: currentVersion,
      client_event_id: clientEventId,
    };
    return api.json("/events", { method: "POST", body: JSON.stringify(body) }).then(function (res) {
      if (opLoadSeq !== loadSeq || opWriteGen !== writeGen) {
        if (opLoadSeq === loadSeq && lastInvalidationReason === "unexpected_iframe_load") {
          if (res.networkError) host.showToast(String((res.networkError && res.networkError.message) || "Submission failed"), "error");
          else if (!res.ok) host.showToast(ui.errDetails(res, "SUBMIT_FAILED", "Submission failed").error, "error");
        }
        return;
      }
      var errKind = handleWriteError(res, reqId, "SUBMIT_FAILED", "Submission failed", true);
      if (errKind) { submitExemptActive = false; settleWrite(opLoadSeq, opWriteGen, "submit", errKind, opDirtySeq, false); return; }
      var serverRev = ui.numOrDefault(res.data && res.data.state_revision, currentRevision + 1);
      currentRevision = Math.max(currentRevision, serverRev);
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
      settleWrite(opLoadSeq, opWriteGen, "submit", "ok", opDirtySeq, true);
      refreshMetadata();
    });
  }

  function cancelPendingSubmit() {
    if (!pendingSubmit) return;
    var cur = pendingSubmit;
    pendingSubmit = null;
    chrome.hideConfirmBanner();
    respondToFrame(cur.reqId, false, { code: "USER_CANCELLED", error: "Submission cancelled by user in host confirmation bar" });
  }

  function requestSubmitConfirmation(reqId, msg) {
    if (pushMode === "debounced_live" || chrome.isAutoConfirmChecked()) {
      executeSubmitEvent(reqId, msg);
      return;
    }
    if (pendingSubmit) {
      respondToFrame(reqId, false, { code: "CONFIRM_PENDING", error: "Another submission is awaiting host confirmation" });
      return;
    }
    pendingSubmit = { reqId: reqId, msg: Object.assign({}, msg), openedRevision: currentRevision };
    chrome.showConfirmBanner(msg.action);
  }

  function handleConfirmSendClick() {
    if (!pendingSubmit) return;
    var cur = pendingSubmit;
    if (currentRevision !== cur.openedRevision) {
      chrome.setConfirmText(
        "Draft state changed (rev " + cur.openedRevision + " → " + currentRevision + "). Refreshing latest state — click Confirm send again to submit."
      );
      refreshStateFromServer().then(
        function (fresh) {
          if (fresh && pendingSubmit === cur) {
            cur.openedRevision = fresh.stateRevision;
            cur.msg.expectedRevision = fresh.stateRevision;
            if (fresh.state && typeof fresh.state === "object") cur.msg.state = fresh.state;
          }
        },
        function () { /* Keep banner open so user can retry or cancel. */ }
      );
      return;
    }
    pendingSubmit = null;
    chrome.hideConfirmBanner();
    executeSubmitEvent(cur.reqId, cur.msg);
  }

  if (els.confirmSend) els.confirmSend.addEventListener("click", handleConfirmSendClick);
  if (els.confirmCancel) els.confirmCancel.addEventListener("click", cancelPendingSubmit);
  if (els.dismissReply) els.dismissReply.addEventListener("click", chrome.dismissReply);
  if (els.reloadBtn) els.reloadBtn.addEventListener("click", function () { loadArtifactFrame("latest", { explicit: true }); });
  if (els.conflictReload) els.conflictReload.addEventListener("click", function () { loadArtifactFrame(viewingVersion, { explicit: true }); });
  if (els.renderRetry) els.renderRetry.addEventListener("click", function () { loadArtifactFrame(viewingVersion, { explicit: true }); });

  if (els.retryBtn) {
    els.retryBtn.addEventListener("click", function () {
      if (!latestDelivery || !latestDelivery.delivery_id) return;
      api.runAction("/retry-delivery", {
        method: "POST",
        body: JSON.stringify({ delivery_id: latestDelivery.delivery_id, confirm_uncertain: latestDelivery.status === "uncertain" }),
      }, "Retry", function () { host.showToast("Delivery re-queued.", "success"); refreshMetadata(); });
    });
  }

  function handleArchiveClick() {
    chrome.closeMobileMenu();
    var currentlyArchived = chrome.isArchived();
    api.runAction("/archive", { method: "POST", body: JSON.stringify({ archived: !currentlyArchived }) }, "Archive update", function () {
      host.showToast(currentlyArchived ? "Artifact unarchived." : "Artifact archived.", "info");
      refreshMetadata();
    });
  }

  function handleDeleteClick() {
    chrome.closeMobileMenu();
    if (!window.confirm("Delete this artifact permanently?")) return;
    api.runAction("", { method: "DELETE" }, "Delete", function () { window.location.href = "/"; });
  }

  if (els.archiveBtn) els.archiveBtn.addEventListener("click", handleArchiveClick);
  if (els.archiveMobile) els.archiveMobile.addEventListener("click", handleArchiveClick);
  if (els.deleteBtn) els.deleteBtn.addEventListener("click", handleDeleteClick);
  if (els.deleteMobile) els.deleteMobile.addEventListener("click", handleDeleteClick);

  if (els.moreMenuBtn && els.mobileMenu) {
    els.moreMenuBtn.addEventListener("click", function (ev) {
      if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation();
      chrome.toggleMobileMenu();
    });
  }

  document.addEventListener("keydown", function (ev) {
    noteHostInteraction();
    if (ev.key !== "Escape" || (lightbox && lightbox.isOpen())) return;
    if (chrome.isMobileMenuOpen()) chrome.closeMobileMenu();
    if (pendingSubmit) cancelPendingSubmit();
  });

  document.addEventListener("pointerdown", function (ev) {
    noteHostInteraction();
    if (chrome.isClickOutsideMobileMenu(ev.target)) chrome.closeMobileMenu();
  });

  function onBridgeReady() {
    if (frameReadyReceived) return;
    frameReadyReceived = true;
    if (lifecycleState !== "SAVING" && lifecycleState !== "CONFLICT" && savesInFlight === 0 && !submitInFlight) {
      setHostState("READY");
      if (writeFailed || explicitDirty || cleanCoveredSeq < dirtySeq) setHostState("DIRTY");
      else setHostState(manualReloadRequired ? "UPDATE_AVAILABLE" : "CLEAN");
    }
    postToFrame("host.theme", { theme: host.getTheme() });
    syncController.markFrameReady(loadSeq, initialMedia, initialTokenInfo, {
      startReqSeq: renderStartReqSeq,
      streamCursor: renderStreamCursor,
    });
    if (manualReloadRequired) {
      chrome.showUpdateBanner();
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

  function handleBridgeDirty(data) {
    if (data.dirty) {
      dirtySeq = (typeof data.dirtySeq === "number" && isFinite(data.dirtySeq) && data.dirtySeq > dirtySeq) ? data.dirtySeq : dirtySeq + 1;
      explicitDirty = true;
      if (lifecycleState !== "BOOTING" && lifecycleState !== "SAVING" && lifecycleState !== "CONFLICT") setHostState("DIRTY");
      return;
    }
    explicitDirty = false;
    cleanCoveredSeq = dirtySeq;
    writeFailed = false;
    if (savesInFlight === 0 && !submitInFlight && lifecycleState !== "BOOTING" && lifecycleState !== "CONFLICT") {
      setHostState(manualReloadRequired ? "UPDATE_AVAILABLE" : "CLEAN");
    }
  }

  function navErr(reqId, code, error) { respondToFrame(reqId, false, { code: code, error: error }); }
  function navOk(reqId, id, reqd, newTab, same) {
    respondToFrame(reqId, true, { result: { artifactId: id, requested: reqd, navigated: reqd, newTab: newTab, sameArtifact: same } });
  }

  function handleOpenArtifact(data) {
    var reqId = data && typeof data.reqId === "string" ? data.reqId : "";
    if (!reqId) return;
    if (!frameReadyReceived) { navErr(reqId, "FRAME_NOT_READY", "Frame is not ready"); return; }
    if (navigationCommitInFlight) { navErr(reqId, "NAVIGATION_IN_PROGRESS", "Navigation in progress"); return; }
    if (data.newTab !== undefined && typeof data.newTab !== "boolean") { navErr(reqId, "INVALID_REQUEST", "newTab must be boolean"); return; }
    var newTab = Boolean(data.newTab);
    var targetId = sync.normalizeArtifactId(data.artifactId);
    if (!targetId) { navErr(reqId, "INVALID_ARTIFACT_ID", "Invalid artifact ID"); return; }
    var sameArtifact = targetId === artifactId;
    if (sameArtifact && !newTab) { navOk(reqId, targetId, false, false, true); return; }
    var hostAct = window.navigator && window.navigator.userActivation;
    var hostActivated = !hostAct || hostAct.isActive === true;
    var safePath = "/a/" + encodeURIComponent(targetId);
    if (newTab) {
      if (!hostActivated && !window.confirm("Open artifact " + targetId + " in a new tab?")) { navErr(reqId, "USER_CANCELLED", "Navigation cancelled"); return; }
      if (typeof window.open !== "function") { navErr(reqId, "NAVIGATION_UNAVAILABLE", "New-tab navigation unavailable"); return; }
      try { window.open(safePath, "_blank", "noopener,noreferrer"); }
      catch (_openErr) { navErr(reqId, "NAVIGATION_FAILED", "Failed to open artifact"); return; }
      navOk(reqId, targetId, true, true, sameArtifact);
      return;
    }
    if (hasUnsavedWork()) {
      if (!window.confirm("You have unsaved changes. Leave this artifact?")) { navErr(reqId, "USER_CANCELLED", "Navigation cancelled"); return; }
    } else if (!hostActivated && !window.confirm("Open artifact " + targetId + "?")) {
      navErr(reqId, "USER_CANCELLED", "Navigation cancelled"); return;
    }
    if (lightbox) lightbox.close();
    cancelPendingActivityQuery();
    hostNavigating = true; navigationCommitInFlight = true;
    navRecoveryTimer = setTimeout(clearNavState, 4000);
    try {
      if (typeof window.location.assign === "function") window.location.assign(safePath);
      else window.location.href = safePath;
      navOk(reqId, targetId, true, false, false);
    } catch (_navErr) {
      clearNavState();
      navErr(reqId, "NAVIGATION_FAILED", "Failed to navigate to artifact");
    }
  }

  function handleBridgeActivityReply(data) {
    recordFrameActivity(data);
    if (pendingActivityQuery && data.reqId === pendingActivityQuery.reqId) {
      clearTimeout(pendingActivityQuery.timer);
      pendingActivityQuery.finalize();
    }
  }

  function handleBeforeReloadAck(data) {
    if (!pendingBeforeReload) return;
    var ackReqId = typeof data.reqId === "string" ? data.reqId : "";
    if (!ackReqId || ackReqId !== pendingBeforeReload.reqId) return;
    resolvePendingBeforeReload();
  }

  var bridgeHandlers = Object.create(null);
  bridgeHandlers["bridge.ready"] = onBridgeReady;
  bridgeHandlers["bridge.dirty"] = handleBridgeDirty;
  bridgeHandlers["bridge.activity"] = recordFrameActivity;
  bridgeHandlers["bridge.activity_reply"] = handleBridgeActivityReply;
  bridgeHandlers["bridge.notify"] = function (data) { host.showToast(data.message, data.level); };
  bridgeHandlers["bridge.save_state"] = function (data) { executeSaveState(data.reqId, data); };
  bridgeHandlers["bridge.submit"] = function (data) { requestSubmitConfirmation(data.reqId, data); };
  bridgeHandlers["bridge.open_lightbox"] = function (data) {
    if (lightbox) lightbox.open({ items: data.items, index: data.index });
  };
  bridgeHandlers["bridge.open_artifact"] = handleOpenArtifact;
  bridgeHandlers["media.refresh_token"] = function (data) { executeRefreshMediaToken(data.reqId); };
  bridgeHandlers["bridge.before_reload_ack"] = handleBeforeReloadAck;

  function handleBridgeMessage(data) {
    var type = String(data.type || "");
    if (!Object.prototype.hasOwnProperty.call(bridgeHandlers, type)) return;
    bridgeHandlers[type](data);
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

  function executeRefreshMediaToken(reqId) {
    var opLoadSeq = loadSeq;
    return api.json("/media-token", { method: "POST", body: "{}" }).then(function (res) {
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
    });
  }

  function refreshMetadata() {
    var opLoadSeq = loadSeq;
    var startReqSeq = syncController.nextRequestSeq();
    return api.json("/meta", { method: "GET" }).then(function (res) {
      if (!res.ok || !res.data || opLoadSeq !== loadSeq) return false;
      return syncController.applyMetaSnapshot(res.data, startReqSeq);
    });
  }

  function refreshStateFromServer(opts) {
    var opLoadSeq = loadSeq;
    return api.json("/state", { method: "GET" }).then(function (res) {
      if (!res.ok || !res.data || opLoadSeq !== loadSeq) return null;
      return reconcileRemoteState(res.data, opts);
    });
  }

  function handleSseReplied(payload, data) {
    var replyMsg = payload.message || "";
    if (replyMsg) chrome.showReplyBanner(replyMsg);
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
  }

  function handleSseUpdated(payload) {
    var nextVer = Number(payload.version || 0);
    if (nextVer > 0 && (currentVersion === 0 || lifecycleState === "BOOTING")) {
      recordBootUpdate(nextVer);
    } else if (nextVer > currentVersion && currentVersion > 0) {
      handleVersionUpdate(nextVer);
    } else {
      refreshMetadata();
    }
  }

  function handleSseStateChanged(payload) {
    if (mutations.isSelf(payload.mutation_id)) return;
    var nextRev = typeof payload.state_revision === "number" ? payload.state_revision : null;
    if (nextRev !== null && nextRev > currentRevision) refreshStateFromServer({ onlyIfNewer: true });
  }

  var sseHandlers = Object.create(null);
  sseHandlers["artifact.media_changed"] = function (payload) {
    syncController.notifyMediaChanged({ action: payload.action || null, mediaId: payload.media_id || null });
  };
  sseHandlers["artifact.replied"] = handleSseReplied;
  sseHandlers["artifact.updated"] = handleSseUpdated;
  sseHandlers["artifact.state_changed"] = handleSseStateChanged;
  sseHandlers["artifact.deleted"] = function () {
    host.showToast("This artifact was deleted.", "warn");
    window.location.href = "/";
  };

  function handleSseChange(evName, data) {
    var key = String(evName || "");
    var payload = (data && data.payload) || {};
    if (Object.prototype.hasOwnProperty.call(sseHandlers, key)) {
      sseHandlers[key](payload, data);
      return;
    }
    if (Object.prototype.hasOwnProperty.call(Object.prototype, key)) return;
    refreshMetadata();
  }

  viewerSse = host.createSseManager("/api/v1/browser/stream?artifact_id=" + encodeURIComponent(artifactId), {
    initialCursor: Number(host.cfg.streamCursor || 0),
    staleHeartbeatMs: Number(host.cfg.staleHeartbeatMs || 0) || undefined,
    onOpen: function () { chrome.setConnBadge(true, "Live"); },
    onHeartbeat: function () { chrome.setConnBadge(true, "Live"); },
    onError: function () { chrome.setConnBadge(false, "Reconnecting"); },
    onReset: function () { syncController.scheduleWakeCatchUp(); refreshStateFromServer({ onlyIfNewer: true }); },
    onCatchUp: function () { syncController.scheduleWakeCatchUp(); },
    onPresence: function (data) {
      chrome.setConnBadge(true, "Live");
      var isOnline = sync.resolveBridgePresence(originClientId, data);
      if (isOnline !== null) chrome.setBridgeBadge(isOnline);
    },
    onChange: handleSseChange,
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") syncController.scheduleWakeCatchUp();
  });
  window.addEventListener("pageshow", function (ev) {
    if (ev && ev.persisted) { clearNavState(); syncController.scheduleWakeCatchUp(); }
  });
  window.addEventListener("pagehide", function (ev) {
    if (ev && ev.persisted) return;
    syncController.dispose();
    if (lightbox) lightbox.destroy();
  });

  loadArtifactFrame("latest", { explicit: false });
})();
