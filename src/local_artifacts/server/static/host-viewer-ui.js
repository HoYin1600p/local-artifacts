/* local-artifacts Host Viewer UI, API & Chrome Helpers (ES5) */
(function (global) {
  "use strict";

  function numOrDefault(val, fallback) {
    return val !== undefined && val !== null ? Number(val) : fallback;
  }

  function extractTokenInfo(data) {
    if (!data || !data.media_token) {
      return null;
    }
    return {
      mediaToken: String(data.media_token),
      expiresAt: data.media_token_expires_at || null,
    };
  }

  function errDetails(res, fallbackCode, fallbackMsg) {
    var err = res && res.data && res.data.error;
    return {
      code: (err && err.code) || fallbackCode,
      error: (err && err.message) || fallbackMsg,
    };
  }

  function createMutationTracker(maxSize) {
    var limit = typeof maxSize === "number" && maxSize > 0 ? maxSize : 64;
    var recentIds = [];
    return {
      record: function (id) {
        if (!id) {
          return;
        }
        recentIds.push(String(id));
        if (recentIds.length > limit) {
          recentIds.shift();
        }
      },
      isSelf: function (id) {
        return Boolean(id && recentIds.indexOf(String(id)) !== -1);
      },
    };
  }

  function createViewerApi(host, apiBase) {
    function json(suffix, opts) {
      var promise;
      try {
        promise = Promise.resolve(host.apiFetch(apiBase + suffix, opts));
      } catch (syncErr) {
        return Promise.resolve({ ok: false, status: 0, data: null, networkError: syncErr });
      }
      return promise.then(
        function (resp) {
          var jsonPromise;
          try {
            jsonPromise = Promise.resolve(resp.json());
          } catch (_syncJsonErr) {
            jsonPromise = Promise.resolve(null);
          }
          return jsonPromise.then(
            function (data) {
              return { ok: resp.ok, status: resp.status, data: data, networkError: null };
            },
            function () {
              return { ok: resp.ok, status: resp.status, data: null, networkError: null };
            }
          );
        },
        function (err) {
          return { ok: false, status: 0, data: null, networkError: err };
        }
      );
    }

    function runAction(suffix, opts, label, onSuccess) {
      return json(suffix, opts).then(function (res) {
        if (res.networkError) {
          host.showToast(label + " failed (network error).", "error");
          return false;
        }
        if (!res.ok) {
          host.showToast(label + " failed (HTTP " + res.status + ")", "error");
          return false;
        }
        if (typeof onSuccess === "function") {
          onSuccess(res);
        }
        return true;
      });
    }

    return {
      json: json,
      runAction: runAction,
    };
  }

  function createChromeController(opts) {
    var cfg = opts && typeof opts === "object" ? opts : {};
    var doc = cfg.doc || null;
    var host = cfg.host || {};
    var artifactId = String(cfg.artifactId || "");
    var els = cfg.els || {};
    var dismissedReplyText = "";

    function setHostState(next) {
      if (!els.life) {
        return;
      }
      els.life.textContent = next;
      els.life.className = next === "CONFLICT" ? "badge badge-err"
        : (next === "UPDATE_AVAILABLE" || next === "DIRTY") ? "badge badge-warn"
        : (next === "SAVING" || next === "BOOTING") ? "badge badge-info" : "badge badge-ok";
    }

    function setRenderError(message) {
      if (!els.renderErrBanner) {
        return;
      }
      els.renderErrBanner.hidden = !message;
      if (message && els.renderErrText) {
        els.renderErrText.textContent = message;
      }
    }

    function showReplyBanner(message) {
      if (!message || !els.replyBanner || !els.replyText || message === dismissedReplyText) {
        return;
      }
      els.replyText.textContent = message;
      els.replyBanner.hidden = false;
    }

    function dismissReply() {
      if (els.replyText) {
        dismissedReplyText = els.replyText.textContent || "";
      }
      if (els.replyBanner) {
        els.replyBanner.hidden = true;
      }
    }

    function showUpdateBanner(pendingUpdateVersion, customMessage) {
      if (!els.updateBanner) {
        return;
      }
      if (els.updateText && (customMessage || pendingUpdateVersion !== undefined)) {
        els.updateText.textContent = customMessage || (pendingUpdateVersion
          ? "Update available (v" + pendingUpdateVersion + ") — Reload when ready."
          : "Update available — Reload when ready.");
      }
      els.updateBanner.hidden = false;
    }

    function hideUpdateBanner() {
      if (els.updateBanner) {
        els.updateBanner.hidden = true;
      }
    }

    function setConflictVisible(visible) {
      if (els.conflictBanner) {
        els.conflictBanner.hidden = !visible;
      }
    }

    function showConfirmBanner(action) {
      if (!els.confirmBanner || !els.confirmText) {
        return;
      }
      els.confirmText.textContent = "Confirm send to agent (action: " + String(action || "submit") + ")?";
      els.confirmBanner.hidden = false;
      if (els.confirmSend && typeof els.confirmSend.focus === "function") {
        els.confirmSend.focus();
      }
    }

    function setConfirmText(text) {
      if (els.confirmText) {
        els.confirmText.textContent = text;
      }
    }

    function hideConfirmBanner() {
      if (els.confirmBanner) {
        els.confirmBanner.hidden = true;
      }
    }

    function isAutoConfirmChecked() {
      return Boolean(els.autoConfirm && els.autoConfirm.checked);
    }

    function syncArchiveButtons(archived) {
      var label = archived ? "Unarchive" : "Archive";
      var flag = archived ? "1" : "0";
      if (els.archiveBtn) {
        els.archiveBtn.textContent = label;
        els.archiveBtn.dataset.archived = flag;
      }
      if (els.archiveMobile) {
        els.archiveMobile.textContent = label;
        els.archiveMobile.dataset.archived = flag;
      }
    }

    function isArchived() {
      return Boolean(els.archiveBtn && els.archiveBtn.dataset.archived === "1");
    }

    function isMobileMenuOpen() {
      return Boolean(els.mobileMenu && !els.mobileMenu.hidden);
    }

    function closeMobileMenu() {
      if (els.mobileMenu) {
        els.mobileMenu.hidden = true;
      }
      if (els.moreMenuBtn) {
        els.moreMenuBtn.setAttribute("aria-expanded", "false");
      }
    }

    function toggleMobileMenu() {
      if (!els.mobileMenu || !els.moreMenuBtn) {
        return;
      }
      var open = Boolean(els.mobileMenu.hidden);
      els.mobileMenu.hidden = !open;
      els.moreMenuBtn.setAttribute("aria-expanded", open ? "true" : "false");
    }

    function isClickOutsideMobileMenu(target) {
      return Boolean(
        els.mobileMenu &&
          !els.mobileMenu.hidden &&
          !els.mobileMenu.contains(target) &&
          target !== els.moreMenuBtn
      );
    }

    function setConnBadge(ok, text) {
      if (!els.conn) {
        return;
      }
      els.conn.className = ok ? "badge badge-ok" : "badge badge-warn";
      els.conn.textContent = text;
    }

    function setBridgeBadge(isOnline) {
      if (!els.bridge) {
        return;
      }
      els.bridge.className = isOnline ? "badge badge-ok" : "badge";
      els.bridge.textContent = isOnline ? "Bridge online" : "Bridge offline";
    }

    function updateSummaryChrome(summary, delivery) {
      if (!summary) {
        return null;
      }
      if (els.title) {
        els.title.textContent = summary.title || artifactId;
        if (doc) {
          doc.title = (summary.title || artifactId) + " — Local Artifacts";
        }
      }
      if (els.status) {
        els.status.className = host.badgeClassFor(summary.display_badge);
        els.status.textContent = summary.display_badge;
      }
      var nextPushMode = summary.push_mode || "explicit_submit";
      if (els.pushMode) {
        var live = nextPushMode === "debounced_live";
        els.pushMode.className = live ? "badge badge-warn" : "badge badge-info";
        els.pushMode.textContent = live
          ? "Live auto-sync (" + (summary.debounce_ms || 2000) + "ms)"
          : "Manual submit";
      }
      var nextOriginClientId = String(summary.origin_client_id || "");
      if (els.bridge) {
        setBridgeBadge(Boolean(summary.bridge_online));
      }
      if (els.version) {
        els.version.textContent = "v" + summary.version;
      }
      if (summary.last_agent_reply) {
        showReplyBanner(summary.last_agent_reply);
      }
      syncArchiveButtons(summary.lifecycle_status === "archived");

      var nextDelivery = delivery || null;
      if (els.retryBanner) {
        var retryable = Boolean(
          nextDelivery &&
            (nextDelivery.status === "dead_letter" || nextDelivery.status === "uncertain")
        );
        els.retryBanner.hidden = !retryable;
        if (retryable && els.retryBtn) {
          els.retryBtn.textContent = nextDelivery.status === "uncertain"
            ? "Re-send (confirm uncertain)"
            : "Retry delivery";
        }
      }

      return {
        pushMode: nextPushMode,
        originClientId: nextOriginClientId,
        version: Number(summary.version || 0),
        latestDelivery: nextDelivery,
      };
    }

    return {
      setHostState: setHostState,
      setRenderError: setRenderError,
      showReplyBanner: showReplyBanner,
      dismissReply: dismissReply,
      showUpdateBanner: showUpdateBanner,
      hideUpdateBanner: hideUpdateBanner,
      setConflictVisible: setConflictVisible,
      showConfirmBanner: showConfirmBanner,
      setConfirmText: setConfirmText,
      hideConfirmBanner: hideConfirmBanner,
      isAutoConfirmChecked: isAutoConfirmChecked,
      syncArchiveButtons: syncArchiveButtons,
      isArchived: isArchived,
      isMobileMenuOpen: isMobileMenuOpen,
      closeMobileMenu: closeMobileMenu,
      toggleMobileMenu: toggleMobileMenu,
      isClickOutsideMobileMenu: isClickOutsideMobileMenu,
      setConnBadge: setConnBadge,
      setBridgeBadge: setBridgeBadge,
      updateSummaryChrome: updateSummaryChrome,
    };
  }

  global.LAViewerUI = {
    numOrDefault: numOrDefault,
    extractTokenInfo: extractTokenInfo,
    errDetails: errDetails,
    createMutationTracker: createMutationTracker,
    createViewerApi: createViewerApi,
    createChromeController: createChromeController,
  };
})(window);
