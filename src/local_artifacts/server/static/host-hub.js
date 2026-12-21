/* local-artifacts Hub Page Controller */
(function () {
  "use strict";

  var host = window.LocalArtifactsHost;
  if (!host || host.cfg.mode !== "hub") {
    return;
  }

  host.setupThemeButton();

  var grid = document.getElementById("artifact-grid");
  var searchInput = document.getElementById("hub-search");
  var statusFilter = document.getElementById("hub-filter");
  var connBadge = document.getElementById("hub-conn");
  var errorBanner = document.getElementById("hub-error");
  var errorText = document.getElementById("hub-error-text");
  var retryBtn = document.getElementById("btn-hub-retry");
  var loadMoreWrap = document.getElementById("hub-load-more-wrap");
  var loadMoreBtn = document.getElementById("btn-hub-load-more");

  var allItems = [];
  var nextCursor = null;
  var loadSeq = 0;
  var firstPresenceHandled = false;
  var initialLoadStarted = false;

  function setError(message) {
    if (!errorBanner) {
      return;
    }
    if (!message) {
      errorBanner.hidden = true;
      return;
    }
    if (errorText) {
      errorText.textContent = message;
    }
    errorBanner.hidden = false;
  }

  function updateLoadMore() {
    if (!loadMoreWrap || !loadMoreBtn) {
      return;
    }
    loadMoreWrap.hidden = !nextCursor;
    loadMoreBtn.disabled = false;
  }

  function mergeItems(existing, incoming) {
    var byId = Object.create(null);
    var out = [];
    existing.forEach(function (item) {
      if (item && item.artifact_id && !byId[item.artifact_id]) {
        byId[item.artifact_id] = item;
        out.push(item);
      }
    });
    incoming.forEach(function (item) {
      if (!item || !item.artifact_id) {
        return;
      }
      if (byId[item.artifact_id]) {
        var idx = out.indexOf(byId[item.artifact_id]);
        if (idx !== -1) {
          out[idx] = item;
        }
        byId[item.artifact_id] = item;
      } else {
        byId[item.artifact_id] = item;
        out.push(item);
      }
    });
    return out;
  }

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
      badge.className = host.badgeClassFor(item.display_badge);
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

  async function loadArtifacts(opts) {
    var append = Boolean(opts && opts.append);
    if (append && !nextCursor) {
      return;
    }
    var seq = ++loadSeq;
    initialLoadStarted = true;
    if (append && loadMoreBtn) {
      loadMoreBtn.disabled = true;
    }
    var url = "/api/v1/browser/artifacts?limit=50";
    if (append && nextCursor) {
      url += "&cursor=" + encodeURIComponent(nextCursor);
    }
    try {
      var resp = await host.apiFetch(url, { method: "GET" });
      if (seq !== loadSeq) {
        return;
      }
      if (!resp.ok) {
        if (resp.status === 401) {
          window.location.href = "/login";
          return;
        }
        setError("Failed to load artifacts (HTTP " + resp.status + ").");
        updateLoadMore();
        return;
      }
      var data = await resp.json();
      if (seq !== loadSeq) {
        return;
      }
      var items = Array.isArray(data.items) ? data.items : [];
      allItems = append ? mergeItems(allItems, items) : items;
      nextCursor = data.next_cursor || null;
      if (typeof data.stream_cursor === "number" && sse) {
        sse.setCursor(data.stream_cursor);
      }
      setError("");
      renderList();
      updateLoadMore();
    } catch (_err) {
      if (seq !== loadSeq) {
        return;
      }
      setError("Network error while loading artifacts.");
      updateLoadMore();
    }
  }

  if (searchInput) {
    searchInput.addEventListener("input", renderList);
  }
  if (statusFilter) {
    statusFilter.addEventListener("change", renderList);
  }
  if (retryBtn) {
    retryBtn.addEventListener("click", function () {
      loadArtifacts({ append: false });
    });
  }
  if (loadMoreBtn) {
    loadMoreBtn.addEventListener("click", function () {
      loadArtifacts({ append: true });
    });
  }

  var sse = host.createSseManager("/api/v1/browser/stream", {
    initialCursor: Number(host.cfg.streamCursor || 0),
    staleHeartbeatMs: Number(host.cfg.staleHeartbeatMs || 0) || undefined,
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
      loadArtifacts({ append: false });
    },
    onCatchUp: function () {
      if (initialLoadStarted) {
        loadArtifacts({ append: false });
      }
    },
    onChange: function (evName) {
      if (evName === "artifact.media_changed") {
        return;
      }
      loadArtifacts({ append: false });
    },
    onPresence: function () {
      if (connBadge) {
        connBadge.className = "badge badge-ok";
        connBadge.textContent = "Live";
      }
      // Deduplicate initial Hub fetch: the first bridge.presence arrives right as
      // the initial GET /api/v1/browser/artifacts is already fetching fresh data.
      if (!firstPresenceHandled) {
        firstPresenceHandled = true;
        return;
      }
      loadArtifacts({ append: false });
    },
  });

  loadArtifacts({ append: false });
})();
