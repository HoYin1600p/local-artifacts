/* local-artifacts Login Controller (external script for strict CSP) */
(function () {
  "use strict";

  var form = document.getElementById("login-form");
  var input = document.getElementById("browser-token");
  var errEl = document.getElementById("login-error");
  if (!form || !input || !errEl) {
    return;
  }
  var nextUrl = form.getAttribute("data-next-url") || "/";

  function isSafeNext(raw) {
    if (!raw || typeof raw !== "string") {
      return false;
    }
    if (raw.charAt(0) !== "/" || raw.indexOf("//") === 0 || raw.indexOf("\\") !== -1) {
      return false;
    }
    for (var i = 0; i < raw.length; i++) {
      var code = raw.charCodeAt(i);
      if (code < 0x20 || code === 0x7f) {
        return false;
      }
    }
    try {
      var parsed = new URL(raw, window.location.origin);
      return parsed.origin === window.location.origin;
    } catch (_e) {
      return false;
    }
  }

  form.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    errEl.hidden = true;
    try {
      var resp = await fetch("/api/v1/browser/auth/session", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: input.value }),
      });
      if (!resp.ok) {
        errEl.textContent = "Sign-in failed (HTTP " + resp.status + ")";
        errEl.hidden = false;
        return;
      }
      window.location.href = isSafeNext(nextUrl) ? nextUrl : "/";
    } catch (_err) {
      errEl.textContent = "Network error";
      errEl.hidden = false;
    }
  });
})();
